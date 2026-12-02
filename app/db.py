import json
from typing import Any, Optional
import asyncpg
import redis.asyncio as aioredis
from app.config import get_settings


class Database:
    def __init__(self) -> None:
        self.pool: Optional[asyncpg.Pool] = None
        self.redis: Optional[aioredis.Redis] = None

    async def connect(self) -> None:
        settings = get_settings()
        self.pool = await asyncpg.create_pool(
            dsn=settings.database_url,
            min_size=1,
            max_size=10,
        )
        self.redis = aioredis.from_url(settings.redis_url, decode_responses=True)
        await self._ensure_v3_schema()

    async def _ensure_v3_schema(self) -> None:
        """Safely auto-migrates existing v1/v2 Postgres volumes to v3 on startup."""
        if not self.pool:
            return
        async with self.pool.acquire() as conn:
            # agent_signals upgrades
            await conn.execute("ALTER TABLE agent_signals ADD COLUMN IF NOT EXISTS leverage INTEGER NOT NULL DEFAULT 3;")
            await conn.execute("ALTER TABLE agent_signals ADD COLUMN IF NOT EXISTS funding_rate DOUBLE PRECISION;")
            await conn.execute("ALTER TABLE agent_signals ADD COLUMN IF NOT EXISTS setup_type TEXT;")
            await conn.execute("ALTER TABLE agent_signals ADD COLUMN IF NOT EXISTS ai_verdict TEXT;")
            await conn.execute("ALTER TABLE agent_signals ADD COLUMN IF NOT EXISTS btc_regime TEXT;")

            # orders upgrades
            await conn.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS market_type TEXT NOT NULL DEFAULT 'future';")
            await conn.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS leverage INTEGER NOT NULL DEFAULT 3;")
            await conn.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS margin_mode TEXT NOT NULL DEFAULT 'isolated';")

            # positions table & upgrades
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS positions (
                    id                BIGSERIAL PRIMARY KEY,
                    opened_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    closed_at         TIMESTAMPTZ,
                    signal_id         BIGINT REFERENCES agent_signals(id),
                    mode              TEXT        NOT NULL,
                    exchange          TEXT        NOT NULL,
                    symbol            TEXT        NOT NULL,
                    side              TEXT        NOT NULL,
                    setup_type        TEXT,
                    leverage          INTEGER     NOT NULL DEFAULT 3,
                    margin_mode       TEXT        NOT NULL DEFAULT 'isolated',
                    amount            DOUBLE PRECISION NOT NULL,
                    entry_price       DOUBLE PRECISION NOT NULL,
                    exit_price        DOUBLE PRECISION,
                    margin_usd        DOUBLE PRECISION NOT NULL,
                    notional_usd      DOUBLE PRECISION NOT NULL,
                    risk_usd          DOUBLE PRECISION NOT NULL DEFAULT 15.0,
                    atr_at_entry      DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    initial_stop_loss DOUBLE PRECISION NOT NULL,
                    stop_loss         DOUBLE PRECISION NOT NULL,
                    take_profit       DOUBLE PRECISION,
                    trailing_active   BOOLEAN     NOT NULL DEFAULT FALSE,
                    status            TEXT        NOT NULL DEFAULT 'OPEN',
                    fees_usd          DOUBLE PRECISION DEFAULT 0.0,
                    realized_pnl_usd  DOUBLE PRECISION,
                    realized_pnl_pct  DOUBLE PRECISION,
                    r_multiple        DOUBLE PRECISION
                );
                """
            )
            await conn.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS setup_type TEXT;")
            await conn.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS risk_usd DOUBLE PRECISION NOT NULL DEFAULT 15.0;")
            await conn.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS atr_at_entry DOUBLE PRECISION NOT NULL DEFAULT 0.0;")
            await conn.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS initial_stop_loss DOUBLE PRECISION;")
            await conn.execute("UPDATE positions SET initial_stop_loss = stop_loss WHERE initial_stop_loss IS NULL;")
            await conn.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS trailing_active BOOLEAN NOT NULL DEFAULT FALSE;")
            await conn.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS fees_usd DOUBLE PRECISION DEFAULT 0.0;")
            await conn.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS r_multiple DOUBLE PRECISION;")
            # v3.1: trailing-only exits (no TP), funding accrual and candle-accurate paper fills
            await conn.execute("ALTER TABLE positions ALTER COLUMN take_profit DROP NOT NULL;")
            await conn.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS funding_paid_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0;")
            await conn.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS last_checked_ms BIGINT;")
            await conn.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS last_trail_candle_ms BIGINT;")

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()
        if self.redis:
            await self.redis.aclose()

    async def save_ohlcv(self, symbol: str, timeframe: str, rows: list[tuple]) -> None:
        if not self.pool or not rows:
            return
        query = """
            INSERT INTO ohlcv (time, symbol, timeframe, open, high, low, close, volume)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (time, symbol, timeframe) DO UPDATE
            SET open = EXCLUDED.open,
                high = EXCLUDED.high,
                low = EXCLUDED.low,
                close = EXCLUDED.close,
                volume = EXCLUDED.volume
        """
        async with self.pool.acquire() as conn:
            await conn.executemany(query, rows)

    async def save_signal(
        self,
        *,
        symbol: str,
        timeframe: str,
        action: str,
        setup_type: Optional[str],
        ai_verdict: str,
        btc_regime: str,
        confidence: float,
        entry_price: Optional[float],
        stop_loss: Optional[float],
        take_profit: Optional[float],
        leverage: int,
        funding_rate: Optional[float],
        reasoning: str,
        context: dict[str, Any],
        risk_approved: bool,
        risk_note: str,
    ) -> int:
        assert self.pool is not None
        row = await self.pool.fetchrow(
            """
            INSERT INTO agent_signals
                (symbol, timeframe, action, setup_type, ai_verdict, btc_regime, confidence,
                 entry_price, stop_loss, take_profit, leverage, funding_rate,
                 reasoning, context_json, risk_approved, risk_note)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14::jsonb, $15, $16)
            RETURNING id
            """,
            symbol,
            timeframe,
            action,
            setup_type,
            ai_verdict,
            btc_regime,
            confidence,
            entry_price,
            stop_loss,
            take_profit,
            leverage,
            funding_rate,
            reasoning,
            json.dumps(context),
            risk_approved,
            risk_note,
        )
        return int(row["id"])

    async def save_order(
        self,
        *,
        signal_id: int,
        mode: str,
        market_type: str,
        exchange: str,
        symbol: str,
        side: str,
        leverage: int,
        margin_mode: str,
        amount: float,
        price: float,
        stop_loss: Optional[float],
        take_profit: Optional[float],
        status: str,
        exchange_order_id: Optional[str],
        raw_response: dict[str, Any],
    ) -> int:
        assert self.pool is not None
        row = await self.pool.fetchrow(
            """
            INSERT INTO orders
                (signal_id, mode, market_type, exchange, symbol, side, leverage, margin_mode,
                 amount, price, stop_loss, take_profit, status, exchange_order_id, raw_response)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15::jsonb)
            RETURNING id
            """,
            signal_id,
            mode,
            market_type,
            exchange,
            symbol,
            side,
            leverage,
            margin_mode,
            amount,
            price,
            stop_loss,
            take_profit,
            status,
            exchange_order_id,
            json.dumps(raw_response),
        )
        return int(row["id"])

    async def open_position(
        self,
        *,
        signal_id: int,
        mode: str,
        exchange: str,
        symbol: str,
        side: str,
        setup_type: str,
        leverage: int,
        margin_mode: str,
        amount: float,
        entry_price: float,
        margin_usd: float,
        notional_usd: float,
        risk_usd: float,
        atr_at_entry: float,
        stop_loss: float,
        take_profit: Optional[float],
    ) -> int:
        assert self.pool is not None
        row = await self.pool.fetchrow(
            """
            INSERT INTO positions
                (signal_id, mode, exchange, symbol, side, setup_type, leverage, margin_mode,
                 amount, entry_price, margin_usd, notional_usd, risk_usd, atr_at_entry,
                 initial_stop_loss, stop_loss, take_profit, trailing_active, status)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $15, $16, FALSE, 'OPEN')
            RETURNING id
            """,
            signal_id,
            mode,
            exchange,
            symbol,
            side,
            setup_type,
            leverage,
            margin_mode,
            amount,
            entry_price,
            margin_usd,
            notional_usd,
            risk_usd,
            atr_at_entry,
            stop_loss,
            take_profit,
        )
        return int(row["id"])

    async def get_open_positions(self) -> list[dict]:
        assert self.pool is not None
        rows = await self.pool.fetch("SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at DESC")
        return [dict(r) for r in rows]

    async def has_open_position(self, symbol: str) -> bool:
        assert self.pool is not None
        row = await self.pool.fetchrow(
            "SELECT 1 FROM positions WHERE symbol = $1 AND status = 'OPEN' LIMIT 1",
            symbol,
        )
        return row is not None

    async def count_open_positions(self) -> int:
        assert self.pool is not None
        val = await self.pool.fetchval("SELECT COUNT(*) FROM positions WHERE status = 'OPEN'")
        return int(val or 0)

    async def count_open_positions_by_side(self, side: str) -> int:
        assert self.pool is not None
        val = await self.pool.fetchval(
            "SELECT COUNT(*) FROM positions WHERE status = 'OPEN' AND side = $1",
            side,
        )
        return int(val or 0)

    async def update_position_stop(self, position_id: int, new_sl: float, trailing_active: bool) -> None:
        assert self.pool is not None
        await self.pool.execute(
            "UPDATE positions SET stop_loss = $2, trailing_active = $3 WHERE id = $1",
            position_id,
            new_sl,
            trailing_active,
        )

    async def update_position_progress(
        self,
        position_id: int,
        *,
        last_checked_ms: int,
        funding_paid_usd: float,
        last_trail_candle_ms: Optional[int],
    ) -> None:
        assert self.pool is not None
        await self.pool.execute(
            """
            UPDATE positions
            SET last_checked_ms = $2, funding_paid_usd = $3,
                last_trail_candle_ms = COALESCE($4, last_trail_candle_ms)
            WHERE id = $1
            """,
            position_id,
            last_checked_ms,
            funding_paid_usd,
            last_trail_candle_ms,
        )

    async def get_today_realized_loss_usd(self) -> float:
        """Sum of losing trades closed since 00:00 UTC (survives restarts, unlike a Redis counter)."""
        assert self.pool is not None
        val = await self.pool.fetchval(
            """
            SELECT COALESCE(-SUM(realized_pnl_usd), 0.0) FROM positions
            WHERE status != 'OPEN' AND realized_pnl_usd < 0
              AND closed_at >= date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
            """
        )
        return float(val or 0.0)

    async def close_position(
        self,
        *,
        position_id: int,
        exit_price: float,
        status: str,
        fees_usd: float,
        realized_pnl_usd: float,
        realized_pnl_pct: float,
        r_multiple: float,
    ) -> None:
        assert self.pool is not None
        await self.pool.execute(
            """
            UPDATE positions
            SET closed_at = NOW(),
                exit_price = $2,
                status = $3,
                fees_usd = $4,
                realized_pnl_usd = $5,
                realized_pnl_pct = $6,
                r_multiple = $7
            WHERE id = $1
            """,
            position_id,
            exit_price,
            status,
            fees_usd,
            realized_pnl_usd,
            realized_pnl_pct,
            r_multiple,
        )

    async def get_live_wallet_summary(self) -> dict:
        """Live compounding virtual wallet: initial equity + realized net PnL, allocated margin, free balance."""
        settings = get_settings()
        assert self.pool is not None
        realized_row = await self.pool.fetchrow(
            """
            SELECT
                COALESCE(SUM(realized_pnl_usd), 0.0) AS total_realized_pnl,
                COALESCE(SUM(fees_usd), 0.0) AS total_fees,
                COUNT(*) AS closed_trades
            FROM positions
            WHERE status != 'OPEN'
            """
        )
        open_row = await self.pool.fetchrow(
            """
            SELECT
                COUNT(*) AS open_count,
                COALESCE(SUM(margin_usd), 0.0) AS used_margin,
                COALESCE(SUM(notional_usd), 0.0) AS total_notional
            FROM positions
            WHERE status = 'OPEN'
            """
        )
        realized_pnl = float(realized_row["total_realized_pnl"] or 0.0)
        equity = max(0.0, round(settings.initial_equity_usd + realized_pnl, 2))
        used_margin = round(float(open_row["used_margin"] or 0.0), 2)
        free_balance = round(max(0.0, equity - used_margin), 2)
        roi_pct = round((realized_pnl / settings.initial_equity_usd) * 100.0, 2) if settings.initial_equity_usd > 0 else 0.0

        return {
            "mode": settings.trading_mode,
            "initial_equity_usd": settings.initial_equity_usd,
            "live_equity_usd": equity,
            "realized_pnl_usd": round(realized_pnl, 2),
            "roi_pct": roi_pct,
            "total_fees_paid_usd": round(float(realized_row["total_fees"] or 0.0), 2),
            "used_margin_usd": used_margin,
            "free_balance_usd": free_balance,
            "open_positions": int(open_row["open_count"] or 0),
            "total_notional_exposure_usd": round(float(open_row["total_notional"] or 0.0), 2),
            "closed_trades": int(realized_row["closed_trades"] or 0),
        }

    async def get_performance_analytics(self) -> dict:
        assert self.pool is not None
        rows = await self.pool.fetch(
            """
            SELECT realized_pnl_usd, r_multiple, setup_type, side, status
            FROM positions
            WHERE status != 'OPEN' AND realized_pnl_usd IS NOT NULL
            ORDER BY closed_at ASC
            """
        )
        if not rows:
            return {"closed_trades": 0, "message": "No closed trades yet."}

        pnls = [float(r["realized_pnl_usd"]) for r in rows]
        rs = [float(r["r_multiple"]) for r in rows if r["r_multiple"] is not None]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]

        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)
        win_rate = round((len(wins) / len(pnls)) * 100.0, 2)
        avg_win = round(sum(wins) / len(wins), 2) if wins else 0.0
        avg_loss = round(sum(losses) / len(losses), 2) if losses else 0.0
        expectancy_usd = round(sum(pnls) / len(pnls), 2)
        avg_r = round(sum(rs) / len(rs), 2) if rs else 0.0

        # Breakdown by setup_type
        by_setup: dict[str, dict] = {}
        for r in rows:
            st = r["setup_type"] or "unknown"
            entry = by_setup.setdefault(st, {"trades": 0, "wins": 0, "pnl_usd": 0.0})
            entry["trades"] += 1
            p = float(r["realized_pnl_usd"])
            entry["pnl_usd"] = round(entry["pnl_usd"] + p, 2)
            if p > 0:
                entry["wins"] += 1

        return {
            "closed_trades": len(pnls),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate_pct": win_rate,
            "profit_factor": profit_factor,
            "net_pnl_usd": round(sum(pnls), 2),
            "expectancy_usd_per_trade": expectancy_usd,
            "avg_win_usd": avg_win,
            "avg_loss_usd": avg_loss,
            "avg_r_multiple": avg_r,
            "by_setup": by_setup,
        }

    async def save_backtest(
        self,
        symbol: str,
        timeframe: str,
        strategy_name: str,
        params: dict[str, Any],
        metrics: dict[str, Any],
    ) -> int:
        assert self.pool is not None
        row = await self.pool.fetchrow(
            """
            INSERT INTO backtest_runs (symbol, timeframe, strategy_name, params_json, metrics_json)
            VALUES ($1, $2, $3, $4::jsonb, $5::jsonb)
            RETURNING id
            """,
            symbol,
            timeframe,
            strategy_name,
            json.dumps(params),
            json.dumps(metrics),
        )
        return int(row["id"])


db = Database()
