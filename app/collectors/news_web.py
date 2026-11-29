import asyncio
import feedparser
import httpx
from app.config import get_settings

DEFAULT_RSS_FEEDS = [
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
]


async def fetch_rss_news(symbol: str, max_items: int = 6) -> list[dict]:
    base_asset = symbol.split("/")[0].upper()
    keywords = {base_asset, "CRYPTO", "FED", "CPI", "FOMC", "SEC", "ETF", "HACK", "EXPLOIT", "DELIST"}
    if base_asset == "BTC":
        keywords.add("BITCOIN")
    elif base_asset == "ETH":
        keywords.add("ETHEREUM")
    elif base_asset == "SOL":
        keywords.add("SOLANA")

    items: list[dict] = []
    async with httpx.AsyncClient(timeout=10.0) as client:
        for url in DEFAULT_RSS_FEEDS:
            try:
                resp = await client.get(url)
                parsed = await asyncio.to_thread(feedparser.parse, resp.text)
                for entry in parsed.entries[:20]:
                    title = entry.get("title", "")
                    if any(k in title.upper() for k in keywords):
                        items.append(
                            {
                                "title": title,
                                "published": entry.get("published", ""),
                                "link": entry.get("link", ""),
                            }
                        )
            except Exception:
                continue
    return items[:max_items]


async def fetch_web_context(symbol: str) -> list[dict]:
    settings = get_settings()
    if not settings.tavily_api_key:
        return []
    base_asset = symbol.split("/")[0]
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": settings.tavily_api_key,
                    "query": f"{base_asset} crypto news exploit unlock FOMC catalyst today",
                    "max_results": 3,
                    "search_depth": "basic",
                },
            )
            resp.raise_for_status()
            results = resp.json().get("results", [])
            return [
                {"title": r.get("title", ""), "snippet": (r.get("content") or "")[:300]}
                for r in results
            ]
    except Exception:
        return []
