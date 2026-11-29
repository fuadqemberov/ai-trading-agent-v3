from dataclasses import dataclass
from typing import Optional
from app.agent.schemas import AIVetoDecision
from app.config import get_settings
from app.db import db
from app.strategy.quant_engine import QuantSetup


@dataclass
class RiskVerdict:
    approved: bool
    note: str
    leverage: int = 3
    margin_mode: str = "isolated"
    live_equity_usd: float = 0.0
    risk_usd: float = 0.0
    margin_usd: float = 0.0
    notional_usd: float = 0.0
    position_size_base: float = 0.0
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None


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
        round(sl, 6),
        round(actual_risk_usd, 2),
        round(margin_usd, 2),
        round(notional_usd, 2),
        round(amount_base, 6),
    )


async def evaluate_risk(setup: QuantSetup, ai_decision: AIVetoDecision) -> RiskVerdict:
    settings = get_settings()
    leverage = settings.effective_leverage

    if ai_decision.verdict != "APPROVE":
        return RiskVerdict(approved=False, note=f"Vetoed by AI ({', '.join(ai_decision.red_flags) or 'low quality'})", leverage=leverage)

    if ai_decision.conviction < settings.min_ai_conviction:
        return RiskVerdict(
            approved=False,
            note=f"AI conviction {ai_decision.conviction:.2f} < threshold {settings.min_ai_conviction:.2f}",
            leverage=leverage,
        )

    wallet = await db.get_live_wallet_summary()
    live_equity = wallet["live_equity_usd"]
    free_balance = wallet["free_balance_usd"]

    if db.redis:
        if await db.redis.get("risk:kill_switch") == "1":
            return RiskVerdict(approved=False, note="Global kill-switch is active", leverage=leverage, live_equity_usd=live_equity)

        if await db.redis.exists(f"risk:cooldown:{setup.symbol}"):
            return RiskVerdict(approved=False, note=f"Symbol {setup.symbol} in cooldown", leverage=leverage, live_equity_usd=live_equity)

        daily_loss = float(await db.redis.get("risk:daily_loss_usd") or 0.0)
        max_loss_usd = live_equity * settings.max_daily_loss_pct
        if daily_loss >= max_loss_usd:
            return RiskVerdict(
                approved=False,
                note=f"Daily loss limit reached (${daily_loss:.2f} >= ${max_loss_usd:.2f})",
                leverage=leverage,
                live_equity_usd=live_equity,
            )

    if db.pool:
        if await db.has_open_position(setup.symbol):
            return RiskVerdict(approved=False, note=f"Already OPEN position on {setup.symbol}", leverage=leverage, live_equity_usd=live_equity)

        open_count = await db.count_open_positions()
        if open_count >= settings.max_open_positions:
            return RiskVerdict(
                approved=False,
                note=f"Max open positions reached ({open_count}/{settings.max_open_positions})",
                leverage=leverage,
                live_equity_usd=live_equity,
            )

        same_dir_count = await db.count_open_positions_by_side(setup.side)
        if same_dir_count >= settings.max_same_direction_positions:
            return RiskVerdict(
                approved=False,
                note=f"Correlation guard: already {same_dir_count} open {setup.side} positions",
                leverage=leverage,
                live_equity_usd=live_equity,
            )

    clamped_sl, risk_usd, margin_usd, notional_usd, amount_base = compute_fixed_fractional_size(
        live_equity_usd=live_equity,
        free_balance_usd=free_balance,
        entry_price=setup.entry_price,
        stop_loss=setup.stop_loss,
        side=setup.side,
        leverage=leverage,
        risk_per_trade_pct=settings.risk_per_trade_pct,
        max_margin_pct=settings.max_margin_pct,
        risk_multiplier=ai_decision.risk_multiplier,
    )

    if amount_base <= 0 or margin_usd < 5.0:
        return RiskVerdict(approved=False, note="Insufficient free balance or position too small", leverage=leverage, live_equity_usd=live_equity)

    # Ensure TP reflects at least 2.0 R:R relative to clamped SL
    sl_dist = abs(setup.entry_price - clamped_sl)
    if setup.side == "LONG":
        tp = max(setup.take_profit, round(setup.entry_price + sl_dist * 2.0, 6))
    else:
        tp = min(setup.take_profit, round(setup.entry_price - sl_dist * 2.0, 6))

    if db.redis:
        await db.redis.setex(f"risk:cooldown:{setup.symbol}", settings.cooldown_minutes * 60, "1")

    return RiskVerdict(
        approved=True,
        note=f"Approved ({leverage}x {settings.margin_mode} | risk=${risk_usd} | margin=${margin_usd} | notional=${notional_usd})",
        leverage=leverage,
        margin_mode=settings.margin_mode,
        live_equity_usd=live_equity,
        risk_usd=risk_usd,
        margin_usd=margin_usd,
        notional_usd=notional_usd,
        position_size_base=amount_base,
        stop_loss=clamped_sl,
        take_profit=tp,
    )
