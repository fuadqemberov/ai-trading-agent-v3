"""
Downloads Binance USDT-M 1h candles + funding history from the public archive (no API key).

  python scripts/download_history.py --out data --start 2023-01 --symbols BTC ETH SOL
"""
import argparse
import concurrent.futures as cf
import io
import os
import urllib.request
import zipfile
from datetime import datetime, timezone
import pandas as pd

BASE = "https://data.binance.vision/data/futures/um/monthly"
DEFAULT = ("BTC ETH SOL BNB XRP DOGE ADA AVAX LINK LTC DOT TRX BCH ATOM NEAR APT ARB OP SUI FIL INJ ETC UNI AAVE").split()


def _get(url: str):
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.read()
    except Exception:
        return None


def _csv(blob: bytes) -> str:
    z = zipfile.ZipFile(io.BytesIO(blob))
    return z.read(z.namelist()[0]).decode()


def klines(sym: str, month: str):
    blob = _get(f"{BASE}/klines/{sym}USDT/1h/{sym}USDT-1h-{month}.zip")
    if not blob:
        return None
    raw = _csv(blob)
    d = pd.read_csv(io.StringIO(raw), header=0 if raw.startswith("open_time") else None).iloc[:, :6]
    d.columns = ["timestamp", "open", "high", "low", "close", "volume"]
    return d


def funding(sym: str, month: str):
    blob = _get(f"{BASE}/fundingRate/{sym}USDT/{sym}USDT-fundingRate-{month}.zip")
    if not blob:
        return None
    d = pd.read_csv(io.StringIO(_csv(blob))).iloc[:, [0, 2]]
    d.columns = ["timestamp", "rate"]
    return d


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data")
    ap.add_argument("--start", default="2023-01")
    ap.add_argument("--symbols", nargs="*", default=DEFAULT)
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    now = datetime.now(timezone.utc)
    y0, m0 = map(int, args.start.split("-"))
    months = [f"{y}-{m:02d}" for y in range(y0, now.year + 1) for m in range(1, 13) if (y0, m0) <= (y, m) < (now.year, now.month)]
    for s in args.symbols:
        with cf.ThreadPoolExecutor(12) as ex:
            ks = [x for x in ex.map(lambda mo: klines(s, mo), months) if x is not None]
            fs = [x for x in ex.map(lambda mo: funding(s, mo), months) if x is not None]
        if not ks:
            print(f"{s}: no data"); continue
        k = pd.concat(ks).drop_duplicates("timestamp").sort_values("timestamp").astype(float)
        k.to_parquet(f"{args.out}/{s}_1h.parquet")
        f = pd.concat(fs).drop_duplicates("timestamp").sort_values("timestamp") if fs else pd.DataFrame(columns=["timestamp", "rate"])
        f.to_parquet(f"{args.out}/{s}_fr.parquet")
        print(f"{s}: {len(k)} candles, {len(f)} funding rows")


if __name__ == "__main__":
    main()
