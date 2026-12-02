import numpy as np
import pandas as pd


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """
    Pure Pandas/NumPy quantitative indicators (ARM64-safe, fast):
    EMA(20/50/200), RSI(14), MACD, ATR(14), ADX(14), Donchian(20), Bollinger Bands, Volume Ratio.
    """
    out = df.copy()
    close = out["close"]
    high = out["high"]
    low = out["low"]

    # EMAs
    out["ema_20"] = close.ewm(span=20, adjust=False).mean()
    out["ema_50"] = close.ewm(span=50, adjust=False).mean()
    out["ema_200"] = close.ewm(span=200, adjust=False).mean()

    # RSI (14)
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    out["rsi_14"] = 100 - (100 / (1 + rs))

    # MACD (12, 26, 9)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    out["macd"] = ema12 - ema26
    out["macd_signal"] = out["macd"].ewm(span=9, adjust=False).mean()
    out["macd_hist"] = out["macd"] - out["macd_signal"]

    # True Range & ATR (14)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["atr_14"] = tr.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    out["atr_pct"] = (out["atr_14"] / close.replace(0, np.nan)) * 100.0

    # ADX (14) — Trend Strength Filter (filters out choppy range markets)
    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    atr_safe = out["atr_14"].replace(0, np.nan)
    plus_di = 100 * pd.Series(plus_dm, index=out.index).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / atr_safe
    minus_di = 100 * pd.Series(minus_dm, index=out.index).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / atr_safe
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)).fillna(0)
    out["plus_di"] = plus_di
    out["minus_di"] = minus_di
    out["adx_14"] = dx.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()

    # Donchian Channels (20) shifted by 1 candle to avoid self-inclusion on breakout
    out["donchian_high_20"] = high.rolling(20).max().shift(1)
    out["donchian_low_20"] = low.rolling(20).min().shift(1)
    # Slower channel (55) for the long-horizon trend-following profile
    out["donchian_high_55"] = high.rolling(55).max().shift(1)
    out["donchian_low_55"] = low.rolling(55).min().shift(1)

    # Bollinger Bands (20, 2)
    bb_mid = close.rolling(20).mean()
    bb_std = close.rolling(20).std()
    out["bb_upper"] = bb_mid + 2 * bb_std
    out["bb_lower"] = bb_mid - 2 * bb_std

    # Volume Spike Ratio
    out["vol_ratio"] = out["volume"] / out["volume"].rolling(20).mean().replace(0, np.nan)

    return out


def extract_latest_snapshot(df: pd.DataFrame) -> dict:
    # Use the latest CLOSED candle (-2) for stable signals + latest price (-1) for live reference
    closed = df.iloc[-2]
    prev = df.iloc[-3]
    live = df.iloc[-1]
    return {
        "live_price": round(float(live["close"]), 10),
        "close": round(float(closed["close"]), 10),
        "open": round(float(closed["open"]), 10),
        "high": round(float(closed["high"]), 10),
        "low": round(float(closed["low"]), 10),
        "ema_20": round(float(closed["ema_20"]), 10),
        "ema_50": round(float(closed["ema_50"]), 10),
        "ema_200": round(float(closed["ema_200"]), 10),
        "rsi_14": round(float(closed["rsi_14"]), 2) if pd.notna(closed["rsi_14"]) else None,
        "macd_hist": round(float(closed["macd_hist"]), 10),
        "macd_hist_prev": round(float(prev["macd_hist"]), 10),
        "atr_14": round(float(closed["atr_14"]), 10) if pd.notna(closed["atr_14"]) else None,
        "atr_pct": round(float(closed["atr_pct"]), 3) if pd.notna(closed["atr_pct"]) else None,
        "adx_14": round(float(closed["adx_14"]), 2) if pd.notna(closed["adx_14"]) else None,
        "plus_di": round(float(closed["plus_di"]), 2) if pd.notna(closed["plus_di"]) else None,
        "minus_di": round(float(closed["minus_di"]), 2) if pd.notna(closed["minus_di"]) else None,
        "donchian_high_20": round(float(closed["donchian_high_20"]), 10) if pd.notna(closed["donchian_high_20"]) else None,
        "donchian_low_20": round(float(closed["donchian_low_20"]), 10) if pd.notna(closed["donchian_low_20"]) else None,
        "donchian_high_55": round(float(closed["donchian_high_55"]), 10) if pd.notna(closed["donchian_high_55"]) else None,
        "donchian_low_55": round(float(closed["donchian_low_55"]), 10) if pd.notna(closed["donchian_low_55"]) else None,
        "vol_ratio": round(float(closed["vol_ratio"]), 2) if pd.notna(closed["vol_ratio"]) else None,
        "signal_time": closed["time"].isoformat() if "time" in closed.index else None,
    }
