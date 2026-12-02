"""
Pure (no DB / no network) position math shared by the paper broker, the live
position monitor and the portfolio backtester, so all three behave identically.
"""
from dataclasses import dataclass
from typing import Optional


@dataclass
class ExitDecision:
    closed: bool
    status: Optional[str]      # CLOSED_SL | CLOSED_TRAILING_SL | CLOSED_TP | None
    exit_price: float          # raw trigger/fill price BEFORE slippage
    new_sl: float              # stop to carry into the next bar
    trailing_active: bool


def calculate_net_futures_pnl(
    *,
    side: str,
    entry_price: float,
    exit_price: float,
    amount: float,
    margin_usd: float,
    risk_usd: float,
    taker_fee_pct: float = 0.0005,
    funding_paid_usd: float = 0.0,
) -> tuple[float, float, float, float]:
    """
    Net futures PnL including entry + exit taker fees and accumulated funding payments.
    Returns: (fees_usd, net_pnl_usd, net_pnl_pct_on_margin, r_multiple)
    """
    if side == "LONG":
        gross_pnl = (exit_price - entry_price) * amount
    else:
        gross_pnl = (entry_price - exit_price) * amount

    fees_usd = (entry_price * amount + exit_price * amount) * taker_fee_pct
    net_pnl = gross_pnl - fees_usd - funding_paid_usd

    pnl_pct = (net_pnl / margin_usd * 100.0) if margin_usd > 0 else 0.0
    r_mult = (net_pnl / risk_usd) if risk_usd > 0 else 0.0
    return round(fees_usd, 4), round(net_pnl, 4), round(pnl_pct, 2), round(r_mult, 2)


def apply_slippage(price: float, order_side: str, slippage_pct: float) -> float:
    """A market BUY fills above the reference price, a market SELL below it."""
    return price * (1.0 + slippage_pct) if order_side == "buy" else price * (1.0 - slippage_pct)


def compute_trailing_stop_update(
    *,
    side: str,
    entry_price: float,
    current_price: float,
    initial_sl: float,
    current_sl: float,
    atr: float,
    breakeven_trigger_r: float,
    trailing_atr_mult: float,
    fee_buffer_pct: float = 0.0012,
    move_to_breakeven: bool = True,
) -> tuple[bool, float]:
    """
    Breakeven + ATR trailing stop. Never loosens the stop.
    With move_to_breakeven=False the stop only trails (pure chandelier exit) once the
    trigger is reached, which lets a trend breathe instead of being stopped at entry.
    Returns: (should_update, new_sl)
    """
    initial_risk = abs(entry_price - initial_sl)
    if initial_risk <= 0:
        return False, current_sl

    if side == "LONG":
        r_now = (current_price - entry_price) / initial_risk
        if r_now < breakeven_trigger_r:
            return False, current_sl
        trail_price = current_price - (atr * trailing_atr_mult) if atr > 0 else current_sl
        candidate = max(entry_price * (1.0 + fee_buffer_pct), trail_price) if move_to_breakeven else trail_price
        candidate = round(candidate, 8)
        if candidate > current_sl * 1.0005 and candidate < current_price:
            return True, candidate
    else:
        r_now = (entry_price - current_price) / initial_risk
        if r_now < breakeven_trigger_r:
            return False, current_sl
        trail_price = current_price + (atr * trailing_atr_mult) if atr > 0 else current_sl
        candidate = min(entry_price * (1.0 - fee_buffer_pct), trail_price) if move_to_breakeven else trail_price
        candidate = round(candidate, 8)
        if candidate < current_sl * 0.9995 and candidate > current_price:
            return True, candidate

    return False, current_sl


def step_position(
    *,
    side: str,
    entry_price: float,
    initial_sl: float,
    current_sl: float,
    take_profit: Optional[float],
    atr: float,
    trailing_active: bool,
    bar_open: float,
    bar_high: float,
    bar_low: float,
    bar_close: float,
    enable_trailing: bool = True,
    breakeven_trigger_r: float = 1.0,
    trailing_atr_mult: float = 1.2,
    fee_buffer_pct: float = 0.0012,
    move_to_breakeven: bool = True,
) -> ExitDecision:
    """
    Advances one position through one price bar (a 1m candle live, a 1h candle in backtests).

    Deliberately pessimistic:
      * the stop is checked BEFORE the target, so a bar touching both counts as a loss;
      * a bar that opens beyond the stop fills at the open (gap), not at the stop price;
      * the trailing stop is updated from the bar CLOSE and only protects the NEXT bar.
    """
    sl_status = "CLOSED_TRAILING_SL" if trailing_active else "CLOSED_SL"

    if side == "LONG":
        if bar_open <= current_sl:
            return ExitDecision(True, sl_status, bar_open, current_sl, trailing_active)
        if bar_low <= current_sl:
            return ExitDecision(True, sl_status, current_sl, current_sl, trailing_active)
        if take_profit and bar_high >= take_profit:
            return ExitDecision(True, "CLOSED_TP", take_profit, current_sl, trailing_active)
    else:
        if bar_open >= current_sl:
            return ExitDecision(True, sl_status, bar_open, current_sl, trailing_active)
        if bar_high >= current_sl:
            return ExitDecision(True, sl_status, current_sl, current_sl, trailing_active)
        if take_profit and bar_low <= take_profit:
            return ExitDecision(True, "CLOSED_TP", take_profit, current_sl, trailing_active)

    new_sl = current_sl
    if enable_trailing:
        moved, candidate = compute_trailing_stop_update(
            side=side,
            entry_price=entry_price,
            current_price=bar_close,
            initial_sl=initial_sl,
            current_sl=current_sl,
            atr=atr,
            breakeven_trigger_r=breakeven_trigger_r,
            trailing_atr_mult=trailing_atr_mult,
            fee_buffer_pct=fee_buffer_pct,
            move_to_breakeven=move_to_breakeven,
        )
        if moved:
            new_sl = candidate
            trailing_active = True
    return ExitDecision(False, None, bar_close, new_sl, trailing_active)


def estimate_liquidation_price(side: str, entry_price: float, leverage: int, maintenance_margin_rate: float = 0.005) -> float:
    """Approximate isolated-margin liquidation price (ignores fees / tiered MMR)."""
    if side == "LONG":
        return entry_price * (1.0 - 1.0 / leverage + maintenance_margin_rate)
    return entry_price * (1.0 + 1.0 / leverage - maintenance_margin_rate)
