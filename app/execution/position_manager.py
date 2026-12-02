import logging
import time
from typing import Optional
from app.collectors.market import MarketCollector
from app.config import get_settings
from app.db import db
from app.execution.alerts import send_telegram_alert
from app.execution.broker import FuturesBrokerExecutor
from app.execution.exits import (  # re-exported for backwards compatibility
    apply_slippage,
    calculate_net_futures_pnl,
    compute_trailing_stop_update,
    step_position,
)

logger = logging.getLogger("position-manager")

MINUTE_MS = 60_000
HOUR_MS = 3_600_000

__all__ = ["calculate_net_futures_pnl", "compute_trailing_stop_update", "monitor_open_positions", "replay_paper_position"]


def replay_paper_position(
    *,
    side: str,
    entry_price: float,
    initial_sl: float,
    current_sl: float,
    take_profit: Optional[float],
    atr: float,
    trailing_active: bool,
    candles_1m: list[list],
    since_ms: int,
    now_ms: int,
    last_price: Optional[float],
    trail_event: Optional[tuple[int, float]],
    breakeven_trigger_r: float,
    trailing_atr_mult: float,
    move_to_breakeven: bool,
) -> dict:
    """
    Pure replay of one paper position over the 1-minute candles since the last check.

    * Exits are detected on candle HIGH/LOW (a wick through the stop between two polls is
      caught; the old ticker-only check missed it) and gaps fill at the candle open.
    * The trailing stop moves only when an execution-timeframe candle closes
      (trail_event = (close_time_ms, close_price)), exactly like the backtester.
    Returns: {closed, status, exit_price, exit_ms, sl, trailing_active, sl_moved, checked_ms}
    """
    sl = current_sl
    sl_moved = False
    checked_ms = since_ms
    pending_trail = trail_event

    def apply_trail() -> None:
        nonlocal sl, trailing_active, sl_moved, pending_trail
        if pending_trail is None:
            return
        moved, candidate = compute_trailing_stop_update(
            side=side, entry_price=entry_price, current_price=pending_trail[1], initial_sl=initial_sl,
            current_sl=sl, atr=atr, breakeven_trigger_r=breakeven_trigger_r,
            trailing_atr_mult=trailing_atr_mult, move_to_breakeven=move_to_breakeven,
        )
        if moved:
            sl, trailing_active, sl_moved = candidate, True, True
        pending_trail = None

    def result(closed: bool, status: Optional[str], px: float, exit_ms: int) -> dict:
        return {"closed": closed, "status": status, "exit_price": px, "exit_ms": exit_ms, "sl": sl,
                "trailing_active": trailing_active, "sl_moved": sl_moved, "checked_ms": checked_ms}

    for ts, o, h, l, c, *_ in candles_1m:
        ts = int(ts)
        if ts < since_ms or ts + MINUTE_MS > now_ms:   # only complete candles that began after the last check
            continue
        if pending_trail is not None and ts >= pending_trail[0]:
            apply_trail()
        dec = step_position(
            side=side, entry_price=entry_price, initial_sl=initial_sl, current_sl=sl, take_profit=take_profit,
            atr=atr, trailing_active=trailing_active, bar_open=float(o), bar_high=float(h), bar_low=float(l),
            bar_close=float(c), enable_trailing=False,
        )
        checked_ms = ts + MINUTE_MS
        if dec.closed:
            return result(True, dec.status, dec.exit_price, checked_ms)

    apply_trail()
    if last_price:  # the still-forming minute: act on the live price as a single tick
        dec = step_position(
            side=side, entry_price=entry_price, initial_sl=initial_sl, current_sl=sl, take_profit=take_profit,
            atr=atr, trailing_active=trailing_active, bar_open=last_price, bar_high=last_price,
            bar_low=last_price, bar_close=last_price, enable_trailing=False,
        )
        if dec.closed:
            return result(True, dec.status, dec.exit_price, now_ms)
    return result(False, None, last_price or 0.0, now_ms)


async def _latest_closed_candle(market: MarketCollector, symbol: str, timeframe: str, tf_ms: int, now_ms: int):
    """(open_ms, close_time_ms, close_price) of the most recent fully closed execution-timeframe candle."""
    df = await market.fetch_ohlcv_df(symbol, timeframe=timeframe, limit=3)
    closed = df[df["timestamp"] + tf_ms <= now_ms]
    if closed.empty:
        return None
    row = closed.iloc[-1]
    return int(row["timestamp"]), int(row["timestamp"]) + tf_ms, float(row["close"])


async def monitor_open_positions(tickers: dict[str, dict], broker: FuturesBrokerExecutor, market: MarketCollector) -> None:
    settings = get_settings()
    open_positions = await db.get_open_positions()
    if not open_positions:
        return

    active_exchange_syms = await broker.fetch_active_exchange_symbols()
    tf_ms = settings.timeframe_hours * HOUR_MS
    now_ms = int(time.time() * 1000)

    for pos in open_positions:
        try:
            await _monitor_one(pos, tickers, broker, market, active_exchange_syms, tf_ms, now_ms)
        except Exception as exc:  # one broken symbol must not stop the others being protected
            logger.exception("Monitor error on %s: %s", pos.get("symbol"), exc)


