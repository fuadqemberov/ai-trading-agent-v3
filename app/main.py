import json
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from dataclasses import replace
from app.backtest.portfolio import config_from_settings, run_portfolio_backtest
from app.collectors.market import MarketCollector
from app.config import get_settings
from app.db import db
from app.execution.position_manager import calculate_net_futures_pnl


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await db.connect()
    yield
    await db.close()


app = FastAPI(title="Quant+AI Futures Trading Agent v3 API", version="3.0.0", lifespan=lifespan)


class BacktestRequest(BaseModel):
    """Portfolio backtest of the CURRENT .env strategy over the given symbols (BTC is always added for the regime filter)."""
    symbols: list[str] = Field(default_factory=lambda: ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"], max_length=12)
    candles: int = Field(default=3000, ge=600, le=6000)
    initial_capital: float = 1000.0


@app.get("/health")
async def health():
    settings = get_settings()
    kill_switch = await db.redis.get("risk:kill_switch") if db.redis else None
    daily_loss = float(await db.redis.get("risk:daily_loss_usd") or 0.0) if db.redis else 0.0
    wallet = await db.get_live_wallet_summary() if db.pool else {}
    return {
        "status": "ok",
        "version": "3.0.0",
        "mode": settings.trading_mode,
        "exchange": settings.exchange_id,
        "timeframes": f"{settings.timeframe} / {settings.htf_timeframe}",
        "leverage": settings.effective_leverage,
        "risk_per_trade_pct": settings.risk_per_trade_pct * 100,
        "btc_regime_filter": settings.enable_btc_regime_filter,
        "breakeven_trailing": settings.enable_breakeven_trailing,
        "live_equity_usd": wallet.get("live_equity_usd"),
        "open_positions": wallet.get("open_positions"),
        "daily_realized_loss_usd": round(daily_loss, 2),
        "kill_switch_active": kill_switch == "1",
    }


@app.get("/wallet")
async def wallet():
    """Live compounding virtual wallet balance, ROI, fees paid, and margin exposure."""
    return await db.get_live_wallet_summary()


@app.get("/analytics")
async def analytics():
    """Performance statistics: Win Rate, Profit Factor, Expectancy, Avg R-Multiple, Setup Breakdown."""
    return await db.get_performance_analytics()


@app.get("/regime")
async def btc_regime():
    if not db.redis:
        return {"status": "redis unavailable"}
    raw = await db.redis.get("regime:btc")
    return json.loads(raw) if raw else {"status": "waiting for first cycle"}


@app.get("/scanner")
async def scanner_status():
    if not db.redis:
        return {"status": "redis unavailable"}
    raw = await db.redis.get("scanner:latest")
    return json.loads(raw) if raw else {"status": "waiting for first cycle"}


@app.get("/positions")
async def list_positions(status: str = "ALL", limit: int = 30):
    assert db.pool is not None
    if status.upper() == "OPEN":
        rows = await db.pool.fetch(
            "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at DESC LIMIT $1",
            min(limit, 100),
        )
    else:
        rows = await db.pool.fetch(
            "SELECT * FROM positions ORDER BY opened_at DESC LIMIT $1",
            min(limit, 100),
        )
    return [dict(r) for r in rows]


@app.post("/positions/{position_id}/close")
async def manual_close_position(position_id: int, exit_price: float):
    settings = get_settings()
    assert db.pool is not None
    pos = await db.pool.fetchrow("SELECT * FROM positions WHERE id = $1 AND status = 'OPEN'", position_id)
    if not pos:
        raise HTTPException(status_code=404, detail="Open position not found")
    fees_usd, pnl_usd, pnl_pct, r_mult = calculate_net_futures_pnl(
        side=pos["side"],
        entry_price=float(pos["entry_price"]),
        exit_price=exit_price,
        amount=float(pos["amount"]),
        margin_usd=float(pos["margin_usd"]),
        risk_usd=float(pos.get("risk_usd") or 0.0),
        taker_fee_pct=settings.taker_fee_pct,
        funding_paid_usd=float(pos.get("funding_paid_usd") or 0.0),
    )
    await db.close_position(
        position_id=position_id,
        exit_price=exit_price,
        status="CLOSED_MANUAL",
        fees_usd=fees_usd,
        realized_pnl_usd=pnl_usd,
        realized_pnl_pct=pnl_pct,
        r_multiple=r_mult,
    )
    return {
        "position_id": position_id,
        "status": "CLOSED_MANUAL",
        "fees_usd": fees_usd,
        "realized_pnl_usd": pnl_usd,
        "r_multiple": r_mult,
    }


@app.get("/signals")
async def recent_signals(limit: int = 20):
    assert db.pool is not None
    rows = await db.pool.fetch(
        """
        SELECT id, created_at, symbol, timeframe, action, setup_type, ai_verdict, btc_regime,
               confidence, entry_price, stop_loss, take_profit, leverage, funding_rate,
               reasoning, risk_approved, risk_note
        FROM agent_signals
        ORDER BY created_at DESC
        LIMIT $1
        """,
        min(limit, 100),
    )
    return [dict(r) for r in rows]


@app.get("/orders")
async def recent_orders(limit: int = 20):
    assert db.pool is not None
    rows = await db.pool.fetch(
        """
        SELECT id, created_at, signal_id, mode, market_type, exchange, symbol, side,
               leverage, margin_mode, amount, price, stop_loss, take_profit, status, exchange_order_id
        FROM orders
        ORDER BY created_at DESC
        LIMIT $1
        """,
        min(limit, 100),
    )
    return [dict(r) for r in rows]


@app.post("/risk/kill-switch/{state}")
async def set_kill_switch(state: str):
    if state not in ("on", "off"):
        raise HTTPException(status_code=400, detail="Use 'on' or 'off'")
    assert db.redis is not None
    await db.redis.set("risk:kill_switch", "1" if state == "on" else "0")
    return {"kill_switch": state}


@app.post("/backtest")
async def run_backtest(req: BacktestRequest):
    settings = get_settings()
    market = MarketCollector()
    try:
        symbols = list(dict.fromkeys(["BTC/USDT:USDT", *req.symbols]))
        data = {s: await market.fetch_history_df(s, settings.timeframe, req.candles) for s in symbols}
        cfg = replace(config_from_settings(settings), initial_equity=req.initial_capital)
        result = run_portfolio_backtest(data, None, cfg)
        metrics = {k: v for k, v in result.items() if not k.startswith("_")}
        metrics["note"] = "Funding payments are not included in API backtests; use scripts/backtest.py for full history."
        run_id = await db.save_backtest(
            symbol=",".join(symbols),
            timeframe=settings.timeframe,
            strategy_name="v3_portfolio",
            params=req.model_dump(),
            metrics=json.loads(json.dumps(metrics, default=float)),
        )
        return {"backtest_id": run_id, "metrics": metrics}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        await market.close()
