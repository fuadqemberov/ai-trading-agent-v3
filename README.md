# AI Trading Agent v3

## v3.1 changes (review + backtest driven)

Full findings and numbers: **[REVIEW.md](REVIEW.md)**.

* `app/backtest/portfolio.py` — portfolio backtester that calls the same signal, sizing and exit code as the worker (HTF trend, BTC regime, funding filter, position limits, fees, slippage, funding payments).
* `app/execution/exits.py`, `app/execution/sizing.py` — pure math shared by worker, paper broker and backtester.
* Paper broker: slippage on entry/exit, exits replayed on real 1-minute candles (wicks and gaps), funding accrual.
* One decision per signal candle, stale-signal and chase guards, risk pre-check before the LLM call.
* Live safety: mandatory stop (position is flattened if the stop is rejected), leverage must be set, new stop placed before the old one is cancelled, real exit fills.
* Default profile switched to 4h / 1d breakout with a 4 x ATR trailing stop.

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -q                                   # unit tests (no network)
python scripts/paper_smoke_test.py          # one real paper cycle, no Docker needed
python scripts/download_history.py --out data
python scripts/backtest.py --data data --start 2025-07-01
```
