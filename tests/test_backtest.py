import numpy as np
import pandas as pd
from app.backtest.portfolio import BacktestConfig, build_btc_regime, generate_signals, run_portfolio_backtest
from app.strategy.quant_engine import StrategyParams, evaluate_quant_setup

H = 3_600_000


def synth(n=3000, seed=1, drift=0.0004):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(drift, 0.01, n)))
    open_ = np.concatenate([[100.0], close[:-1]])
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.004, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.004, n))
    return pd.DataFrame({"timestamp": np.arange(n) * H, "open": open_, "high": high, "low": low,
                         "close": close, "volume": rng.uniform(50, 400, n)})


CFG = BacktestConfig(bar_hours=1, htf_hours=4, enable_btc_filter=False,
                     strategy=StrategyParams(atr_sl_mult=3, enable_pullback=True))


def test_no_lookahead_future_candles_do_not_change_past_signals():
    df = synth()
    full = generate_signals("X/USDT:USDT", df, {}, CFG)
    cut = 2200
    part = generate_signals("X/USDT:USDT", df.iloc[:cut].copy(), {}, CFG)
    assert len(part) > 5
    last_ts = int(df["timestamp"].iloc[cut - 1])
    assert {t: (s.side, s.setup_type, round(s.stop_loss, 6)) for t, s in part.items()} == \
           {t: (s.side, s.setup_type, round(s.stop_loss, 6)) for t, s in full.items() if t <= last_ts}


def test_entry_uses_next_bar_open_and_costs_reduce_equity():
    data = {"BTC/USDT:USDT": synth(seed=2), "ETH/USDT:USDT": synth(seed=3)}
    free = run_portfolio_backtest(data, None, BacktestConfig(**{**CFG.__dict__, "taker_fee_pct": 0.0, "entry_slippage_pct": 0.0,
                                                             "stop_slippage_pct": 0.0, "tp_slippage_pct": 0.0}))
    paid = run_portfolio_backtest(data, None, CFG)
    assert free["trades"] > 0 and paid["final_equity"] < free["final_equity"]
    sig = generate_signals("ETH/USDT:USDT", data["ETH/USDT:USDT"], {}, CFG)
    opens = dict(zip(data["ETH/USDT:USDT"]["timestamp"], data["ETH/USDT:USDT"]["open"]))
    assert all(abs(s.entry_price - opens[t]) < 1e-9 for t, s in sig.items())


def test_btc_regime_covers_every_bar():
    btc = synth(seed=4)
    regime = build_btc_regime(btc, 4, 1)
    assert len(regime) == len(btc) and set(v[0] for v in regime.values()) <= {"BULLISH", "BEARISH", "NEUTRAL"}


def _snapshot(**kw):
    base = dict(adx_14=30, atr_14=1.0, rsi_14=60, vol_ratio=2.0, plus_di=30, minus_di=10, donchian_high_20=101,
                donchian_low_20=90, close=102, open=100, low=99.5, high=102.5, live_price=102.1, ema_20=100,
                ema_50=98, ema_200=95, macd_hist=0.2, macd_hist_prev=0.1)
    return {**base, **kw}


def test_breakout_fires_and_chase_guard_blocks_late_entries():
    regime = {"allow_long": True, "allow_short": True}
    p = StrategyParams(max_chase_atr=0.5)
    ok = evaluate_quant_setup(symbol="ETH/USDT:USDT", snapshot=_snapshot(), htf_trend="BULLISH", btc_regime=regime, params=p)
    assert ok and ok.side == "LONG" and ok.setup_type == "trend_breakout" and ok.stop_loss < ok.entry_price
    late = evaluate_quant_setup(symbol="ETH/USDT:USDT", snapshot=_snapshot(live_price=103.0), htf_trend="BULLISH",
                                btc_regime=regime, params=p)
    assert late is None
    assert evaluate_quant_setup(symbol="ETH/USDT:USDT", snapshot=_snapshot(), htf_trend="BULLISH",
                                btc_regime={"allow_long": False, "allow_short": True}, params=p) is None
