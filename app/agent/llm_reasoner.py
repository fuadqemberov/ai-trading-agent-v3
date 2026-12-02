import json
import re
import httpx
from app.agent.schemas import AIVetoDecision
from app.config import get_settings

SYSTEM_PROMPT = """You are a strict Chief Risk Officer & Quantitative Trade Veto Agent for USDT-M Perpetual Futures.
A deterministic multi-timeframe quantitative engine has ALREADY found a high-probability technical setup (LONG or SHORT) with ATR-based Stop-Loss and Take-Profit.
Your job is NOT to invent a trade — your job is to AUDIT the setup against news, macro events, funding rate, BTC regime, and market structure, then either APPROVE or VETO it.

Return ONLY valid JSON matching this exact schema (no markdown fences, no extra text):
{
  "verdict": "APPROVE" | "VETO",
  "conviction": 0.0 to 1.0,
  "risk_multiplier": 0.5 to 1.0,
  "red_flags": ["short flag 1", ...],
  "reasoning": "concise factual audit (max 3 sentences)"
}

VETO immediately if:
- Breaking news shows a hack, exploit, delisting, SEC lawsuit, or severe unexpected catalyst against the trade direction.
- Major imminent macro shock (FOMC/CPI release risk) conflicts with the setup.
- Funding rate, 24h blow-off pump (>20%), or contradictory indicators reveal a liquidity trap / fakeout.
If the setup is clean and news/macro/BTC context support it, return APPROVE with conviction >= 0.70.
Use risk_multiplier (0.5 to 1.0) to scale size down slightly when minor caution exists.
"""


def _parse_json_verdict(raw_text: str) -> AIVetoDecision:
    cleaned = raw_text.strip()
    match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if not match:
        raise ValueError(f"LLM did not return JSON: {cleaned[:200]}")
    data = json.loads(match.group(0))
    return AIVetoDecision.model_validate(data)


async def audit_setup_with_ai(context: dict) -> AIVetoDecision:
    settings = get_settings()
    if not settings.ai_enabled:
        # Quant-only mode (AI_VETO_MODE=off, or auto without an API key). Explicit and logged,
        # instead of silently vetoing every trade because the LLM is unreachable.
        return AIVetoDecision(
            verdict="APPROVE",
            conviction=1.0,
            risk_multiplier=1.0,
            red_flags=["ai_disabled"],
            reasoning="AI veto disabled: trade approved by the deterministic quant engine and risk rules only.",
        )
    user_prompt = f"Audit this proposed Futures setup:\n{json.dumps(context, ensure_ascii=False, indent=2)}"

    try:
        if settings.llm_provider == "gemini":
            text = await _call_gemini(settings.gemini_api_key, settings.llm_model, user_prompt)
        elif settings.llm_provider == "openai":
            text = await _call_openai(settings.openai_api_key, settings.llm_model, user_prompt)
        elif settings.llm_provider == "anthropic":
            text = await _call_anthropic(settings.anthropic_api_key, settings.llm_model, user_prompt)
        else:
            raise ValueError(f"Unsupported LLM_PROVIDER: {settings.llm_provider}")
        return _parse_json_verdict(text)
    except Exception as exc:
        return AIVetoDecision(
            verdict="VETO",
            conviction=0.0,
            risk_multiplier=0.5,
            red_flags=["llm_unavailable"],
            reasoning=f"Fail-safe VETO due to LLM error: {exc}",
        )


async def _call_gemini(api_key: str, model: str, user_prompt: str) -> str:
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(url, params={"key": api_key}, json=payload)
        resp.raise_for_status()
        data = resp.json()
        return data["candidates"][0]["content"]["parts"][0]["text"]


async def _call_openai(api_key: str, model: str, user_prompt: str) -> str:
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured")
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": model,
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
            },
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]


async def _call_anthropic(api_key: str, model: str, user_prompt: str) -> str:
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY is not configured")
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": model,
                "max_tokens": 512,
                "temperature": 0.1,
                "system": SYSTEM_PROMPT,
                "messages": [{"role": "user", "content": user_prompt}],
            },
        )
        resp.raise_for_status()
        return resp.json()["content"][0]["text"]