async def _monitor_one(pos, tickers, broker, market, active_exchange_syms, tf_ms: int, now_ms: int) -> None:
    settings = get_settings()
    sym = pos["symbol"]
    ticker = tickers.get(sym) or {}
    current_price = float(ticker["last"]) if ticker.get("last") else None
    side = pos["side"]
    entry_price = float(pos["entry_price"])
    amount = float(pos["amount"])
    sl = float(pos["stop_loss"])
    initial_sl = float(pos.get("initial_stop_loss") or sl)
    tp = float(pos["take_profit"]) if pos.get("take_profit") else None
    atr = float(pos.get("atr_at_entry") or 0.0)
    opened_ms = int(pos["opened_at"].timestamp() * 1000)
    since_ms = int(pos.get("last_checked_ms") or opened_ms)
    funding_paid = float(pos.get("funding_paid_usd") or 0.0)
    was_trailing = bool(pos.get("trailing_active"))

    # Has a new execution-timeframe candle closed since entry? Only then may the stop trail.
    trail_event, trail_candle_ms = None, None
    if settings.enable_breakeven_trailing and atr > 0:
        candle = await _latest_closed_candle(market, sym, settings.timeframe, tf_ms, now_ms)
        if candle and candle[1] > opened_ms and candle[0] != pos.get("last_trail_candle_ms"):
            trail_candle_ms, trail_event = candle[0], (candle[1], candle[2])

    close_status, exit_price, exit_ms = None, current_price, now_ms

    if pos["mode"] == "paper":
        first_full_minute = -(-since_ms // MINUTE_MS) * MINUTE_MS
        candles = await market.fetch_ohlcv_since(sym, "1m", first_full_minute)
        res = replay_paper_position(
            side=side, entry_price=entry_price, initial_sl=initial_sl, current_sl=sl, take_profit=tp, atr=atr,
            trailing_active=was_trailing, candles_1m=candles, since_ms=first_full_minute, now_ms=now_ms,
            last_price=current_price, trail_event=trail_event,
            breakeven_trigger_r=settings.breakeven_trigger_r, trailing_atr_mult=settings.trailing_atr_mult,
            move_to_breakeven=settings.move_to_breakeven,
        )
        if res["sl_moved"]:
            await db.update_position_stop(int(pos["id"]), res["sl"], True)
            logger.info("Trailed SL on %s (%s): %s -> %s", sym, side, sl, res["sl"])
        if res["closed"]:
            close_status, exit_ms = res["status"], res["exit_ms"]
            slip = settings.tp_slippage_pct if close_status == "CLOSED_TP" else settings.stop_slippage_pct
            exit_price = apply_slippage(res["exit_price"], "sell" if side == "LONG" else "buy", slip)
        checked_ms = res["checked_ms"] if not res["closed"] else exit_ms

        # Funding is a real cash flow on perps: charge every settlement the position sat through.
        if checked_ms // HOUR_MS > since_ms // HOUR_MS:
            for f_ts, rate in await market.fetch_funding_history(sym, since_ms):
                if since_ms < f_ts <= checked_ms:
                    ref_px = current_price or entry_price
                    funding_paid += amount * ref_px * rate * (1.0 if side == "LONG" else -1.0)
        await db.update_position_progress(
            int(pos["id"]), last_checked_ms=checked_ms, funding_paid_usd=round(funding_paid, 6),
            last_trail_candle_ms=trail_candle_ms,
        )
    else:
        if active_exchange_syms is not None and sym not in active_exchange_syms:
            close_status = "CLOSED_EXCHANGE"
            exit_price = await broker.fetch_last_exit_fill(sym, side, opened_ms) or current_price
        elif trail_event is not None:
            moved, new_sl = compute_trailing_stop_update(
                side=side, entry_price=entry_price, current_price=trail_event[1], initial_sl=initial_sl,
                current_sl=sl, atr=atr, breakeven_trigger_r=settings.breakeven_trigger_r,
                trailing_atr_mult=settings.trailing_atr_mult, move_to_breakeven=settings.move_to_breakeven,
            )
            # The DB only changes once the exchange has accepted the new stop.
            if not moved or await broker.update_exchange_stop_loss(sym, side, amount, new_sl):
                if moved:
                    await db.update_position_stop(int(pos["id"]), new_sl, True)
                    logger.info("Trailed SL on %s (%s): %s -> %s", sym, side, sl, new_sl)
                await db.update_position_progress(
                    int(pos["id"]), last_checked_ms=now_ms, funding_paid_usd=funding_paid,
                    last_trail_candle_ms=trail_candle_ms,
                )

    if not close_status or exit_price is None:
        return

    fees_usd, pnl_usd, pnl_pct, r_mult = calculate_net_futures_pnl(
        side=side,
        entry_price=entry_price,
        exit_price=exit_price,
        amount=amount,
        margin_usd=float(pos["margin_usd"]),
        risk_usd=float(pos.get("risk_usd") or 0.0),
        taker_fee_pct=settings.taker_fee_pct,
        funding_paid_usd=funding_paid,
    )

    await db.close_position(
        position_id=int(pos["id"]),
        exit_price=exit_price,
        status=close_status,
        fees_usd=fees_usd,
        realized_pnl_usd=pnl_usd,
        realized_pnl_pct=pnl_pct,
        r_multiple=r_mult,
    )

    wallet = await db.get_live_wallet_summary()
    emoji = "✅" if pnl_usd >= 0 else "🛑"
    msg = (
        f"{emoji} <b>POSITION CLOSED ({close_status})</b>\n"
        f"Symbol: <b>{sym}</b> | {side} {pos['leverage']}x | Setup: {pos.get('setup_type') or 'quant'}\n"
        f"Entry: {entry_price} → Exit: {exit_price}\n"
        f"Net PnL: <b>${pnl_usd:+.2f} ({pnl_pct:+.2f}% margin | {r_mult:+.2f}R)</b> | "
        f"Fees: ${fees_usd:.2f} | Funding: ${funding_paid:+.2f}\n"
        f"Live Equity: <b>${wallet['live_equity_usd']} ({wallet['roi_pct']:+.2f}%)</b>"
    )
    logger.info("Closed %s %s %s NetPnL=$%.2f (%.2fR)", sym, side, close_status, pnl_usd, r_mult)
    await send_telegram_alert(msg)
