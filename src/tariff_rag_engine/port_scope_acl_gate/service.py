"""M3 口岸关区与报关行权限前置裁剪服务门面。"""

from __future__ import annotations

from typing import Any, Sequence

from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase
from tariff_rag_engine.port_scope_acl_gate.contracts import (
    AclDecision,
    AclPruningSummary,
    BrokerPrincipal,
    PortAclGrant,
    RulingScopeDescriptor,
)
from tariff_rag_engine.port_scope_acl_gate.customs_acl_evaluator import (
    CustomsAclRepository,
    evaluate_ruling_access,
    is_timestamp_in_half_open_window,
)


class PortScopeAclGateService:
    """持久化口岸权限授权表并在检索前按半开区间裁剪无权裁定。"""

    def __init__(self, db: RulingWalDatabase) -> None:
        self._repo = CustomsAclRepository(db)

    def register_grant(self, grant: PortAclGrant | dict[str, Any]) -> PortAclGrant:
        """注册或更新单条口岸报关行授权（强校验 [valid_from, valid_until)）。"""
        coerced = self._coerce_grant(grant)
        return self._repo.upsert_grant(coerced)

    def bulk_register_grants(self, grants: Sequence[PortAclGrant | dict[str, Any]]) -> list[PortAclGrant]:
        """批量导入口岸权限授权记录。"""
        return [self.register_grant(item) for item in grants]

    def revoke_grant(self, grant_id: str) -> bool:
        """吊销指定授权并递增版本号以触发下游检索缓存失效。"""
        return self._repo.revoke_grant(grant_id)

    def list_grants(self) -> list[PortAclGrant]:
        """列出全部持久化口岸权限授权。"""
        return self._repo.list_all_grants()

    def current_acl_epoch_digest(self) -> str:
        """返回当前 SQLite WAL 权限表的规范化摘要指纹。"""
        return self._repo.compute_acl_epoch_digest()

    def resolve_active_grants(
        self,
        principal: BrokerPrincipal,
        query_ts: str,
    ) -> tuple[list[PortAclGrant], str | None]:
        """按半开区间 [valid_from, valid_until) 筛选主体在查询时点的生效授权。"""
        candidates = self._repo.list_grants_for_principal(principal)
        active: list[PortAclGrant] = []
        last_boundary_reason: str | None = None
        for grant in candidates:
            if grant.revoked:
                last_boundary_reason = "GRANT_REVOKED"
                continue
            in_window, status_code = is_timestamp_in_half_open_window(
                query_ts, grant.valid_from, grant.valid_until
            )
            if in_window:
                active.append(grant)
            else:
                last_boundary_reason = status_code
        return active, last_boundary_reason

    def prune_candidates_before_retrieval(
        self,
        principal: BrokerPrincipal,
        candidates: Sequence[RulingScopeDescriptor],
        query_ts: str,
    ) -> AclPruningSummary:
        """检索前置口岸权限裁剪：在打分之前剔除全部越权与过期窗口裁定。"""
        active_grants, boundary_reason = self.resolve_active_grants(principal, query_ts)
        epoch_digest = self._repo.compute_acl_epoch_digest()

        decisions: list[AclDecision] = []
        authorized: list[str] = []
        pruned: list[str] = []
        effective_scopes: set[str] = set()
        for grant in active_grants:
            effective_scopes.update(grant.allowed_scopes)

        for desc in candidates:
            decision = evaluate_ruling_access(
                principal=principal,
                active_grants=active_grants,
                descriptor=desc,
                boundary_deny_reason=boundary_reason,
            )
            decisions.append(decision)
            if decision.allowed:
                authorized.append(desc.ruling_id)
            else:
                pruned.append(desc.ruling_id)

        return AclPruningSummary(
            principal=principal,
            query_ts=query_ts,
            acl_epoch_digest=epoch_digest,
            active_grant_ids=tuple(g.grant_id for g in active_grants),
            effective_scopes=tuple(sorted(effective_scopes)),
            authorized_ruling_ids=tuple(authorized),
            pruned_ruling_ids=tuple(pruned),
            decisions=tuple(decisions),
        )

    @staticmethod
    def _coerce_grant(raw: PortAclGrant | dict[str, Any]) -> PortAclGrant:
        if isinstance(raw, PortAclGrant):
            return raw
        return PortAclGrant(
            grant_id=str(raw["grant_id"]),
            broker_firm_id=str(raw["broker_firm_id"]),
            customs_district=str(raw["customs_district"]),
            allowed_scopes=tuple(str(s) for s in raw.get("allowed_scopes", ())),
            valid_from=str(raw["valid_from"]),
            valid_until=str(raw["valid_until"]),
            role=str(raw.get("role", "DECLARANT")),
            revoked=bool(raw.get("revoked", False)),
            revision=int(raw.get("revision", 1)),
        )
