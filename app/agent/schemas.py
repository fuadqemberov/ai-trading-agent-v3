from typing import Literal
from pydantic import BaseModel, Field, field_validator


class AIVetoDecision(BaseModel):
    """
    v3 AI Role: Risk, News & Context Veto Filter (NOT blind price predictor).
    The Quant Engine proposes a concrete LONG/SHORT setup; the AI approves or vetoes it.
    """
    verdict: Literal["APPROVE", "VETO"]
    conviction: float = Field(ge=0.0, le=1.0)
    risk_multiplier: float = Field(default=1.0, ge=0.5, le=1.0)
    red_flags: list[str] = Field(default_factory=list)
    reasoning: str = Field(min_length=5, max_length=1000)

    @field_validator("verdict", mode="before")
    @classmethod
    def normalize_verdict(cls, v: str) -> str:
        if isinstance(v, str):
            upper = v.strip().upper()
            if upper in ("APPROVE", "APPROVED", "YES", "PASS"):
                return "APPROVE"
            # Anything else (HOLD, REJECT, or a direction word such as SELL on a LONG audit) is a veto.
            return "VETO"
        return v
