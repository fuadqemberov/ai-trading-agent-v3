"""
Portfolio backtester that replays the LIVE decision path bar by bar:

  1h signal (evaluate_quant_setup)  +  4h HTF trend  +  BTC regime  +  funding crowd filter
  -> fixed-fractional sizing (compute_fixed_fractional_size)
  -> shared exit engine (step_position)
  -> max positions / same-direction guard / cooldown / daily loss limit
  -> taker fees, slippage and real funding payments.

It imports the same functions the worker uses, so a strategy change is automatically
reflected in the backtest. The only live component it cannot replay is the LLM veto.
"""
from dataclasses import dataclass, field, replace
from typing import Callable, Optional
import numpy as np
import pandas as pd
from app.collectors.indicators import compute_indicators
from app.execution.exits import apply_slippage, calculate_net_futures_pnl, step_position
from app.execution.sizing import compute_fixed_fractional_size
from app.strategy.quant_engine import StrategyParams, evaluate_quant_setup, passes_funding_crowd_filter

HOUR_MS = 3_600_000


def config_from_settings(settings) -> "BacktestConfig":
    """Backtest configuration mirroring the live .env settings one-to-one."""
    return BacktestConfig(
        initial_equity=settings.initial_equity_usd, leverage=settings.effective_leverage,
        risk_per_trade_pct=settings.risk_per_trade_pct, max_margin_pct=settings.max_margin_pct,
        max_open_positions=settings.max_open_positions, max_same_direction=settings.max_same_direction_positions,
        max_daily_loss_pct=settings.max_daily_loss_pct, cooldown_hours=max(0, settings.cooldown_minutes // 60),
        taker_fee_pct=settings.taker_fee_pct, entry_slippage_pct=settings.entry_slippage_pct,
        stop_slippage_pct=settings.stop_slippage_pct, tp_slippage_pct=settings.tp_slippage_pct,
        enable_btc_filter=settings.enable_btc_regime_filter, max_funding_long=settings.max_funding_rate_long,
        min_funding_short=settings.min_funding_rate_short, enable_trailing=settings.enable_breakeven_trailing,
        breakeven_trigger_r=settings.breakeven_trigger_r, trailing_atr_mult=settings.trailing_atr_mult,
        move_to_breakeven=settings.move_to_breakeven, use_take_profit=settings.use_take_profit,
        bar_hours=settings.timeframe_hours, htf_hours=settings.htf_hours, strategy=settings.strategy_params,
    )


@dataclass
class BacktestConfig:
    initial_equity: float = 1000.0
    leverage: int = 3
    risk_per_trade_pct: float = 0.015
    max_margin_pct: float = 0.20
    max_open_positions: int = 3
    max_same_direction: int = 2
    max_daily_loss_pct: float = 0.045
    cooldown_hours: int = 2
    taker_fee_pct: float = 0.0005
    entry_slippage_pct: float = 0.0003
    stop_slippage_pct: float = 0.0005
    tp_slippage_pct: float = 0.0002
    enable_btc_filter: bool = True
    max_funding_long: float = 0.0005
    min_funding_short: float = -0.0005
    enable_trailing: bool = True
    breakeven_trigger_r: float = 1.0
    trailing_atr_mult: float = 1.2
    move_to_breakeven: bool = True
    use_take_profit: bool = True
    max_hold_hours: int = 0              # 0 = disabled
    bar_hours: int = 1                   # execution timeframe in hours (1 = 1h, 4 = 4h)
    htf_hours: int = 4                   # higher timeframe in hours (must be a multiple of bar_hours)
    strategy: StrategyParams = field(default_factory=StrategyParams)
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None


def resample_ohlcv(df: pd.DataFrame, hours: int, base_hours: int = 1) -> pd.DataFrame:
    """Aggregates complete candles only (a partial group would leak an unfinished candle)."""
    if hours == base_hours:
        return df.reset_index(drop=True)
    g = df["timestamp"] // (hours * HOUR_MS)
    out = df.groupby(g).agg(
        timestamp=("timestamp", "first"), open=("open", "first"), high=("high", "max"),
        low=("low", "min"), close=("close", "last"), volume=("volume", "sum"), n=("close", "size"),
    )
    return out[out["n"] == hours // base_hours].drop(columns="n").reset_index(drop=True)


def _attach_htf(ind: pd.DataFrame, df: pd.DataFrame, hours: int, bar_hours: int = 1) -> pd.DataFrame:
    """Adds the last CLOSED higher-timeframe candle's values to each 1h row (no look-ahead)."""
    htf = compute_indicators(resample_ohlcv(df, hours, bar_hours))
    htf_view = pd.DataFrame({
        "avail": htf["timestamp"] + hours * HOUR_MS,   # candle is known once it has closed
        "htf_close": htf["close"], "htf_ema20": htf["ema_20"], "htf_ema50": htf["ema_50"],
        "htf_ema200": htf["ema_200"], "htf_adx": htf["adx_14"], "htf_n": np.arange(len(htf)),
    })
    left = ind.assign(bar_close_time=ind["timestamp"] + bar_hours * HOUR_MS)
    return pd.merge_asof(left, htf_view, left_on="bar_close_time", right_on="avail", direction="backward")


def _htf_trend(close: float, e20: float, e50: float, e200: float) -> str:
    if close > e50 and e20 > e50 and close > e200:
        return "BULLISH"
    if close < e50 and e20 < e50 and close < e200:
        return "BEARISH"
    return "NEUTRAL"


def build_btc_regime(btc: pd.DataFrame, hours: int = 4, bar_hours: int = 1) -> dict[int, tuple[str, bool, bool]]:
    """Vector replica of MarketCollector.detect_btc_regime keyed by 1h bar open time."""
    ind = _attach_htf(btc[["timestamp", "open", "high", "low", "close", "volume"]].copy(), btc, hours, bar_hours)
    chg = (ind["close"] / ind["close"].shift(max(1, 4 // bar_hours)) - 1.0) * 100.0
    out: dict[int, tuple[str, bool, bool]] = {}
    for ts, px, c4, e20, e50 in zip(ind["timestamp"], ind["close"], chg, ind["htf_ema20"], ind["htf_ema50"]):
        if c4 <= -2.5:
            out[int(ts)] = ("BEARISH", False, True)
        elif c4 >= 2.5:
            out[int(ts)] = ("BULLISH", True, False)
        elif px > e50 and e20 > e50:
            out[int(ts)] = ("BULLISH", True, False)
        elif px < e50 and e20 < e50:
            out[int(ts)] = ("BEARISH", False, True)
        else:
            out[int(ts)] = ("NEUTRAL", True, True)
    return out


SNAP_COLS = ["open", "high", "low", "close", "ema_20", "ema_50", "ema_200", "rsi_14", "macd_hist", "atr_14",
             "atr_pct", "adx_14", "plus_di", "minus_di", "donchian_high_20", "donchian_low_20", "donchian_high_55", "donchian_low_55", "vol_ratio"]


def generate_signals(symbol: str, df: pd.DataFrame, regime: dict, cfg: BacktestConfig,
                     extra_filter: Optional[Callable[[dict], bool]] = None) -> dict[int, object]:
    """Returns {entry_bar_open_time_ms: QuantSetup}. Signal on closed bar i, entry at open of bar i+1."""
    ind = compute_indicators(df[["timestamp", "open", "high", "low", "close", "volume"]])
    ind = _attach_htf(ind, df, cfg.htf_hours, cfg.bar_hours)
    ind["macd_hist_prev"] = ind["macd_hist"].shift(1)
    cols = SNAP_COLS + ["macd_hist_prev"]
    arr = ind[cols].to_numpy()
    ts = ind["timestamp"].to_numpy()
    htf = ind[["htf_close", "htf_ema20", "htf_ema50", "htf_ema200", "htf_n"]].to_numpy()
    opens = ind["open"].to_numpy()
    adx_i = cols.index("adx_14")
    signals: dict[int, object] = {}
    bar_ms = cfg.bar_hours * HOUR_MS
    for i in range(210, len(ind) - 1):
        if ts[i + 1] - ts[i] != bar_ms:
            continue
        row = arr[i]
        if not (row[adx_i] >= cfg.strategy.min_adx) or np.isnan(htf[i][3]) or htf[i][4] < 200:
            continue
        trend = _htf_trend(htf[i][0], htf[i][1], htf[i][2], htf[i][3])
        if trend == "NEUTRAL":
            continue
        snap = dict(zip(cols, (None if np.isnan(v) else float(v) for v in row)))
        snap["live_price"] = float(opens[i + 1])
        reg = regime.get(int(ts[i]), ("NEUTRAL", True, True))
        setup = evaluate_quant_setup(
            symbol=symbol, snapshot=snap, htf_trend=trend,
            btc_regime={"regime": reg[0], "allow_long": reg[1], "allow_short": reg[2]},
            enable_btc_filter=cfg.enable_btc_filter, params=cfg.strategy,
        )
        if setup and (extra_filter is None or extra_filter({**snap, "side": setup.side, "ts": int(ts[i])})):
            signals[int(ts[i + 1])] = setup
    return signals


def run_portfolio_backtest(
    data: dict[str, pd.DataFrame],
    funding: Optional[dict[str, pd.DataFrame]] = None,
    cfg: Optional[BacktestConfig] = None,
    signals: Optional[dict[str, dict[int, object]]] = None,
) -> dict:
    cfg = cfg or BacktestConfig()
    funding = funding or {}
    btc_key = next((s for s in data if s.startswith("BTC/")), None)
    regime = build_btc_regime(data[btc_key], cfg.htf_hours, cfg.bar_hours) if btc_key else {}
    if signals is None:
        signals = {s: generate_signals(s, df, regime, cfg) for s, df in data.items()}

    bars = {s: {int(t): (o, h, l, c) for t, o, h, l, c in
                zip(df["timestamp"], df["open"], df["high"], df["low"], df["close"])} for s, df in data.items()}
    bar_ms = cfg.bar_hours * HOUR_MS
    fund = {}
    for s, f in funding.items():
        if len(f):  # sum every funding settlement that falls inside one execution bar
            key = ((f["timestamp"].astype("int64") // bar_ms) * bar_ms)
            fund[s] = f["rate"].astype(float).groupby(key.values).sum().to_dict()
    fund_ts = {s: np.array(sorted(m)) for s, m in fund.items()}

    def last_funding(sym: str, t: int) -> Optional[float]:
        a = fund_ts.get(sym)
        if a is None:
            return None
        k = np.searchsorted(a, t, side="right") - 1
        return fund[sym][int(a[k])] if k >= 0 else None

    timeline = sorted({t for s in bars for t in bars[s]})
    if cfg.start_ms:
        timeline = [t for t in timeline if t >= cfg.start_ms]
    if cfg.end_ms:
        timeline = [t for t in timeline if t < cfg.end_ms]

    equity = cfg.initial_equity
    open_pos: dict[str, dict] = {}
    cooldown: dict[str, int] = {}
    trades: list[dict] = []
    curve_t, curve_v = [], []
    day_key, day_loss = None, 0.0
    skipped = {"max_positions": 0, "same_direction": 0, "daily_loss": 0, "funding": 0, "cooldown": 0, "too_small": 0}

    for t in timeline:
        d = t // (24 * HOUR_MS)
        if d != day_key:
            day_key, day_loss = d, 0.0

        # 1) New entries at this bar's open (signals came from the bar that just closed)
        cands = [(s, signals[s][t]) for s in signals if t in signals[s] and s not in open_pos and t in bars[s]]
        cands.sort(key=lambda x: x[1].strength, reverse=True)
        for sym, setup in cands:
            if cooldown.get(sym, 0) > t:
                skipped["cooldown"] += 1; continue
            ok, _ = passes_funding_crowd_filter(setup.side, last_funding(sym, t), cfg.max_funding_long, cfg.min_funding_short)
            if not ok:
                skipped["funding"] += 1; continue
            if day_loss >= equity * cfg.max_daily_loss_pct:
                skipped["daily_loss"] += 1; continue
            if len(open_pos) >= cfg.max_open_positions:
                skipped["max_positions"] += 1; continue
            if sum(1 for p in open_pos.values() if p["side"] == setup.side) >= cfg.max_same_direction:
                skipped["same_direction"] += 1; continue
            fill = apply_slippage(setup.entry_price, "buy" if setup.side == "LONG" else "sell", cfg.entry_slippage_pct)
            used = sum(p["margin"] for p in open_pos.values())
            sl, risk_usd, margin, notional, amount = compute_fixed_fractional_size(
                live_equity_usd=equity, free_balance_usd=max(0.0, equity - used), entry_price=fill,
                stop_loss=setup.stop_loss, side=setup.side, leverage=cfg.leverage,
                risk_per_trade_pct=cfg.risk_per_trade_pct, max_margin_pct=cfg.max_margin_pct,
            )
            if amount <= 0 or margin < 5.0:
                skipped["too_small"] += 1; continue
            open_pos[sym] = dict(side=setup.side, entry=fill, sl=sl, initial_sl=sl,
                                 tp=setup.take_profit if cfg.use_take_profit else None, atr=setup.atr,
                                 amount=amount, margin=margin, risk=risk_usd, notional=notional, opened=t,
                                 trailing=False, funding=0.0, setup=setup.setup_type)
            cooldown[sym] = t + cfg.cooldown_hours * HOUR_MS

        # 2) Advance every open position through this bar
        unreal = 0.0
        for sym in list(open_pos):
            p = open_pos[sym]
            bar = bars[sym].get(t)
            if bar is None:
                continue
            o, h, l, c = bar
            rate = fund.get(sym, {}).get(t)
            if rate is not None and t > p["opened"]:
                p["funding"] += p["amount"] * o * rate * (1.0 if p["side"] == "LONG" else -1.0)
            dec = step_position(
                side=p["side"], entry_price=p["entry"], initial_sl=p["initial_sl"], current_sl=p["sl"],
                take_profit=p["tp"], atr=p["atr"], trailing_active=p["trailing"],
                bar_open=o, bar_high=h, bar_low=l, bar_close=c, enable_trailing=cfg.enable_trailing,
                breakeven_trigger_r=cfg.breakeven_trigger_r, trailing_atr_mult=cfg.trailing_atr_mult,
                move_to_breakeven=cfg.move_to_breakeven,
            )
            status, raw_exit = dec.status, dec.exit_price
            if not dec.closed and cfg.max_hold_hours and (t - p["opened"]) >= cfg.max_hold_hours * HOUR_MS:
                status, raw_exit = "CLOSED_TIME", c
            if status:
                slip = cfg.tp_slippage_pct if status == "CLOSED_TP" else cfg.stop_slippage_pct
                exit_px = apply_slippage(raw_exit, "sell" if p["side"] == "LONG" else "buy", slip)
                fees, pnl, _, r = calculate_net_futures_pnl(
                    side=p["side"], entry_price=p["entry"], exit_price=exit_px, amount=p["amount"],
                    margin_usd=p["margin"], risk_usd=p["risk"], taker_fee_pct=cfg.taker_fee_pct,
                    funding_paid_usd=p["funding"],
                )
                equity += pnl
                if pnl < 0:
                    day_loss += -pnl
                trades.append(dict(symbol=sym, side=p["side"], setup=p["setup"], opened=p["opened"], closed=t,
                                   status=status, pnl=pnl, r=r, fees=fees, funding=p["funding"],
                                   hours=(t - p["opened"]) / HOUR_MS))
                del open_pos[sym]
            else:
                p["sl"], p["trailing"] = dec.new_sl, dec.trailing_active
                unreal += (c - p["entry"]) * p["amount"] * (1.0 if p["side"] == "LONG" else -1.0)
        curve_t.append(t); curve_v.append(equity + unreal)

    return summarize(trades, curve_t, curve_v, cfg.initial_equity, skipped)


def summarize(trades: list[dict], curve_t: list[int], curve_v: list[float], initial: float, skipped: dict) -> dict:
    tr = pd.DataFrame(trades)
    curve = pd.Series(curve_v, index=pd.to_datetime(curve_t, unit="ms"))
    final = float(curve.iloc[-1]) if len(curve) else initial
    dd = float((curve / curve.cummax() - 1.0).min() * 100.0) if len(curve) else 0.0
    daily = curve.resample("1D").last().pct_change().dropna()
    sharpe = float(daily.mean() / daily.std() * np.sqrt(365)) if len(daily) > 2 and daily.std() > 0 else 0.0
    years = max((curve_t[-1] - curve_t[0]) / (365.25 * 24 * HOUR_MS), 1e-9) if curve_t else 1.0
    out = {
        "initial_equity": initial, "final_equity": round(final, 2),
        "total_return_pct": round((final / initial - 1) * 100, 2),
        "cagr_pct": round(((final / initial) ** (1 / years) - 1) * 100, 2) if final > 0 else -100.0,
        "max_drawdown_pct": round(dd, 2), "sharpe": round(sharpe, 2), "trades": int(len(tr)), "skipped": skipped,
    }
    if len(tr):
        wins, losses = tr[tr.pnl > 0], tr[tr.pnl <= 0]
        gl = -losses.pnl.sum()
        out.update({
            "win_rate_pct": round(len(wins) / len(tr) * 100, 2),
            "profit_factor": round(wins.pnl.sum() / gl, 2) if gl > 0 else 99.0,
            "avg_r": round(tr.r.mean(), 3), "avg_hold_hours": round(tr.hours.mean(), 1),
            "fees_usd": round(tr.fees.sum(), 2), "funding_usd": round(tr.funding.sum(), 2),
            "by_setup": {"/".join(k): {"n": int(len(g)), "win_pct": round((g.pnl > 0).mean() * 100, 1),
                                       "avg_r": round(g.r.mean(), 3), "pnl": round(g.pnl.sum(), 2)}
                         for k, g in tr.groupby(["setup", "side"])},
            "by_status": {k: {"n": int(len(g)), "pnl": round(g.pnl.sum(), 2)} for k, g in tr.groupby("status")},
            "by_year": {int(k): round(g.pnl.sum(), 2) for k, g in tr.groupby(pd.to_datetime(tr.closed, unit="ms").dt.year)},
        })
    out["_trades"] = tr
    out["_curve"] = curve
    return out
