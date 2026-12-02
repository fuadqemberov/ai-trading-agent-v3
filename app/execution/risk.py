from dataclasses import dataclass
from typing import Optional
from app.agent.schemas import AIVetoDecision
from app.config import get_settings
from app.db import db
from app.execution.sizing import compute_fixed_fractional_size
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


async def precheck_risk(setup: QuantSetup) -> Optional[str]:
    """
    Cheap portfolio-level gates, run BEFORE the LLM audit so no tokens are spent on a
    trade that could never be opened. Returns a block reason, or None when clear.
    """
    settings = get_settings()

    if db.redis:
        if await db.redis.get("risk:kill_switch") == "1":
            return "Global kill-switch is active"
        if await db.redis.exists(f"risk:cooldown:{setup.symbol}"):
            return f"Symbol {setup.symbol} in cooldown"

    if db.pool:
        wallet = await db.get_live_wallet_summary()
        live_equity = wallet["live_equity_usd"]
        daily_loss = await db.get_today_realized_loss_usd()
        max_loss_usd = live_equity * settings.max_daily_loss_pct
        if daily_loss >= max_loss_usd:
            return f"Daily loss limit reached (${daily_loss:.2f} >= ${max_loss_usd:.2f})"

        if await db.has_open_position(setup.symbol):
            return f"Already OPEN position on {setup.symbol}"

        open_count = await db.count_open_positions()
        if open_count >= settings.max_open_positions:
            return f"Max open positions reached ({open_count}/{settings.max_open_positions})"

        same_dir_count = await db.count_open_positions_by_side(setup.side)
        if same_dir_count >= settings.max_same_direction_positions:
            return f"Correlation guard: already {same_dir_count} open {setup.side} positions"

    return None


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

    # Re-check: the LLM call takes seconds and another position may have been opened meanwhile.
    blocked = await precheck_risk(setup)
    wallet = await db.get_live_wallet_summary()
    live_equity = wallet["live_equity_usd"]
    free_balance = wallet["free_balance_usd"]
    if blocked:
        return RiskVerdict(approved=False, note=blocked, leverage=leverage, live_equity_usd=live_equity)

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

    tp: Optional[float] = None
    if settings.use_take_profit and setup.take_profit:
        # Keep at least 2.0 R:R relative to the (possibly clamped) stop
        sl_dist = abs(setup.entry_price - clamped_sl)
        if setup.side == "LONG":
            tp = max(setup.take_profit, round(setup.entry_price + sl_dist * 2.0, 8))
        else:
            tp = min(setup.take_profit, round(setup.entry_price - sl_dist * 2.0, 8))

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


async def start_symbol_cooldown(symbol: str) -> None:
    """Called only after an order was actually opened (a rejected order must not lock the symbol)."""
    settings = get_settings()
    if db.redis and settings.cooldown_minutes > 0:
        await db.redis.setex(f"risk:cooldown:{symbol}", settings.cooldown_minutes * 60, "1")
