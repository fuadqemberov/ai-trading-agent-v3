CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE TABLE IF NOT EXISTS ohlcv (
    time        TIMESTAMPTZ NOT NULL,
    symbol      TEXT        NOT NULL,
    timeframe   TEXT        NOT NULL,
    open        DOUBLE PRECISION NOT NULL,
    high        DOUBLE PRECISION NOT NULL,
    low         DOUBLE PRECISION NOT NULL,
    close       DOUBLE PRECISION NOT NULL,
    volume      DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (time, symbol, timeframe)
);

SELECT create_hypertable('ohlcv', 'time', if_not_exists => TRUE);

CREATE TABLE IF NOT EXISTS agent_signals (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    symbol          TEXT        NOT NULL,
    timeframe       TEXT        NOT NULL,
    action          TEXT        NOT NULL, -- LONG | SHORT | HOLD
    setup_type      TEXT,                 -- trend_pullback | trend_breakout
    ai_verdict      TEXT,                 -- APPROVE | VETO
    btc_regime      TEXT,                 -- BULLISH | BEARISH | NEUTRAL
    confidence      DOUBLE PRECISION NOT NULL,
    entry_price     DOUBLE PRECISION,
    stop_loss       DOUBLE PRECISION,
    take_profit     DOUBLE PRECISION,
    leverage        INTEGER     NOT NULL DEFAULT 3,
    funding_rate    DOUBLE PRECISION,
    reasoning       TEXT        NOT NULL,
    context_json    JSONB       NOT NULL DEFAULT '{}'::jsonb,
    risk_approved   BOOLEAN     NOT NULL DEFAULT FALSE,
    risk_note       TEXT
);

CREATE TABLE IF NOT EXISTS orders (
    id                BIGSERIAL PRIMARY KEY,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    signal_id         BIGINT REFERENCES agent_signals(id),
    mode              TEXT        NOT NULL,
    market_type       TEXT        NOT NULL DEFAULT 'future',
    exchange          TEXT        NOT NULL,
    symbol            TEXT        NOT NULL,
    side              TEXT        NOT NULL,
    leverage          INTEGER     NOT NULL DEFAULT 3,
    margin_mode       TEXT        NOT NULL DEFAULT 'isolated',
    amount            DOUBLE PRECISION NOT NULL,
    price             DOUBLE PRECISION NOT NULL,
    stop_loss         DOUBLE PRECISION,
    take_profit       DOUBLE PRECISION,
    status            TEXT        NOT NULL,
    exchange_order_id TEXT,
    raw_response      JSONB       NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS positions (
    id                BIGSERIAL PRIMARY KEY,
    opened_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    closed_at         TIMESTAMPTZ,
    signal_id         BIGINT REFERENCES agent_signals(id),
    mode              TEXT        NOT NULL,
    exchange          TEXT        NOT NULL,
    symbol            TEXT        NOT NULL,
    side              TEXT        NOT NULL, -- LONG | SHORT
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
    take_profit       DOUBLE PRECISION,          -- NULL = trailing-stop-only exit
    trailing_active   BOOLEAN     NOT NULL DEFAULT FALSE,
    funding_paid_usd  DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    last_checked_ms   BIGINT,
    last_trail_candle_ms BIGINT,
    status            TEXT        NOT NULL DEFAULT 'OPEN',
    fees_usd          DOUBLE PRECISION DEFAULT 0.0,
    realized_pnl_usd  DOUBLE PRECISION,
    realized_pnl_pct  DOUBLE PRECISION,
    r_multiple        DOUBLE PRECISION
);

CREATE TABLE IF NOT EXISTS backtest_runs (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    symbol          TEXT        NOT NULL,
    timeframe       TEXT        NOT NULL,
    strategy_name   TEXT        NOT NULL,
    params_json     JSONB       NOT NULL,
    metrics_json    JSONB       NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_signals_symbol_time ON agent_signals (symbol, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_symbol_time ON orders (symbol, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_positions_status ON positions (status, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_positions_symbol_status ON positions (symbol, status);
