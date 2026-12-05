"""M3 口岸关区权限前置裁剪与半开授权窗口契约定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tariff_rag_engine.core.receipts import SubmissionReceipt


class InvalidGrantWindowError(ValueError):
    """授权半开区间 [valid_from, valid_until) 非法或逆序。"""


class RevokedGrantReRegistrationError(ValueError):
    """已撤回授权不得通过普通登记静默恢复，必须显式调用 restore_grant。"""

    def __init__(self, grant_id: str, sealed_revision: int) -> None:
        self.grant_id = grant_id
        self.sealed_revision = sealed_revision
        super().__init__(
            f"grant {grant_id} was revoked at revision {sealed_revision} and cannot be silently re-activated "
            "by re-registration; use explicit restore_grant"
        )


class StaleAclRevisionError(RuntimeError):
    """授权记录 revision 不匹配（同一编号两笔改权并发时旧版本被拦下）。"""

    def __init__(self, grant_id: str, expected_revision: int, actual_revision: int) -> None:
        self.grant_id = grant_id
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            f"acl revision conflict on {grant_id}: expected revision {expected_revision}, actual {actual_revision}"
        )


class GrantNotFoundError(KeyError):
    """目标授权记录不存在。"""


@dataclass(frozen=True)
class BrokerPrincipal:
    """发起归类咨询的报关行与申报关区主体。"""

    broker_firm_id: str
    customs_district: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PortAclGrant:
    """持久化在 SQLite WAL 中的口岸关区与报关行半开有效期授权记录。"""

    grant_id: str
    broker_firm_id: str
    customs_district: str
    allowed_scopes: tuple[str, ...]
    valid_from: str
    valid_until: str
    role: str = "DECLARANT"
    revoked: bool = False
    revision: int = 1

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["allowed_scopes"] = list(self.allowed_scopes)
        return payload


@dataclass(frozen=True)
class RulingScopeDescriptor:
    """供权限前置门禁评估的预裁定口岸归属元数据。"""

    ruling_id: str
    port_scope: str
    allowed_broker_firms: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class AclDecision:
    """单条预裁定针对指定报关主体在查询时点的权限判定。"""

    ruling_id: str
    allowed: bool
    reason_code: str
    port_scope: str
    matched_grant_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["matched_grant_ids"] = list(self.matched_grant_ids)
        return payload


@dataclass(frozen=True)
class GrantSubmissionResult:
    """口岸授权登记/改版/撤回/复权提交结果与受理回执。"""

    grant: PortAclGrant | None
    receipt: "SubmissionReceipt"

    def to_dict(self) -> dict[str, Any]:
        return {
            "grant": self.grant.to_dict() if self.grant else None,
            "receipt": self.receipt.to_dict(),
        }


@dataclass(frozen=True)
class AclPruningSummary:
    """检索前置口岸权限裁剪汇总结果与权限版本指纹。"""

    principal: BrokerPrincipal
    query_ts: str
    acl_epoch_digest: str
    active_grant_ids: tuple[str, ...]
    effective_scopes: tuple[str, ...]
    authorized_ruling_ids: tuple[str, ...]
    pruned_ruling_ids: tuple[str, ...]
    decisions: tuple[AclDecision, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "principal": self.principal.to_dict(),
            "query_ts": self.query_ts,
            "acl_epoch_digest": self.acl_epoch_digest,
            "active_grant_ids": list(self.active_grant_ids),
            "effective_scopes": list(self.effective_scopes),
            "authorized_ruling_ids": list(self.authorized_ruling_ids),
            "pruned_ruling_ids": list(self.pruned_ruling_ids),
            "decisions": [d.to_dict() for d in self.decisions],
        }
