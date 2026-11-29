from functools import lru_cache
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    trading_mode: str = "paper"              # paper | testnet | live
    market_type: str = "future"              # future (USDT-M Perpetual)
    exchange_id: str = "binanceusdm"         # binanceusdm | bybit | okx
    timeframe: str = "1h"
    htf_timeframe: str = "4h"
    poll_interval_seconds: int = 120

    # All-coins scanner settings
    scan_all_coins: bool = True
    pinned_symbols: str = "BTC/USDT:USDT,ETH/USDT:USDT,SOL/USDT:USDT"
    min_24h_quote_volume_usd: float = 30_000_000.0
    max_coins_per_cycle: int = 35
    scan_concurrency: int = 5
    max_ai_calls_per_cycle: int = 5

    # BTC Regime Filter
    enable_btc_regime_filter: bool = True

    # Quant Strategy & Dynamic ATR
    min_adx: float = 20.0
    atr_sl_mult: float = 1.5
    atr_tp_mult: float = 3.0
    max_funding_rate_long: float = 0.0005
    min_funding_rate_short: float = -0.0005

    # Breakeven & Trailing Stop
    enable_breakeven_trailing: bool = True
    breakeven_trigger_r: float = 1.0
    trailing_atr_mult: float = 1.2

    # Leverage & Fixed-Fractional Risk
    initial_equity_usd: float = 1000.0
    risk_per_trade_pct: float = 0.015        # 1.5% equity risk per trade
    max_margin_pct: float = 0.20             # Max 20% equity as margin per trade
    leverage: int = 3
    max_leverage: int = 10
    margin_mode: str = "isolated"
    max_open_positions: int = 3
    max_same_direction_positions: int = 2
    max_daily_loss_pct: float = 0.045
    min_ai_conviction: float = 0.68
    cooldown_minutes: int = 120
    taker_fee_pct: float = 0.0005

    database_url: str = "postgresql://trader:change_me_strong_password@postgres:5432/trading_agent"
    redis_url: str = "redis://redis:6379/0"

    llm_provider: str = "gemini"
    llm_model: str = "gemini-2.5-flash"
    gemini_api_key: str = ""
    openai_api_key: str = ""
    anthropic_api_key: str = ""

    exchange_api_key: str = ""
    exchange_api_secret: str = ""

    fred_api_key: str = ""
    tavily_api_key: str = ""

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    @property
    def pinned_symbol_list(self) -> List[str]:
        return [s.strip() for s in self.pinned_symbols.split(",") if s.strip()]

    @property
    def effective_leverage(self) -> int:
        return max(1, min(self.leverage, self.max_leverage))


@lru_cache
def get_settings() -> Settings:
    return Settings()
