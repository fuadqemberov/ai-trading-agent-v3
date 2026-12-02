import pytest
from app.agent.schemas import AIVetoDecision
from app.execution.exits import (
    apply_slippage, calculate_net_futures_pnl, compute_trailing_stop_update, step_position,
)
from app.execution.position_manager import replay_paper_position
from app.execution.sizing import compute_fixed_fractional_size

LONG = dict(side="LONG", entry_price=100.0, initial_sl=96.0, current_sl=96.0, take_profit=108.0, atr=1.0, trailing_active=False)


def bar(o, h, l, c, **kw):
    return step_position(**{**LONG, **kw}, bar_open=o, bar_high=h, bar_low=l, bar_close=c)


def test_stop_checked_before_target_in_same_bar():
    d = bar(100, 109, 95, 104)          # touches both SL and TP -> must count as the loss
    assert d.closed and d.status == "CLOSED_SL" and d.exit_price == 96.0


def test_gap_through_stop_fills_at_open_not_at_stop():
    d = bar(93, 94, 92, 93)
    assert d.closed and d.exit_price == 93.0


def test_take_profit_and_none_take_profit():
    assert bar(100, 109, 99, 108).status == "CLOSED_TP"
    assert not bar(100, 109, 99, 108, take_profit=None).closed


def test_short_mirror():
    d = step_position(side="SHORT", entry_price=100, initial_sl=104, current_sl=104, take_profit=92, atr=1,
                      trailing_active=False, bar_open=100, bar_high=105, bar_low=91, bar_close=95)
    assert d.status == "CLOSED_SL" and d.exit_price == 104


def test_trailing_never_loosens_and_only_moves_in_profit():
    moved, sl = compute_trailing_stop_update(side="LONG", entry_price=100, current_price=110, initial_sl=96,
                                             current_sl=96, atr=2, breakeven_trigger_r=0, trailing_atr_mult=4,
                                             move_to_breakeven=False)
    assert moved and sl == 102
    moved, sl2 = compute_trailing_stop_update(side="LONG", entry_price=100, current_price=105, initial_sl=96,
                                              current_sl=sl, atr=2, breakeven_trigger_r=0, trailing_atr_mult=4,
                                              move_to_breakeven=False)
    assert not moved and sl2 == sl
    moved, _ = compute_trailing_stop_update(side="LONG", entry_price=100, current_price=99, initial_sl=96,
                                            current_sl=96, atr=2, breakeven_trigger_r=0, trailing_atr_mult=4,
                                            move_to_breakeven=False)
    assert not moved


def test_slippage_always_hurts():
    assert apply_slippage(100, "buy", 0.001) > 100 > apply_slippage(100, "sell", 0.001)


def test_pnl_includes_fees_and_funding():
    fees, pnl, _, r = calculate_net_futures_pnl(side="LONG", entry_price=100, exit_price=110, amount=1,
                                                margin_usd=33, risk_usd=5, taker_fee_pct=0.001, funding_paid_usd=0.5)
    assert fees == pytest.approx(0.21) and pnl == pytest.approx(10 - 0.21 - 0.5) and r == pytest.approx(1.86)


def test_sizing_risks_exactly_the_target_and_respects_margin_cap():
    sl, risk, margin, notional, amount = compute_fixed_fractional_size(
        live_equity_usd=1000, free_balance_usd=1000, entry_price=100, stop_loss=92, side="LONG", leverage=3,
        risk_per_trade_pct=0.015, max_margin_pct=0.20)
    assert sl == 92 and risk == pytest.approx(15.0) and notional == pytest.approx(187.5) and margin == pytest.approx(62.5)
    *_, margin, notional, _ = compute_fixed_fractional_size(
        live_equity_usd=1000, free_balance_usd=1000, entry_price=100, stop_loss=99.5, side="LONG", leverage=3,
        risk_per_trade_pct=0.015, max_margin_pct=0.20)
    assert margin == pytest.approx(200.0) and notional == pytest.approx(600.0)   # capped at 20% margin


def test_llm_direction_words_are_never_an_approval():
    for word in ("SELL", "SHORT", "BUY", "LONG", "HOLD", "maybe"):
        assert AIVetoDecision(verdict=word, conviction=0.9, reasoning="direction word").verdict == "VETO"
    assert AIVetoDecision(verdict="approve", conviction=0.9, reasoning="clean setup").verdict == "APPROVE"


REPLAY = dict(side="LONG", entry_price=100.0, initial_sl=96.0, current_sl=96.0, take_profit=None, atr=1.0,
              trailing_active=False, since_ms=0, breakeven_trigger_r=0.0, trailing_atr_mult=4.0, move_to_breakeven=False)
M = 60_000


def test_paper_replay_catches_a_wick_between_two_polls():
    candles = [[0, 100, 101, 99, 100, 1], [M, 100, 100, 95, 100, 1]]     # wick to 95, price back at 100
    r = replay_paper_position(**REPLAY, candles_1m=candles, now_ms=2 * M, last_price=100.0, trail_event=None)
    assert r["closed"] and r["status"] == "CLOSED_SL" and r["exit_price"] == 96.0 and r["exit_ms"] == 2 * M


def test_paper_replay_ignores_unfinished_candle_and_trails_only_on_timeframe_close():
    candles = [[0, 100, 111, 100, 110, 1], [M, 110, 111, 109, 110, 1], [2 * M, 110, 110, 90, 91, 1]]  # last one still forming
    r = replay_paper_position(**REPLAY, candles_1m=candles, now_ms=2 * M + 5, last_price=110.0, trail_event=None)
    assert not r["closed"] and r["sl"] == 96.0 and r["checked_ms"] == 2 * M      # no trail without a closed TF candle
    r = replay_paper_position(**REPLAY, candles_1m=candles, now_ms=2 * M + 5, last_price=110.0, trail_event=(M, 110.0))
    assert not r["closed"] and r["sl"] == 106.0 and r["sl_moved"] and r["trailing_active"]
