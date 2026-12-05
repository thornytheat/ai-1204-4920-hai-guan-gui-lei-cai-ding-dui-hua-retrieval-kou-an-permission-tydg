"""登记/废止/恢复/授权改版等受理回执的统一契约。

每条提交（无论受理成功、幂等跳过还是拒收）都必须携带一份回执，明确：

1. 受理结果（``accepted`` / ``outcome``）；
2. 该编号的最终版本号（``final_version``）；
3. 以受理时点为探针，后续咨询能否检索到有效裁定/有效授权
   （``retrievable`` / ``retrieval_verdict``）；
4. 历史版本与废止记录是否仍被保留（``history_preserved``）。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any


def new_receipt_id() -> str:
    """生成一次性受理回执编号。"""
    return f"RCT-{uuid.uuid4().hex[:12].upper()}"


@dataclass(frozen=True)
class SubmissionReceipt:
    """单次登记/版本变更/废止/恢复/撤权提交的结构化受理回执。"""

    receipt_id: str
    operation: str
    target_id: str
    accepted: bool
    outcome: str
    final_version: int | None
    checked_at: str
    retrievable: bool
    retrieval_verdict: str
    active_successor_id: str | None = None
    chain_version_digest: str | None = None
    acl_epoch_digest: str | None = None
    history_preserved: bool = True
    rejection_code: str | None = None
    detail: str | None = None
    lifecycle_ignored_fields: tuple[str, ...] = field(default_factory=tuple)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "operation": self.operation,
            "target_id": self.target_id,
            "accepted": self.accepted,
            "outcome": self.outcome,
            "final_version": self.final_version,
            "checked_at": self.checked_at,
            "retrievable": self.retrievable,
            "retrieval_verdict": self.retrieval_verdict,
            "active_successor_id": self.active_successor_id,
            "chain_version_digest": self.chain_version_digest,
            "acl_epoch_digest": self.acl_epoch_digest,
            "history_preserved": self.history_preserved,
            "rejection_code": self.rejection_code,
            "detail": self.detail,
            "lifecycle_ignored_fields": list(self.lifecycle_ignored_fields),
            "metadata": dict(self.metadata),
        }
