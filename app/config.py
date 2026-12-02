from functools import lru_cache
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict
from app.strategy.quant_engine import StrategyParams


def timeframe_to_hours(tf: str) -> int:
    unit, n = tf[-1], int(tf[:-1])
    hours = {"h": n, "d": n * 24, "w": n * 168}.get(unit)
    if not hours:
        raise ValueError(f"Unsupported timeframe '{tf}' (use 1h, 2h, 4h, 1d ...)")
    return hours


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    trading_mode: str = "paper"              # paper | testnet | live
    market_type: str = "future"              # future (USDT-M Perpetual)
    exchange_id: str = "binanceusdm"         # binanceusdm | bybit | okx
    timeframe: str = "4h"
    htf_timeframe: str = "1d"
    poll_interval_seconds: int = 120
    ohlcv_limit: int = 1000                  # candles fetched per scan (EMA200 needs >= ~600 to converge)
    signal_max_age_seconds: int = 1800       # never act on a signal candle that closed longer ago than this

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
    atr_sl_mult: float = 4.0
    atr_tp_mult: float = 8.0
    use_take_profit: bool = False            # False = exit only by the trailing stop (lets winners run)
    enable_breakout: bool = True
    enable_pullback: bool = False            # EMA20 pullback setup lost money in every backtest window
    donchian_period: int = 20
    breakout_vol_ratio: float = 1.4
    max_chase_atr: float = 0.5               # skip entries that drifted > 0.5 ATR from the signal close
    max_funding_rate_long: float = 0.0005
    min_funding_rate_short: float = -0.0005

    # Breakeven & Trailing Stop
    enable_breakeven_trailing: bool = True
    breakeven_trigger_r: float = 0.0         # 0 = chandelier trail from entry
    trailing_atr_mult: float = 4.0
    move_to_breakeven: bool = False          # jumping to breakeven stopped trends out early in tests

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
    cooldown_minutes: int = 480
    taker_fee_pct: float = 0.0005
    entry_slippage_pct: float = 0.0003       # simulated market-order slippage (paper + backtest)
    stop_slippage_pct: float = 0.0005
    tp_slippage_pct: float = 0.0002
    # auto     = no LLM key -> quant-only; key present -> LLM veto required (errors fail safe to VETO)
    # required = always need an LLM APPROVE; off = never call the LLM
    ai_veto_mode: str = "auto"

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
    def timeframe_hours(self) -> int:
        return timeframe_to_hours(self.timeframe)

    @property
    def htf_hours(self) -> int:
        return timeframe_to_hours(self.htf_timeframe)

    @property
    def strategy_params(self) -> StrategyParams:
        return StrategyParams(
            min_adx=self.min_adx,
            atr_sl_mult=self.atr_sl_mult,
            atr_tp_mult=self.atr_tp_mult,
            breakout_vol_ratio=self.breakout_vol_ratio,
            enable_breakout=self.enable_breakout,
            enable_pullback=self.enable_pullback,
            max_chase_atr=self.max_chase_atr,
            donchian_period=self.donchian_period,
        )

    @property
    def llm_api_key(self) -> str:
        return {"gemini": self.gemini_api_key, "openai": self.openai_api_key, "anthropic": self.anthropic_api_key}.get(
            self.llm_provider, ""
        )

    @property
    def ai_enabled(self) -> bool:
        if self.ai_veto_mode == "off":
            return False
        if self.ai_veto_mode == "auto":
            return bool(self.llm_api_key) and not self.llm_api_key.startswith("your_")
        return True

    @property
    def effective_leverage(self) -> int:
        return max(1, min(self.leverage, self.max_leverage))


@lru_cache
def get_settings() -> Settings:
    return Settings()
