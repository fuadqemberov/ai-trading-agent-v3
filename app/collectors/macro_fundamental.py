import httpx
from app.config import get_settings

COINGECKO_MAP = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "BNB": "binancecoin",
    "XRP": "ripple",
    "DOGE": "dogecoin",
    "ADA": "cardano",
    "AVAX": "avalanche-2",
    "LINK": "chainlink",
    "SUI": "sui",
    "TON": "the-open-network",
}


async def fetch_macro_snapshot() -> dict:
    settings = get_settings()
    if not settings.fred_api_key:
        return {"status": "skipped (no FRED_API_KEY)"}

    series = {"fed_funds_rate": "DFF", "cpi_index": "CPIAUCSL"}
    out = {}
    async with httpx.AsyncClient(timeout=10.0) as client:
        for label, series_id in series.items():
            try:
                resp = await client.get(
                    "https://api.stlouisfed.org/fred/series/observations",
                    params={
                        "series_id": series_id,
                        "api_key": settings.fred_api_key,
                        "file_type": "json",
                        "sort_order": "desc",
                        "limit": 1,
                    },
                )
                obs = resp.json().get("observations", [])
                if obs:
                    out[label] = {"date": obs[0]["date"], "value": obs[0]["value"]}
            except Exception:
                continue
    return out


async def fetch_fundamental_snapshot(symbol: str) -> dict:
    base = symbol.split("/")[0].upper()
    coin_id = COINGECKO_MAP.get(base)
    if not coin_id:
        return {}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                "https://api.coingecko.com/api/v3/coins/markets",
                params={"vs_currency": "usd", "ids": coin_id},
            )
            data = resp.json()
            if isinstance(data, list) and data:
                d = data[0]
                return {
                    "market_cap_usd": d.get("market_cap"),
                    "market_cap_rank": d.get("market_cap_rank"),
                    "ath_change_pct": d.get("ath_change_percentage"),
                    "price_change_24h_pct": d.get("price_change_percentage_24h"),
                }
    except Exception:
        return {}
    return {}
