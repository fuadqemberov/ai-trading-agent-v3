"""
Portfolio backtest of the strategy configured in .env (same code path as the live worker).

  python scripts/download_history.py --out data
  python scripts/backtest.py --data data                      # full history
  python scripts/backtest.py --data data --start 2025-07-01   # out-of-sample window only
"""
import argparse
import glob
import json
import os
import sys
from dataclasses import replace
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.backtest.portfolio import config_from_settings, resample_ohlcv, run_portfolio_backtest  # noqa: E402
from app.config import get_settings  # noqa: E402


def _ms(day: str) -> int:
    return int(pd.Timestamp(day, tz="UTC").timestamp() * 1000)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--trades-csv")
    args = ap.parse_args()

    cfg = config_from_settings(get_settings())
    data, funding = {}, {}
    for path in sorted(glob.glob(f"{args.data}/*_1h.parquet")):
        base = os.path.basename(path).split("_")[0]
        sym = f"{base}/USDT:USDT"
        data[sym] = resample_ohlcv(pd.read_parquet(path), cfg.bar_hours)
        fr = path.replace("_1h.parquet", "_fr.parquet")
        if os.path.exists(fr):
            funding[sym] = pd.read_parquet(fr)
    if not data:
        sys.exit(f"No *_1h.parquet files in {args.data}. Run scripts/download_history.py first.")

    cfg = replace(cfg, start_ms=_ms(args.start) if args.start else None, end_ms=_ms(args.end) if args.end else None)
    res = run_portfolio_backtest(data, funding, cfg)
    if args.trades_csv:
        res["_trades"].to_csv(args.trades_csv, index=False)
    print(json.dumps({k: v for k, v in res.items() if not k.startswith("_")}, indent=2, default=float))


if __name__ == "__main__":
    main()
