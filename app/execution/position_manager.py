import logging
from app.config import get_settings
from app.db import db
from app.execution.alerts import send_telegram_alert
from app.execution.broker import FuturesBrokerExecutor

logger = logging.getLogger("position-manager")


def calculate_net_futures_pnl(
    *,
    side: str,
    entry_price: float,
    exit_price: float,
    amount: float,
    margin_usd: float,
    risk_usd: float,
    taker_fee_pct: float = 0.0005,
) -> tuple[float, float, float, float]:
    """
    Realistic Futures PnL including entry + exit taker fees.
    Returns: (fees_usd, net_pnl_usd, net_pnl_pct_on_margin, r_multiple)
    """
    if side == "LONG":
        gross_pnl = (exit_price - entry_price) * amount
    else:
        gross_pnl = (entry_price - exit_price) * amount

    entry_notional = entry_price * amount
    exit_notional = exit_price * amount
    fees_usd = (entry_notional + exit_notional) * taker_fee_pct
    net_pnl = gross_pnl - fees_usd

    pnl_pct = (net_pnl / margin_usd * 100.0) if margin_usd > 0 else 0.0
    r_mult = (net_pnl / risk_usd) if risk_usd > 0 else 0.0
    return round(fees_usd, 2), round(net_pnl, 2), round(pnl_pct, 2), round(r_mult, 2)


def compute_trailing_stop_update(
    *,
    side: str,
    entry_price: float,
    current_price: float,
    initial_sl: float,
    current_sl: float,
    atr: float,
    breakeven_trigger_r: float,
    trailing_atr_mult: float,
    fee_buffer_pct: float = 0.0012,
) -> tuple[bool, float]:
    """
    Auto Breakeven & ATR Trailing Stop logic:
    - Once price moves >= breakeven_trigger_r * initial_risk in favor, moves SL to Breakeven (+fee buffer).
    - As price continues moving in favor, trails SL by trailing_atr_mult * ATR (never loosens SL).
    Returns: (should_update, new_sl)
    """
    initial_risk = abs(entry_price - initial_sl)
    if initial_risk <= 0:
        return False, current_sl

    if side == "LONG":
        r_now = (current_price - entry_price) / initial_risk
        if r_now < breakeven_trigger_r:
            return False, current_sl
        be_price = entry_price * (1.0 + fee_buffer_pct)
        trail_price = current_price - (atr * trailing_atr_mult) if atr > 0 else be_price
        candidate = round(max(be_price, trail_price), 6)
        if candidate > current_sl * 1.0005:  # Avoid tiny noise updates
            return True, candidate
    else:  # SHORT
        r_now = (entry_price - current_price) / initial_risk
        if r_now < breakeven_trigger_r:
            return False, current_sl
        be_price = entry_price * (1.0 - fee_buffer_pct)
        trail_price = current_price + (atr * trailing_atr_mult) if atr > 0 else be_price
        candidate = round(min(be_price, trail_price), 6)
        if candidate < current_sl * 0.9995:
            return True, candidate

    return False, current_sl


async def monitor_open_positions(tickers: dict[str, dict], broker: FuturesBrokerExecutor) -> None:
    settings = get_settings()
    open_positions = await db.get_open_positions()
    if not open_positions:
        return

    active_exchange_syms = await broker.fetch_active_exchange_symbols()

    for pos in open_positions:
        sym = pos["symbol"]
        ticker = tickers.get(sym)
        if not ticker or not ticker.get("last"):
            continue

        current_price = float(ticker["last"])
        side = pos["side"]
        entry_price = float(pos["entry_price"])
        initial_sl = float(pos.get("initial_stop_loss") or pos["stop_loss"])
        sl = float(pos["stop_loss"])
        tp = float(pos["take_profit"])
        atr = float(pos.get("atr_at_entry") or 0.0)

        # 1. Check Breakeven & Trailing Stop upgrade before exit checks
        if settings.enable_breakeven_trailing:
            should_move, new_sl = compute_trailing_stop_update(
                side=side,
                entry_price=entry_price,
                current_price=current_price,
                initial_sl=initial_sl,
                current_sl=sl,
                atr=atr,
                breakeven_trigger_r=settings.breakeven_trigger_r,
                trailing_atr_mult=settings.trailing_atr_mult,
            )
            if should_move:
                updated_exch = await broker.update_exchange_stop_loss(sym, side, float(pos["amount"]), new_sl)
                if updated_exch:
                    await db.update_position_stop(int(pos["id"]), new_sl, True)
                    was_trailing = bool(pos.get("trailing_active"))
                    sl = new_sl
                    logger.info("Moved SL on %s (%s) -> %s", sym, side, new_sl)
                    if not was_trailing:
                        await send_telegram_alert(
                            f"🛡️ <b>BREAKEVEN / TRAILING ACTIVATED</b>\n"
                            f"{sym} ({side}) hit +{settings.breakeven_trigger_r}R!\n"
                            f"Stop-Loss moved safely to <b>{new_sl}</b> (Entry: {entry_price})"
                        )

        # 2. Check SL/TP exit
        close_status = None
        exit_price = current_price

        if pos["mode"] == "paper":
            if side == "LONG":
                if current_price <= sl:
                    close_status = "CLOSED_TRAILING_SL" if pos.get("trailing_active") else "CLOSED_SL"
                    exit_price = sl
                elif current_price >= tp:
                    close_status = "CLOSED_TP"
                    exit_price = tp
            else:
                if current_price >= sl:
                    close_status = "CLOSED_TRAILING_SL" if pos.get("trailing_active") else "CLOSED_SL"
                    exit_price = sl
                elif current_price <= tp:
                    close_status = "CLOSED_TP"
                    exit_price = tp
        else:
            if active_exchange_syms is not None and sym not in active_exchange_syms:
                close_status = "CLOSED_EXCHANGE"
                exit_price = current_price

        if not close_status:
            continue

        fees_usd, pnl_usd, pnl_pct, r_mult = calculate_net_futures_pnl(
            side=side,
            entry_price=entry_price,
            exit_price=exit_price,
            amount=float(pos["amount"]),
            margin_usd=float(pos["margin_usd"]),
            risk_usd=float(pos.get("risk_usd") or 15.0),
            taker_fee_pct=settings.taker_fee_pct,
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

        if pnl_usd < 0 and db.redis:
            new_loss = await db.redis.incrbyfloat("risk:daily_loss_usd", abs(pnl_usd))
            ttl = await db.redis.ttl("risk:daily_loss_usd")
            if ttl < 0:
                await db.redis.expire("risk:daily_loss_usd", 86400)
            logger.info("Daily realized loss tracker: $%.2f", new_loss)

        wallet = await db.get_live_wallet_summary()
        emoji = "✅" if pnl_usd >= 0 else "🛑"
        msg = (
            f"{emoji} <b>POSITION CLOSED ({close_status})</b>\n"
            f"Symbol: <b>{sym}</b> | {side} {pos['leverage']}x | Setup: {pos.get('setup_type') or 'quant'}\n"
            f"Entry: {entry_price} → Exit: {exit_price}\n"
            f"Net PnL: <b>${pnl_usd:+.2f} ({pnl_pct:+.2f}% margin | {r_mult:+.2f}R)</b> | Fees: ${fees_usd}\n"
            f"Live Equity: <b>${wallet['live_equity_usd']} ({wallet['roi_pct']:+.2f}%)</b>"
        )
        logger.info("Closed %s %s %s NetPnL=$%.2f (%.2fR)", sym, side, close_status, pnl_usd, r_mult)
        await send_telegram_alert(msg)
