"""M3 口岸关区权限前置裁剪与半开授权窗口契约定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


class InvalidGrantWindowError(ValueError):
    """授权半开区间 [valid_from, valid_until) 非法或逆序。"""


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
