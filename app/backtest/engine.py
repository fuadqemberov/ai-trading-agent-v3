import numpy as np
import pandas as pd
from app.collectors.indicators import compute_indicators


def run_v3_quant_backtest(
    df: pd.DataFrame,
    *,
    leverage: int = 3,
    allow_short: bool = True,
    min_adx: float = 20.0,
    atr_sl_mult: float = 1.5,
    atr_tp_mult: float = 3.0,
    risk_per_trade_pct: float = 0.015,
    max_margin_pct: float = 0.20,
    enable_breakeven_trailing: bool = True,
    breakeven_trigger_r: float = 1.0,
    trailing_atr_mult: float = 1.2,
    fee_pct: float = 0.0005,
    slippage_pct: float = 0.0004,
    initial_capital: float = 1000.0,
) -> dict:
    """
    Realistic v3 Quantitative Futures Backtester matching live strategy:
    - EMA20/50/200 Trend Filter + ADX Trend Strength
    - Donchian(20) Breakout + EMA20 Pullback setups
    - Dynamic ATR SL/TP + Auto Breakeven & ATR Trailing Stop
    - Fixed-Fractional Risk Position Sizing + Taker Fees & Slippage
    - Zero look-ahead bias (signal on candle i-1 close, execution on candle i open)
    """
    data = compute_indicators(df).dropna().reset_index(drop=True)
    if len(data) < 60:
        raise ValueError("Not enough candles to run backtest (need >= 60 valid candles after EMA200)")

    equity = initial_capital
    equity_curve = [equity]

    pos_side = 0  # 0=flat, 1=LONG, -1=SHORT
    entry_px = 0.0
    sl_px = 0.0
    initial_sl = 0.0
    tp_px = 0.0
    pos_atr = 0.0
    notional = 0.0
    risk_usd = 0.0

    trade_pnls = []
    r_multiples = []
    cost_rate = (fee_pct + slippage_pct) * 2.0

    for i in range(2, len(data)):
        cur = data.iloc[i]
        prev = data.iloc[i - 1]
        prev2 = data.iloc[i - 2]

        open_px = float(cur["open"])
        high = float(cur["high"])
        low = float(cur["low"])
        close_cur = float(cur["close"])

        # 1. Manage OPEN position (check SL/TP + Breakeven/Trailing)
        if pos_side == 1:
            exited = False
            exit_px = 0.0
            if low <= sl_px:
                exit_px = sl_px
                exited = True
            elif high >= tp_px:
                exit_px = tp_px
                exited = True
            elif enable_breakeven_trailing:
                init_risk = abs(entry_px - initial_sl)
                if init_risk > 0 and (high - entry_px) / init_risk >= breakeven_trigger_r:
                    be = entry_px * (1.0 + cost_rate)
                    trail = close_cur - pos_atr * trailing_atr_mult
                    sl_px = max(sl_px, be, trail)

            if exited:
                gross_ret = (exit_px - entry_px) / entry_px
                net_pnl = notional * (gross_ret - cost_rate)
                equity = max(0.0, equity + net_pnl)
                trade_pnls.append(net_pnl)
                r_multiples.append(net_pnl / risk_usd if risk_usd > 0 else 0.0)
                pos_side = 0

        elif pos_side == -1:
            exited = False
            exit_px = 0.0
            if high >= sl_px:
                exit_px = sl_px
                exited = True
            elif low <= tp_px:
                exit_px = tp_px
                exited = True
            elif enable_breakeven_trailing:
                init_risk = abs(entry_px - initial_sl)
                if init_risk > 0 and (entry_px - low) / init_risk >= breakeven_trigger_r:
                    be = entry_px * (1.0 - cost_rate)
                    trail = close_cur + pos_atr * trailing_atr_mult
                    sl_px = min(sl_px, be, trail)

            if exited:
                gross_ret = (entry_px - exit_px) / entry_px
                net_pnl = notional * (gross_ret - cost_rate)
                equity = max(0.0, equity + net_pnl)
                trade_pnls.append(net_pnl)
                r_multiples.append(net_pnl / risk_usd if risk_usd > 0 else 0.0)
                pos_side = 0

        # 2. Check new entry on previous CLOSED candle (i-1) -> enter at current OPEN (i)
        if pos_side == 0 and equity > 20.0:
            adx = float(prev["adx_14"])
            atr = float(prev["atr_14"])
            rsi = float(prev["rsi_14"])
            vol_r = float(prev["vol_ratio"])
            c_prev = float(prev["close"])
            o_prev = float(prev["open"])
            l_prev = float(prev["low"])
            h_prev = float(prev["high"])
            e20 = float(prev["ema_20"])
            e50 = float(prev["ema_50"])
            e200 = float(prev["ema_200"])
            p_di = float(prev["plus_di"])
            m_di = float(prev["minus_di"])
            mh = float(prev["macd_hist"])
            mh_prev = float(prev2["macd_hist"])
            don_h = float(prev["donchian_high_20"])
            don_l = float(prev["donchian_low_20"])

            if adx >= min_adx and atr > 0:
                new_side = 0
                # LONG setups
                if c_prev > e50 and e20 > e50 and c_prev > e200:
                    breakout_l = (c_prev > don_h and c_prev > o_prev and vol_r >= 1.4 and p_di > m_di and rsi < 74)
                    pullback_l = (l_prev <= e20 * 1.003 and c_prev > e20 and c_prev > o_prev and 40 <= rsi <= 60 and mh > mh_prev and p_di > m_di)
                    if breakout_l or pullback_l:
                        new_side = 1
                # SHORT setups
                elif allow_short and c_prev < e50 and e20 < e50 and c_prev < e200:
                    breakout_s = (c_prev < don_l and c_prev < o_prev and vol_r >= 1.4 and m_di > p_di and rsi > 26)
                    pullback_s = (h_prev >= e20 * 0.997 and c_prev < e20 and c_prev < o_prev and 40 <= rsi <= 60 and mh < mh_prev and m_di > p_di)
                    if breakout_s or pullback_s:
                        new_side = -1

                if new_side != 0:
                    entry_px = open_px
                    pos_atr = atr
                    max_safe_sl_pct = (1.0 / leverage) * 0.70
                    if new_side == 1:
                        sl_px = max(entry_px - atr * atr_sl_mult, entry_px * (1.0 - max_safe_sl_pct))
                        sl_dist = max(entry_px - sl_px, entry_px * 0.004)
                        tp_px = entry_px + sl_dist * (atr_tp_mult / atr_sl_mult)
                    else:
                        sl_px = min(entry_px + atr * atr_sl_mult, entry_px * (1.0 + max_safe_sl_pct))
                        sl_dist = max(sl_px - entry_px, entry_px * 0.004)
                        tp_px = entry_px - sl_dist * (atr_tp_mult / atr_sl_mult)

                    initial_sl = sl_px
                    sl_dist_pct = sl_dist / entry_px
                    target_risk = equity * risk_per_trade_pct
                    notional = min(target_risk / sl_dist_pct, equity * max_margin_pct * leverage)
                    risk_usd = notional * sl_dist_pct
                    pos_side = new_side

        equity_curve.append(equity)

    eq_series = pd.Series(equity_curve)
    running_max = eq_series.cummax().replace(0, np.nan)
    max_dd = float(((eq_series / running_max) - 1.0).min() * 100.0) if not eq_series.empty else 0.0

    wins = [p for p in trade_pnls if p > 0]
    losses = [p for p in trade_pnls if p <= 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)
    win_rate = round((len(wins) / len(trade_pnls)) * 100.0, 2) if trade_pnls else 0.0
    avg_r = round(float(np.mean(r_multiples)), 2) if r_multiples else 0.0
    expectancy = round(float(np.mean(trade_pnls)), 2) if trade_pnls else 0.0

    total_ret = ((equity / initial_capital) - 1.0) * 100.0
    buy_hold = ((float(data["close"].iloc[-1]) / float(data["close"].iloc[0])) - 1.0) * 100.0

    return {
        "strategy": "v3_quant_htf_atr_trailing",
        "candles_tested": int(len(data)),
        "leverage": leverage,
        "risk_per_trade_pct": risk_per_trade_pct * 100,
        "initial_capital": initial_capital,
        "final_equity": round(equity, 2),
        "total_return_pct": round(total_ret, 2),
        "buy_and_hold_pct": round(buy_hold, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "completed_trades": len(trade_pnls),
        "win_rate_pct": win_rate,
        "profit_factor": profit_factor,
        "avg_r_multiple": avg_r,
        "expectancy_usd": expectancy,
    }
