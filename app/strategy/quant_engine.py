from dataclasses import dataclass
from typing import Optional
import pandas as pd


@dataclass(frozen=True)
class StrategyParams:
    """Every tunable of the entry engine in one place (shared by the worker and the backtester)."""
    min_adx: float = 20.0
    atr_sl_mult: float = 1.5
    atr_tp_mult: float = 3.0
    breakout_vol_ratio: float = 1.4
    enable_breakout: bool = True
    enable_pullback: bool = True
    enable_long: bool = True
    enable_short: bool = True
    # Skip the entry when price has already run more than N x ATR past the signal candle close
    # (0 = disabled). Protects against chasing a breakout that was detected late.
    max_chase_atr: float = 0.0
    donchian_period: int = 20            # 20 or 55 (columns produced by compute_indicators)


@dataclass
class QuantSetup:
    symbol: str
    side: str                  # LONG | SHORT
    setup_type: str            # trend_breakout | trend_pullback
    strength: int
    entry_price: float
    stop_loss: float
    take_profit: float
    atr: float
    reason: str
    htf_trend: str             # BULLISH | BEARISH


def detect_htf_trend(htf_df: pd.DataFrame) -> str:
    """Determines higher-timeframe (e.g. 4h) directional bias using closed candle EMA alignment."""
    closed = htf_df.iloc[-2]
    close = float(closed["close"])
    ema20 = float(closed["ema_20"])
    ema50 = float(closed["ema_50"])
    ema200 = float(closed["ema_200"])

    if close > ema50 and ema20 > ema50 and close > ema200:
        return "BULLISH"
    if close < ema50 and ema20 < ema50 and close < ema200:
        return "BEARISH"
    return "NEUTRAL"


