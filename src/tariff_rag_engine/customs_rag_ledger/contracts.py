"""M7 归类答复单落盘、零泄漏校验与原子导出契约定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


class LedgerLeakageViolationError(RuntimeError):
    """归类答复单终审时检测到废止裁定或越权口岸裁定泄漏。"""


@dataclass(frozen=True)
class ConsultationRequest:
    """报关员多轮归类咨询端到端请求契约。"""

    session_id: str
    broker_firm_id: str
    customs_district: str
    query_ts: str
    turns: tuple[dict[str, Any], ...]
    top_k: int = 5
    lexical_scale: float = 1.0
    semantic_scale: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["turns"] = list(self.turns)
        return payload


@dataclass(frozen=True)
class TariffReplySlip:
    """绑定口岸权限指纹、废止链版本指纹与逐句证据签名的归类答复单。"""

    reply_id: str
    session_id: str
    broker_firm_id: str
    customs_district: str
    query_ts: str
    rewritten_query: str
    active_slots: dict[str, str]
    decision_status: str
    resolved_hs_code: str | None
    primary_ruling_id: str | None
    calibrated_confidence: float
    abstention_reason: str | None
    acl_epoch_digest: str
    chain_version_digest: str
    cache_hit: bool
    eligible_candidate_count: int
    pruned_by_abolish_count: int
    pruned_by_acl_count: int
    zero_abolished_leakage: bool
    zero_unauthorized_leakage: bool
    verified_citations: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    blocked_citations: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    reply_signature: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply_id": self.reply_id,
            "session_id": self.session_id,
            "broker_firm_id": self.broker_firm_id,
            "customs_district": self.customs_district,
            "query_ts": self.query_ts,
            "rewritten_query": self.rewritten_query,
            "active_slots": dict(self.active_slots),
            "decision_status": self.decision_status,
            "resolved_hs_code": self.resolved_hs_code,
            "primary_ruling_id": self.primary_ruling_id,
            "calibrated_confidence": round(self.calibrated_confidence, 4),
            "abstention_reason": self.abstention_reason,
            "acl_epoch_digest": self.acl_epoch_digest,
            "chain_version_digest": self.chain_version_digest,
            "cache_hit": self.cache_hit,
            "eligible_candidate_count": self.eligible_candidate_count,
            "pruned_by_abolish_count": self.pruned_by_abolish_count,
            "pruned_by_acl_count": self.pruned_by_acl_count,
            "zero_abolished_leakage": self.zero_abolished_leakage,
            "zero_unauthorized_leakage": self.zero_unauthorized_leakage,
            "verified_citations": list(self.verified_citations),
            "blocked_citations": list(self.blocked_citations),
            "reply_signature": self.reply_signature,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class LedgerExportSummary:
    """原子 JSON 导出归类答复台账的汇总凭证。"""

    export_path: str
    record_count: int
    bundle_digest: str
    exported_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
