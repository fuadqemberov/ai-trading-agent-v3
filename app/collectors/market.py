import math
from datetime import datetime, timezone
from typing import Optional
import ccxt.async_support as ccxt
import pandas as pd
from app.collectors.indicators import compute_indicators
from app.config import get_settings


class MarketCollector:
    """
    USDT-M Perpetual Futures Collector, All-Coins Scanner & BTC Market Regime Detector.
    """

    def __init__(self) -> None:
        settings = get_settings()
        self.settings = settings
        exchange_cls = getattr(ccxt, settings.exchange_id)
        config = {
            "enableRateLimit": True,
            "options": {"defaultType": settings.market_type},
        }
        if settings.exchange_api_key and settings.exchange_api_secret:
            config["apiKey"] = settings.exchange_api_key
            config["secret"] = settings.exchange_api_secret
        self.exchange = exchange_cls(config)
        if settings.trading_mode == "testnet":
            self.exchange.set_sandbox_mode(True)
        self._markets_loaded = False

    async def close(self) -> None:
        await self.exchange.close()

    async def ensure_markets(self) -> None:
        if not self._markets_loaded:
            await self.exchange.load_markets()
            self._markets_loaded = True

    def _is_usdt_perp(self, symbol: str) -> bool:
        market = self.exchange.markets.get(symbol)
        if not market or not market.get("active", True):
            return False
        is_swap = bool(market.get("swap") or market.get("future"))
        is_linear = market.get("linear", True) is not False
        is_usdt = market.get("quote") == "USDT" and market.get("settle", "USDT") == "USDT"
        return is_swap and is_linear and is_usdt

    async def detect_btc_regime(self) -> dict:
        """
        Evaluates Bitcoin on HTF (4h) + primary (1h) to determine overall crypto market regime:
        BULLISH | BEARISH | NEUTRAL | SHOCK_DOWN | SHOCK_UP
        Prevents opening altcoin LONGs while BTC is dumping (and vice versa).
        """
        await self.ensure_markets()
        btc_sym = "BTC/USDT:USDT" if "BTC/USDT:USDT" in self.exchange.markets else "BTC/USDT"
        df_htf = await self.fetch_ohlcv_df(btc_sym, timeframe=self.settings.htf_timeframe, limit=500)
        df_1h = await self.fetch_ohlcv_df(btc_sym, timeframe=self.settings.timeframe, limit=50)

        ind_htf = compute_indicators(df_htf)
        closed_htf = ind_htf.iloc[-2]
        live_px = float(df_1h.iloc[-1]["close"])
        # "4h shock" measured in candles of the execution timeframe (was hard-coded to 4 x 1h candles,
        # which silently became a 16h window as soon as TIMEFRAME=4h was used).
        bars_back = max(1, 4 // self.settings.timeframe_hours)
        px_4h_ago = float(df_1h.iloc[-2 - bars_back]["close"]) if len(df_1h) >= bars_back + 3 else live_px
        change_4h_pct = ((float(df_1h.iloc[-2]["close"]) / px_4h_ago) - 1.0) * 100.0

        ema20 = float(closed_htf["ema_20"])
        ema50 = float(closed_htf["ema_50"])
        ema200 = float(closed_htf["ema_200"])
        adx = float(closed_htf["adx_14"]) if pd.notna(closed_htf["adx_14"]) else 0.0

        # Acute BTC shock override (e.g. sudden -2.5% dump in 4 hours)
        if change_4h_pct <= -2.5:
            regime = "BEARISH"
            allow_long, allow_short = False, True
            note = f"BTC sharp dump ({change_4h_pct:.2f}% in 4h)"
        elif change_4h_pct >= 2.5:
            regime = "BULLISH"
            allow_long, allow_short = True, False
            note = f"BTC sharp rally (+{change_4h_pct:.2f}% in 4h)"
        elif live_px > ema50 and ema20 > ema50:
            regime = "BULLISH"
            allow_long, allow_short = True, False
            note = "BTC 4h bullish structure (price > EMA50 & EMA20 > EMA50)"
        elif live_px < ema50 and ema20 < ema50:
            regime = "BEARISH"
            allow_long, allow_short = False, True
            note = "BTC 4h bearish structure (price < EMA50 & EMA20 < EMA50)"
        else:
            regime = "NEUTRAL"
            allow_long, allow_short = True, True
            note = "BTC sideways/neutral — both directions allowed if coin has strong trend"

        return {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "btc_symbol": btc_sym,
            "btc_price": round(live_px, 2),
            "btc_4h_change_pct": round(change_4h_pct, 2),
            "btc_htf_ema20": round(ema20, 2),
            "btc_htf_ema50": round(ema50, 2),
            "btc_htf_ema200": round(ema200, 2),
            "btc_htf_adx": round(adx, 2),
            "regime": regime,
            "allow_long": allow_long,
            "allow_short": allow_short,
            "note": note,
        }

    async def scan_all_futures_coins(self) -> tuple[list[str], dict[str, dict], dict]:
        await self.ensure_markets()
        tickers = await self.exchange.fetch_tickers()

        candidates = []
        total_usdt_perps = 0

        for sym, t in tickers.items():
            if not self._is_usdt_perp(sym):
                continue
            total_usdt_perps += 1
            quote_vol = float(t.get("quoteVolume") or 0.0)
            pct = abs(float(t.get("percentage") or 0.0))
            last = t.get("last")
            if not last or quote_vol < self.settings.min_24h_quote_volume_usd:
                continue

            # Favor liquid coins with meaningful movement (avoid extreme >40% blow-off pump traps)
            clamped_pct = min(pct, 25.0)
            score = (clamped_pct + 0.5) * math.log1p(quote_vol)
            candidates.append(
                {
                    "symbol": sym,
                    "last": float(last),
                    "change_24h_pct": round(float(t.get("percentage") or 0.0), 2),
                    "quote_volume_24h": round(quote_vol, 2),
                    "score": score,
                }
            )

        candidates.sort(key=lambda x: x["score"], reverse=True)

        selected: list[str] = []
        seen: set[str] = set()

        for p in self.settings.pinned_symbol_list:
            normalized = p if p in self.exchange.markets else f"{p}:USDT"
            if normalized in self.exchange.markets and normalized not in seen:
                selected.append(normalized)
                seen.add(normalized)

        if self.settings.scan_all_coins:
            limit = self.settings.max_coins_per_cycle
            for c in candidates:
                sym = c["symbol"]
                if sym in seen:
                    continue
                if limit > 0 and len(selected) >= limit:
                    break
                selected.append(sym)
                seen.add(sym)

        summary = {
            "scanned_at": datetime.now(timezone.utc).isoformat(),
            "total_usdt_perps_on_exchange": total_usdt_perps,
            "liquid_candidates": len(candidates),
            "selected_for_deep_scan": len(selected),
            "top_movers": candidates[:15],
        }
        return selected, tickers, summary

    async def fetch_ohlcv_df(self, symbol: str, timeframe: str, limit: int = 230) -> pd.DataFrame:
        await self.ensure_markets()
        raw = await self.exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
        df = pd.DataFrame(raw, columns=["timestamp", "open", "high", "low", "close", "volume"])
        df["time"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        return df

    async def fetch_history_df(self, symbol: str, timeframe: str, candles: int) -> pd.DataFrame:
        """Up to `candles` most recent candles, paginated (single requests are capped by the exchange)."""
        tf_ms = self.exchange.parse_timeframe(timeframe) * 1000
        since = self.exchange.milliseconds() - candles * tf_ms
        raw = await self.fetch_ohlcv_since(symbol, timeframe, since, max_pages=candles // 1000 + 2)
        df = pd.DataFrame(raw, columns=["timestamp", "open", "high", "low", "close", "volume"])
        return df.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)

    async def fetch_ohlcv_since(self, symbol: str, timeframe: str, since_ms: int, max_pages: int = 5) -> list[list]:
        """Raw [ts, o, h, l, c, v] candles from since_ms onward (paginated)."""
        await self.ensure_markets()
        out: list[list] = []
        cursor = since_ms
        for _ in range(max_pages):
            batch = await self.exchange.fetch_ohlcv(symbol, timeframe=timeframe, since=cursor, limit=1000)
            if not batch:
                break
            out.extend(batch)
            if len(batch) < 1000:
                break
            cursor = int(batch[-1][0]) + 1
        return out

    async def fetch_funding_history(self, symbol: str, since_ms: int) -> list[tuple[int, float]]:
        """Settled funding payments [(timestamp_ms, rate)] since since_ms. Empty list on failure."""
        try:
            rows = await self.exchange.fetch_funding_rate_history(symbol, since=since_ms, limit=100)
            return [(int(r["timestamp"]), float(r["fundingRate"])) for r in rows if r.get("fundingRate") is not None]
        except Exception:
            return []

    async def fetch_funding_rate(self, symbol: str) -> Optional[float]:
        try:
            data = await self.exchange.fetch_funding_rate(symbol)
            rate = data.get("fundingRate")
            return round(float(rate), 6) if rate is not None else None
        except Exception:
            return None

    def format_ticker(self, symbol: str, ticker: Optional[dict]) -> dict:
        t = ticker or {}
        return {
            "symbol": symbol,
            "last": t.get("last"),
            "bid": t.get("bid"),
            "ask": t.get("ask"),
            "change_24h_pct": t.get("percentage"),
            "quote_volume_24h": t.get("quoteVolume"),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
