"""Pure position sizing math (no DB / network imports) shared by live risk checks and backtests."""


def compute_fixed_fractional_size(
    *,
    live_equity_usd: float,
    free_balance_usd: float,
    entry_price: float,
    stop_loss: float,
    side: str,
    leverage: int,
    risk_per_trade_pct: float,
    max_margin_pct: float,
    risk_multiplier: float = 1.0,
) -> tuple[float, float, float, float, float]:
    """
    Fixed-Fractional Risk Position Sizing:
    Sizes position dynamically by Stop-Loss distance so every trade risks a controlled % of equity,
    while clamping SL strictly inside isolated liquidation bounds and capping margin usage.
    Returns: (clamped_sl, risk_usd, margin_usd, notional_usd, amount_base)
    """
    # Liquidation-safe SL boundary (~70% of 1/leverage distance for isolated margin)
    max_safe_sl_pct = (1.0 / leverage) * 0.70

    if side == "LONG":
        min_safe_sl = entry_price * (1.0 - max_safe_sl_pct)
        sl = max(stop_loss, min_safe_sl)
        sl_dist_pct = (entry_price - sl) / entry_price
    else:
        max_safe_sl = entry_price * (1.0 + max_safe_sl_pct)
        sl = min(stop_loss, max_safe_sl)
        sl_dist_pct = (sl - entry_price) / entry_price

    # Guard against unrealistically tight SL (< 0.4%)
    sl_dist_pct = max(sl_dist_pct, 0.004)

    target_risk_usd = live_equity_usd * risk_per_trade_pct * risk_multiplier
    raw_notional = target_risk_usd / sl_dist_pct

    # Cap notional by both max_margin_pct and available free balance
    max_margin_usd = min(live_equity_usd * max_margin_pct, free_balance_usd * 0.95)
    max_notional_usd = max_margin_usd * leverage

    notional_usd = min(raw_notional, max_notional_usd)
    margin_usd = notional_usd / leverage
    actual_risk_usd = notional_usd * sl_dist_pct
    amount_base = notional_usd / entry_price

    return (
        round(sl, 8),
        round(actual_risk_usd, 2),
        round(margin_usd, 2),
        round(notional_usd, 2),
        round(amount_base, 8),
    )
