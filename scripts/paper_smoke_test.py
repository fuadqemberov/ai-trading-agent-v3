"""
End-to-end paper check WITHOUT Docker/Postgres/Redis: real exchange data, in-memory database.

  1. runs one real scan cycle (regime -> scanner -> quant engine);
  2. opens a paper BTC position through the normal audit/risk/broker path;
  3. replays real 1-minute candles through the position monitor;
  4. forces the stop and verifies the position closes with fees booked.

  python scripts/paper_smoke_test.py
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("AI_VETO_MODE", "off")

from app import worker  # noqa: E402
from app.collectors.indicators import compute_indicators, extract_latest_snapshot  # noqa: E402
from app.collectors.market import MarketCollector  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import db  # noqa: E402
from app.execution.broker import FuturesBrokerExecutor  # noqa: E402
from app.execution.position_manager import monitor_open_positions  # noqa: E402
from app.strategy.quant_engine import QuantSetup  # noqa: E402


class MemoryDB:
    """Drop-in replacement for the handful of Database methods the worker uses."""

    def __init__(self) -> None:
        self.positions: list[dict] = []
        self.signals: list[dict] = []

    def install(self) -> None:
        db.pool, db.redis = object(), None
        for name in [n for n in dir(self) if not n.startswith("_") and n != "install"]:
            if callable(getattr(self, name)):
                setattr(db, name, getattr(self, name))

    async def save_ohlcv(self, *a, **k): ...
    async def save_order(self, **k): return 1

    async def save_signal(self, **k):
        self.signals.append(k); return len(self.signals)

    async def open_position(self, **k):
        k.update(id=len(self.positions) + 1, status="OPEN", opened_at=datetime.now(timezone.utc),
                 initial_stop_loss=k["stop_loss"], trailing_active=False, funding_paid_usd=0.0,
                 last_checked_ms=None, last_trail_candle_ms=None)
        self.positions.append(k); return k["id"]

    async def get_open_positions(self): return [p for p in self.positions if p["status"] == "OPEN"]
    async def has_open_position(self, symbol): return any(p["symbol"] == symbol for p in await self.get_open_positions())
    async def count_open_positions(self): return len(await self.get_open_positions())
    async def count_open_positions_by_side(self, side): return sum(p["side"] == side for p in await self.get_open_positions())
    async def get_today_realized_loss_usd(self): return -sum(min(0.0, p.get("realized_pnl_usd") or 0.0) for p in self.positions)

    def _pos(self, pid): return next(p for p in self.positions if p["id"] == pid)

    async def update_position_stop(self, pid, new_sl, trailing): self._pos(pid).update(stop_loss=new_sl, trailing_active=trailing)

    async def update_position_progress(self, pid, *, last_checked_ms, funding_paid_usd, last_trail_candle_ms):
        p = self._pos(pid); p.update(last_checked_ms=last_checked_ms, funding_paid_usd=funding_paid_usd)
        if last_trail_candle_ms is not None:
            p["last_trail_candle_ms"] = last_trail_candle_ms

    async def close_position(self, *, position_id, **k): self._pos(position_id).update(k)

    async def get_live_wallet_summary(self):
        s = get_settings()
        realized = sum(p.get("realized_pnl_usd") or 0.0 for p in self.positions if p["status"] != "OPEN")
        used = sum(p["margin_usd"] for p in self.positions if p["status"] == "OPEN")
        eq = s.initial_equity_usd + realized
        return {"live_equity_usd": round(eq, 2), "free_balance_usd": round(eq - used, 2),
                "roi_pct": round(realized / s.initial_equity_usd * 100, 2)}


async def main() -> None:
    settings = get_settings()
    mem = MemoryDB(); mem.install()
    market, broker = MarketCollector(), FuturesBrokerExecutor()
    try:
        summary = await worker.run_cycle(market, broker, asyncio.Semaphore(settings.scan_concurrency))
        print("1) cycle:", summary, "| positions opened by real signals:", len(mem.positions))

        sym = "BTC/USDT:USDT"
        if not await mem.has_open_position(sym):
            df = compute_indicators(await market.fetch_ohlcv_df(sym, settings.timeframe, settings.ohlcv_limit))
            snap = extract_latest_snapshot(df)
            px, atr = snap["live_price"], snap["atr_14"]
            setup = QuantSetup(symbol=sym, side="LONG", setup_type="smoke_test", strength=9, entry_price=px,
                               stop_loss=px - atr * settings.atr_sl_mult, take_profit=px + atr * settings.atr_tp_mult,
                               atr=atr, reason="forced smoke-test entry", htf_trend="BULLISH")
            tickers = await market.exchange.fetch_tickers([sym])
            regime = await market.detect_btc_regime()
            await worker.audit_and_execute({"setup": setup, "snapshot": snap}, settings.timeframe, tickers, regime, {}, market, broker)
        pos = next(p for p in mem.positions if p["symbol"] == sym and p["status"] == "OPEN")
        w = await mem.get_live_wallet_summary()
        print(f"2) opened: {pos['side']} {pos['amount']} BTC @ {pos['entry_price']:.2f} | SL {pos['stop_loss']:.2f} | "
              f"TP {pos['take_profit']} | risk ${pos['risk_usd']} | margin ${pos['margin_usd']} | free ${w['free_balance_usd']}")

        pos["opened_at"] = datetime.now(timezone.utc) - timedelta(minutes=45)   # pretend it has been open for 45 min
        tickers = await market.exchange.fetch_tickers([sym])
        await monitor_open_positions(tickers, broker, market)
        print(f"3) replayed 1m candles: status={pos['status']} | checked up to "
              f"{datetime.fromtimestamp(pos['last_checked_ms'] / 1000, timezone.utc):%H:%M} UTC | SL {pos['stop_loss']:.2f}")

        if pos["status"] == "OPEN":
            pos["stop_loss"] = float(tickers[sym]["last"]) * 1.01                # stop above the market -> must exit now
            await monitor_open_positions(tickers, broker, market)
        w = await mem.get_live_wallet_summary()
        print(f"4) closed: {pos['status']} @ {pos['exit_price']:.2f} | net ${pos['realized_pnl_usd']:+.4f} "
              f"(fees ${pos['fees_usd']:.4f}) | equity ${w['live_equity_usd']}")
        assert pos["status"].startswith("CLOSED") and pos["fees_usd"] > 0
        print("SMOKE TEST PASSED")
    finally:
        await market.close(); await broker.close()


if __name__ == "__main__":
    asyncio.run(main())