def evaluate_quant_setup(
    *,
    symbol: str,
    snapshot: dict,
    htf_trend: str,
    btc_regime: dict,
    enable_btc_filter: bool = True,
    min_adx: float = 20.0,
    atr_sl_mult: float = 1.5,
    atr_tp_mult: float = 3.0,
    params: Optional[StrategyParams] = None,
) -> Optional[QuantSetup]:
    """
    Deterministic Quantitative Entry Engine (replaces weak RSI knife-catching).
    Only fires when ALL of the following align:
      1. Clear Higher-Timeframe (4h) trend alignment (no counter-trend gambling).
      2. Real trend strength on primary timeframe (ADX >= min_adx).
      3. BTC Market Regime alignment (for altcoins).
      4. One of two high-expectancy setups:
         A) trend_breakout: Donchian(20) breakout with volume >= 1.4x and DI confirmation.
         B) trend_pullback: Healthy pullback near EMA20 in established EMA20/50/200 trend,
            with RSI in healthy continuation zone (40-58 for LONG, 42-60 for SHORT) + MACD turning.
      5. Dynamic ATR-based Stop-Loss & Take-Profit (minimum 1:2 R:R).
    """
    if params is None:
        params = StrategyParams(min_adx=min_adx, atr_sl_mult=atr_sl_mult, atr_tp_mult=atr_tp_mult)
    min_adx, atr_sl_mult, atr_tp_mult = params.min_adx, params.atr_sl_mult, params.atr_tp_mult

    adx = snapshot.get("adx_14")
    atr = snapshot.get("atr_14")
    rsi = snapshot.get("rsi_14")
    vol_ratio = snapshot.get("vol_ratio") or 1.0
    plus_di = snapshot.get("plus_di") or 0.0
    minus_di = snapshot.get("minus_di") or 0.0
    don_high = snapshot.get(f"donchian_high_{params.donchian_period}")
    don_low = snapshot.get(f"donchian_low_{params.donchian_period}")

    if not atr or atr <= 0 or adx is None or rsi is None:
        return None

    # Skip choppy, trendless markets
    if adx < min_adx:
        return None

    close = snapshot["close"]
    open_px = snapshot["open"]
    low = snapshot["low"]
    high = snapshot["high"]
    live_px = snapshot["live_price"]
    ema20 = snapshot["ema_20"]
    ema50 = snapshot["ema_50"]
    ema200 = snapshot["ema_200"]
    macd_hist = snapshot["macd_hist"]
    macd_prev = snapshot["macd_hist_prev"]

    is_btc = symbol.startswith("BTC/")
    allow_long = True if (not enable_btc_filter or is_btc) else bool(btc_regime.get("allow_long", True))
    allow_short = True if (not enable_btc_filter or is_btc) else bool(btc_regime.get("allow_short", True))
    allow_long = allow_long and params.enable_long
    allow_short = allow_short and params.enable_short

    if params.max_chase_atr > 0 and abs(live_px - close) > params.max_chase_atr * atr:
        return None

    # --- LONG SETUPS (Only when HTF is BULLISH & BTC allows LONG) ---
    if htf_trend == "BULLISH" and allow_long and close > ema50 and ema20 > ema50:
        # Setup A: Momentum Breakout above 20-candle Donchian High with volume
        if (
            params.enable_breakout
            and don_high
            and close > don_high
            and close > open_px
            and vol_ratio >= params.breakout_vol_ratio
            and plus_di > minus_di
            and rsi < 74  # Avoid extreme exhausted blow-offs
        ):
            sl = round(live_px - atr * atr_sl_mult, 10)
            tp = round(live_px + atr * atr_tp_mult, 10)
            strength = int(5 + min(3, vol_ratio) + (1 if adx >= 28 else 0))
            return QuantSetup(
                symbol=symbol,
                side="LONG",
                setup_type="trend_breakout",
                strength=strength,
                entry_price=live_px,
                stop_loss=sl,
                take_profit=tp,
                atr=atr,
                reason=f"HTF Bullish + Donchian20 breakout (vol {vol_ratio}x, ADX {adx}, RSI {rsi})",
                htf_trend=htf_trend,
            )

        # Setup B: Trend Pullback to EMA20 with bullish candle rejection & momentum resumption
        touched_ema20 = low <= ema20 * 1.003 and close > ema20 and close > open_px
        if (
            params.enable_pullback
            and touched_ema20
            and close > ema200
            and 40 <= rsi <= 60
            and macd_hist > macd_prev
            and plus_di > minus_di
        ):
            sl = round(min(low - atr * 0.4, live_px - atr * atr_sl_mult), 10)
            risk_dist = max(live_px - sl, atr * 0.8)
            tp = round(live_px + risk_dist * (atr_tp_mult / atr_sl_mult), 10)
            strength = int(4 + (1 if vol_ratio >= 1.2 else 0) + (1 if adx >= 25 else 0))
            return QuantSetup(
                symbol=symbol,
                side="LONG",
                setup_type="trend_pullback",
                strength=strength,
                entry_price=live_px,
                stop_loss=sl,
                take_profit=tp,
                atr=atr,
                reason=f"HTF Bullish + EMA20 pullback bounce (ADX {adx}, RSI {rsi}, MACD turning up)",
                htf_trend=htf_trend,
            )

    # --- SHORT SETUPS (Only when HTF is BEARISH & BTC allows SHORT) ---
    if htf_trend == "BEARISH" and allow_short and close < ema50 and ema20 < ema50:
        # Setup A: Momentum Breakdown below 20-candle Donchian Low with volume
        if (
            params.enable_breakout
            and don_low
            and close < don_low
            and close < open_px
            and vol_ratio >= params.breakout_vol_ratio
            and minus_di > plus_di
            and rsi > 26  # Avoid shorting right into exhausted panic bottom
        ):
            sl = round(live_px + atr * atr_sl_mult, 10)
            tp = round(live_px - atr * atr_tp_mult, 10)
            strength = int(5 + min(3, vol_ratio) + (1 if adx >= 28 else 0))
            return QuantSetup(
                symbol=symbol,
                side="SHORT",
                setup_type="trend_breakout",
                strength=strength,
                entry_price=live_px,
                stop_loss=sl,
                take_profit=tp,
                atr=atr,
                reason=f"HTF Bearish + Donchian20 breakdown (vol {vol_ratio}x, ADX {adx}, RSI {rsi})",
                htf_trend=htf_trend,
            )

        # Setup B: Trend Pullback rejection at EMA20
        touched_ema20 = high >= ema20 * 0.997 and close < ema20 and close < open_px
        if (
            params.enable_pullback
            and touched_ema20
            and close < ema200
            and 40 <= rsi <= 60
            and macd_hist < macd_prev
            and minus_di > plus_di
        ):
            sl = round(max(high + atr * 0.4, live_px + atr * atr_sl_mult), 10)
            risk_dist = max(sl - live_px, atr * 0.8)
            tp = round(live_px - risk_dist * (atr_tp_mult / atr_sl_mult), 10)
            strength = int(4 + (1 if vol_ratio >= 1.2 else 0) + (1 if adx >= 25 else 0))
            return QuantSetup(
                symbol=symbol,
                side="SHORT",
                setup_type="trend_pullback",
                strength=strength,
                entry_price=live_px,
                stop_loss=sl,
                take_profit=tp,
                atr=atr,
                reason=f"HTF Bearish + EMA20 rejection (ADX {adx}, RSI {rsi}, MACD turning down)",
                htf_trend=htf_trend,
            )

    return None


def passes_funding_crowd_filter(
    side: str,
    funding_rate: Optional[float],
    max_funding_long: float,
    min_funding_short: float,
) -> tuple[bool, str]:
    """Avoids entering crowded perpetual futures trades right before a squeeze."""
    if funding_rate is None:
        return True, "Funding unavailable"
    if side == "LONG" and funding_rate > max_funding_long:
        return False, f"Crowded LONGs (funding {funding_rate:.5f} > {max_funding_long:.5f})"
    if side == "SHORT" and funding_rate < min_funding_short:
        return False, f"Crowded SHORTs (funding {funding_rate:.5f} < {min_funding_short:.5f})"
    return True, f"Funding healthy ({funding_rate:.5f})"
