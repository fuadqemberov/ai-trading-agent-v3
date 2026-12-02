Retired in v3.1.

The old single-symbol backtester here did not replay the live strategy (no higher-timeframe
trend, no BTC regime filter, no funding, no portfolio limits), so its results were misleading.
Use app.backtest.portfolio.run_portfolio_backtest or scripts/backtest.py instead.
This file is safe to delete.
