"""M6 逐句税号归类证据核验与温度校准 OOD 拒答契约定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class GroundingDecisionStatus(str, Enum):
    GROUNDED_ANSWER = "GROUNDED_ANSWER"
    ABSTAIN_OOD = "ABSTAIN_OOD"
    ABSTAIN_INSUFFICIENT_EVIDENCE = "ABSTAIN_INSUFFICIENT_EVIDENCE"
    ABSTAIN_UNAUTHORIZED_OR_UNAVAILABLE = "ABSTAIN_UNAUTHORIZED_OR_UNAVAILABLE"


@dataclass(frozen=True)
class DraftClaimSentence:
    """待核验的单句归类陈述与所引用的裁定编号/税号。"""

    sentence: str
    cited_ruling_id: str
    cited_hs_code: str
    quote_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class VerifiedSentenceQuote:
    """逐句核验结果：包含通过状态、原文保形偏移区间与拦截原因。"""

    sentence: str
    cited_ruling_id: str
    cited_hs_code: str
    verified: bool
    verdict_code: str
    span_start: int
    span_end: int
    quote_excerpt: str
    ruling_status_at_query: str
    port_scope: str
    active_successor_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CalibrationDiagnostics:
    """温度校准与置信度诊断指标。"""

    temperature: float
    ece: float
    brier_score: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": round(self.temperature, 4),
            "ece": round(self.ece, 6),
            "brier_score": round(self.brier_score, 6),
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True)
class GroundingVerificationResult:
    """完整的逐句证据核验与温度校准拒答判定输出。"""

    decision_status: GroundingDecisionStatus
    resolved_hs_code: str | None
    primary_ruling_id: str | None
    raw_logit: float
    calibrated_confidence: float
    temperature: float
    abstention_reason: str | None
    verified_sentences: tuple[VerifiedSentenceQuote, ...] = field(default_factory=tuple)
    blocked_sentences: tuple[VerifiedSentenceQuote, ...] = field(default_factory=tuple)
    abolished_citations_blocked: int = 0
    unauthorized_citations_blocked: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_status": self.decision_status.value,
            "resolved_hs_code": self.resolved_hs_code,
            "primary_ruling_id": self.primary_ruling_id,
            "raw_logit": round(self.raw_logit, 4),
            "calibrated_confidence": round(self.calibrated_confidence, 4),
            "temperature": round(self.temperature, 4),
            "abstention_reason": self.abstention_reason,
            "verified_sentences": [s.to_dict() for s in self.verified_sentences],
            "blocked_sentences": [s.to_dict() for s in self.blocked_sentences],
            "abolished_citations_blocked": self.abolished_citations_blocked,
            "unauthorized_citations_blocked": self.unauthorized_citations_blocked,
        }
