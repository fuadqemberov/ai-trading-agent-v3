import asyncio
import json
import logging
import time
from datetime import datetime
from app.agent.llm_reasoner import audit_setup_with_ai
from app.collectors.indicators import compute_indicators, extract_latest_snapshot
from app.collectors.macro_fundamental import fetch_fundamental_snapshot, fetch_macro_snapshot
from app.collectors.market import MarketCollector
from app.collectors.news_web import fetch_rss_news, fetch_web_context
from app.config import get_settings
from app.db import db
from app.execution.alerts import send_telegram_alert
from app.execution.broker import FuturesBrokerExecutor, OrderRejected
from app.execution.position_manager import monitor_open_positions
from app.execution.risk import evaluate_risk, precheck_risk, start_symbol_cooldown
from app.strategy.quant_engine import (
    QuantSetup,
    detect_htf_trend,
    evaluate_quant_setup,
    passes_funding_crowd_filter,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("quant-futures-v3")

# Signals already handled, keyed by "<symbol>|<signal candle>". A closed candle keeps producing the
# same setup on every poll until the next candle closes; without this the bot re-audited (and could
# enter) the same signal ~30 times per hour at ever worse prices.
_seen_signals: dict[str, float] = {}


async def _signal_already_handled(key: str, ttl_seconds: int) -> bool:
    if db.redis:
        return not await db.redis.set(f"signal:seen:{key}", "1", ex=ttl_seconds, nx=True)
    now = time.time()
    for k in [k for k, exp in _seen_signals.items() if exp < now]:
        _seen_signals.pop(k, None)
    if key in _seen_signals:
        return True
    _seen_signals[key] = now + ttl_seconds
    return False


def _signal_age_seconds(signal_time_iso: str | None, timeframe_hours: int) -> float | None:
    """Seconds elapsed since the signal candle CLOSED."""
    if not signal_time_iso:
        return None
    closed_at = datetime.fromisoformat(signal_time_iso).timestamp() + timeframe_hours * 3600
    return time.time() - closed_at


async def scan_single_coin(
    symbol: str,
    timeframe: str,
    htf_timeframe: str,
    btc_regime: dict,
    market: MarketCollector,
    sem: asyncio.Semaphore,
) -> dict | None:
    settings = get_settings()
    async with sem:
        try:
            df_primary, df_htf = await asyncio.gather(
                market.fetch_ohlcv_df(symbol, timeframe=timeframe, limit=settings.ohlcv_limit),
                market.fetch_ohlcv_df(symbol, timeframe=htf_timeframe, limit=500),
            )
            # EMA200 on fewer candles is not an EMA200: young listings are skipped, not guessed.
            if len(df_primary) < 260 or len(df_htf) < 202:
                return None

            # Store latest 2 candles to keep TimescaleDB lean
            rows = [
                (
                    r.time.to_pydatetime(),
                    symbol,
                    timeframe,
                    float(r.open),
                    float(r.high),
                    float(r.low),
                    float(r.close),
                    float(r.volume),
                )
                for r in df_primary.tail(2).itertuples(index=False)
            ]
            await db.save_ohlcv(symbol, timeframe, rows)

            ind_primary = compute_indicators(df_primary)
            ind_htf = compute_indicators(df_htf)

            htf_trend = detect_htf_trend(ind_htf)
            if htf_trend == "NEUTRAL":
                return None

            snapshot = extract_latest_snapshot(ind_primary)
            setup = evaluate_quant_setup(
                symbol=symbol,
                snapshot=snapshot,
                htf_trend=htf_trend,
                btc_regime=btc_regime,
                enable_btc_filter=settings.enable_btc_regime_filter,
                params=settings.strategy_params,
            )
            if not setup:
                return None

            age = _signal_age_seconds(snapshot.get("signal_time"), settings.timeframe_hours)
            if age is None or age > settings.signal_max_age_seconds:
                logger.debug("Stale signal on %s ignored (age %s s)", symbol, age)
                return None

            return {"setup": setup, "snapshot": snapshot}
        except Exception as exc:
            logger.debug("Scan error for %s: %s", symbol, exc)
            return None


async def audit_and_execute(
    candidate: dict,
    timeframe: str,
    tickers: dict[str, dict],
    btc_regime: dict,
    macro: dict,
    market: MarketCollector,
    broker: FuturesBrokerExecutor,
) -> None:
    settings = get_settings()
    setup: QuantSetup = candidate["setup"]
    snapshot: dict = candidate["snapshot"]

    # 0. One decision per signal candle, and no LLM call for a trade the portfolio cannot take
    ttl = settings.timeframe_hours * 3600
    if await _signal_already_handled(f"{setup.symbol}|{snapshot.get('signal_time')}", ttl):
        return
    blocked = await precheck_risk(setup)
    if blocked:
        logger.info("%s %s skipped before audit: %s", setup.symbol, setup.side, blocked)
        return

    # 1. Funding Rate Crowd Filter BEFORE spending LLM tokens
    funding_rate = await market.fetch_funding_rate(setup.symbol)
    funding_ok, funding_note = passes_funding_crowd_filter(
        setup.side,
        funding_rate,
        settings.max_funding_rate_long,
        settings.min_funding_rate_short,
    )
    if not funding_ok:
        logger.info("%s %s skipped by funding filter: %s", setup.symbol, setup.side, funding_note)
        return

    # 2. Gather News, Web & Fundamental context for AI Veto Audit
    news, web_ctx, fundamental = [], {}, {}
    if settings.ai_enabled:  # context is only useful to the LLM; skip the HTTP calls in quant-only mode
        news, web_ctx, fundamental = await asyncio.gather(
            fetch_rss_news(setup.symbol),
            fetch_web_context(setup.symbol),
            fetch_fundamental_snapshot(setup.symbol),
        )

    context = {
        "proposed_trade": {
            "symbol": setup.symbol,
            "side": setup.side,
            "setup_type": setup.setup_type,
            "entry_price": setup.entry_price,
            "stop_loss": setup.stop_loss,
            "take_profit": setup.take_profit,
            "htf_trend": setup.htf_trend,
            "quant_reason": setup.reason,
        },
        "btc_market_regime": btc_regime,
        "funding_rate": funding_rate,
        "funding_status": funding_note,
        "ticker": market.format_ticker(setup.symbol, tickers.get(setup.symbol)),
        "technical_indicators": snapshot,
        "macro_data": macro,
        "fundamental_data": fundamental,
        "news": news,
        "web": web_ctx,
    }

    # 3. AI Chief Risk Officer Audit (APPROVE or VETO)
    ai_decision = await audit_setup_with_ai(context)

    # 4. Deterministic Fixed-Fractional Risk & Correlation Guardrails
    verdict = await evaluate_risk(setup, ai_decision)

    signal_id = await db.save_signal(
        symbol=setup.symbol,
        timeframe=timeframe,
        action=setup.side if ai_decision.verdict == "APPROVE" else "HOLD",
        setup_type=setup.setup_type,
        ai_verdict=ai_decision.verdict,
        btc_regime=btc_regime["regime"],
        confidence=ai_decision.conviction,
        entry_price=setup.entry_price,
        stop_loss=verdict.stop_loss or setup.stop_loss,
        take_profit=verdict.take_profit or setup.take_profit,
        leverage=verdict.leverage,
        funding_rate=funding_rate,
        reasoning=ai_decision.reasoning,
        context=context,
        risk_approved=verdict.approved,
        risk_note=verdict.note,
    )

    logger.info(
        "%s [%s %s] | AI=%s (%.2f, x%.2f) | Risk=%s (%s)",
        setup.symbol,
        setup.side,
        setup.setup_type,
        ai_decision.verdict,
        ai_decision.conviction,
        ai_decision.risk_multiplier,
        "APPROVED" if verdict.approved else "BLOCKED",
        verdict.note,
    )

    alert_lines = [
        f"<b>Quant+AI Futures v3 | {setup.symbol} ({timeframe})</b>",
        f"Setup: <b>{setup.side}</b> ({setup.setup_type}) | HTF: {setup.htf_trend} | BTC: {btc_regime['regime']}",
        f"AI Audit: <b>{ai_decision.verdict}</b> (conv: {ai_decision.conviction:.2f}, size_mult: {ai_decision.risk_multiplier})",
        f"Funding: {funding_rate} | Price: {setup.entry_price}",
        f"Risk: {'✅ APPROVED' if verdict.approved else '⛔ BLOCKED'} ({verdict.note})",
        f"Audit Note: {ai_decision.reasoning}",
    ]

    order_res = None
    if verdict.approved:
        try:
            order_res = await broker.open_futures_position(
                symbol=setup.symbol,
                side=setup.side,
                amount=verdict.position_size_base,
                price=setup.entry_price,
                leverage=verdict.leverage,
                margin_mode=verdict.margin_mode,
                stop_loss=verdict.stop_loss,
                take_profit=verdict.take_profit,
            )
        except OrderRejected as exc:
            logger.error("Order rejected: %s", exc)
            alert_lines.append(f"⚠️ Order NOT opened: {exc}")

    if order_res:
        await start_symbol_cooldown(setup.symbol)
        await db.save_order(
            signal_id=signal_id,
            mode=broker.mode,
            market_type=broker.market_type,
            exchange=broker.exchange_id,
            symbol=setup.symbol,
            side=setup.side,
            leverage=verdict.leverage,
            margin_mode=verdict.margin_mode,
            amount=order_res["amount"],
            price=order_res["price"],
            stop_loss=verdict.stop_loss,
            take_profit=verdict.take_profit,
            status=order_res["status"],
            exchange_order_id=order_res["exchange_order_id"],
            raw_response=order_res["raw"],
        )
        await db.open_position(
            signal_id=signal_id,
            mode=broker.mode,
            exchange=broker.exchange_id,
            symbol=setup.symbol,
            side=setup.side,
            setup_type=setup.setup_type,
            leverage=verdict.leverage,
            margin_mode=verdict.margin_mode,
            amount=order_res["amount"],
            entry_price=order_res["price"],
            margin_usd=verdict.margin_usd,
            notional_usd=verdict.notional_usd,
            risk_usd=verdict.risk_usd,
            atr_at_entry=setup.atr,
            stop_loss=verdict.stop_loss,
            take_profit=verdict.take_profit,
        )
        alert_lines.append(
            f"🚀 Opened [{broker.mode.upper()}]: {setup.side} {verdict.leverage}x @ {order_res['price']}\n"
            f"Risk: ${verdict.risk_usd} | Margin: ${verdict.margin_usd} | Notional: ${verdict.notional_usd}\n"
            f"ATR SL: {verdict.stop_loss} | TP: {verdict.take_profit}"
        )

    await send_telegram_alert("\n".join(alert_lines))


async def run_cycle(market: MarketCollector, broker: FuturesBrokerExecutor, sem: asyncio.Semaphore) -> dict:
    """One full scan -> monitor -> audit -> execute pass. Returns a small summary (used by tests and the smoke script)."""
    settings = get_settings()
    # 1. Detect BTC Market Regime (4h + 1h)
    btc_regime = await market.detect_btc_regime()
    if db.redis:
        await db.redis.set("regime:btc", json.dumps(btc_regime), ex=600)

    # 2. Scan ALL Futures coins (Stage 1: 1 API call)
    selected_symbols, tickers, summary = await market.scan_all_futures_coins()
    if db.redis:
        await db.redis.set("scanner:latest", json.dumps(summary), ex=600)

    # 3. Monitor OPEN positions (Breakeven + ATR Trailing Stop + SL/TP Exits + Live Equity PnL)
    await monitor_open_positions(tickers, broker, market)

    # 4. Stage 2: Deep Quant Scan (1h + 4h HTF + ADX + Donchian/EMA20 Pullback)
    scan_results = await asyncio.gather(
        *(
            scan_single_coin(
                sym,
                settings.timeframe,
                settings.htf_timeframe,
                btc_regime,
                market,
                sem,
            )
            for sym in selected_symbols
        )
    )
    candidates = [r for r in scan_results if r is not None]
    candidates.sort(key=lambda x: x["setup"].strength, reverse=True)

    logger.info(
        "Cycle done | BTC=%s ($%s) | perps=%d | scanned=%d | quant_setups=%d",
        btc_regime["regime"],
        btc_regime["btc_price"],
        summary["total_usdt_perps_on_exchange"],
        len(selected_symbols),
        len(candidates),
    )

    # 5. AI Veto Audit & Execution for strongest setups
    if candidates:
        macro = await fetch_macro_snapshot()
        for cand in candidates[: settings.max_ai_calls_per_cycle]:
            try:
                await audit_and_execute(
                    cand,
                    settings.timeframe,
                    tickers,
                    btc_regime,
                    macro,
                    market,
                    broker,
                )
            except Exception as exc:
                logger.exception("Error auditing %s: %s", cand["setup"].symbol, exc)

    return {"btc_regime": btc_regime["regime"], "scanned": len(selected_symbols), "setups": len(candidates)}


async def run_forever() -> None:
    settings = get_settings()
    await db.connect()
    market = MarketCollector()
    broker = FuturesBrokerExecutor()
    sem = asyncio.Semaphore(settings.scan_concurrency)

    logger.info(
        "Quant+AI Futures Agent v3 started | mode=%s | tf=%s/%s | lev=%sx | risk=%.2f%%/trade | btc_filter=%s | ai_veto=%s",
        settings.trading_mode,
        settings.timeframe,
        settings.htf_timeframe,
        settings.effective_leverage,
        settings.risk_per_trade_pct * 100,
        settings.enable_btc_regime_filter,
        "ON" if settings.ai_enabled else "OFF (quant-only)",
    )
    if settings.trading_mode == "live" and not settings.ai_enabled and settings.ai_veto_mode != "off":
        logger.warning("LIVE mode without an LLM key: running quant-only. Set AI_VETO_MODE=off to acknowledge.")

    try:
        while True:
            try:
                await run_cycle(market, broker, sem)
            except Exception as exc:
                logger.exception("Cycle error: %s", exc)

            await asyncio.sleep(settings.poll_interval_seconds)
    finally:
        await market.close()
        await broker.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(run_forever())
