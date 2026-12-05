"""口岸关区 ACL SQLite WAL 仓储与半开授权窗口 [valid_from, valid_until) 判定器。"""

from __future__ import annotations

import json
from typing import Sequence

from tariff_rag_engine.core.ruling_wal_db import (
    RulingWalDatabase,
    compute_canonical_digest,
    parse_iso_utc,
    utc_now_iso,
)
from tariff_rag_engine.port_scope_acl_gate.contracts import (
    AclDecision,
    BrokerPrincipal,
    InvalidGrantWindowError,
    PortAclGrant,
    RulingScopeDescriptor,
)


def is_timestamp_in_half_open_window(query_ts: str, valid_from: str, valid_until: str) -> tuple[bool, str]:
    """按左闭右开 [valid_from, valid_until) 语义判定查询时点归属。

    返回 (是否命中, 边界状态码):
    - query_dt < start_dt  -> (False, "NOT_YET_EFFECTIVE")
    - query_dt == end_dt   -> (False, "EXPIRED_AT_RIGHT_BOUNDARY")
    - query_dt > end_dt    -> (False, "EXPIRED_AFTER_WINDOW")
    - start_dt <= query_dt < end_dt -> (True, "ACTIVE_IN_HALF_OPEN_WINDOW")
    """
    start_dt = parse_iso_utc(valid_from)
    end_dt = parse_iso_utc(valid_until)
    if start_dt >= end_dt:
        raise InvalidGrantWindowError(
            f"half-open window requires valid_from < valid_until, got [{valid_from}, {valid_until})"
        )
    query_dt = parse_iso_utc(query_ts)
    if query_dt < start_dt:
        return (False, "NOT_YET_EFFECTIVE")
    if query_dt == end_dt:
        return (False, "EXPIRED_AT_RIGHT_BOUNDARY")
    if query_dt > end_dt:
        return (False, "EXPIRED_AFTER_WINDOW")
    return (True, "ACTIVE_IN_HALF_OPEN_WINDOW")


class CustomsAclRepository:
    """基于 SQLite WAL 的口岸权限授权表读写与权限指纹计算器。"""

    def __init__(self, db: RulingWalDatabase) -> None:
        self._db = db

    def upsert_grant(self, grant: PortAclGrant) -> PortAclGrant:
        start_dt = parse_iso_utc(grant.valid_from)
        end_dt = parse_iso_utc(grant.valid_until)
        if start_dt >= end_dt:
            raise InvalidGrantWindowError(
                f"grant {grant.grant_id} has invalid half-open window [{grant.valid_from}, {grant.valid_until})"
            )
        now_iso = utc_now_iso()
        scopes_json = json.dumps(sorted(set(grant.allowed_scopes)), ensure_ascii=False)
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT revision FROM port_acl_grants WHERE grant_id = ?",
                (grant.grant_id,),
            ).fetchone()
            next_rev = (int(existing["revision"]) + 1) if existing else max(1, grant.revision)
            conn.execute(
                """
                INSERT INTO port_acl_grants (
                    grant_id, broker_firm_id, customs_district, allowed_scopes_json,
                    valid_from, valid_until, role, revoked, revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(grant_id) DO UPDATE SET
                    broker_firm_id = excluded.broker_firm_id,
                    customs_district = excluded.customs_district,
                    allowed_scopes_json = excluded.allowed_scopes_json,
                    valid_from = excluded.valid_from,
                    valid_until = excluded.valid_until,
                    role = excluded.role,
                    revoked = excluded.revoked,
                    revision = excluded.revision,
                    updated_at = excluded.updated_at
                """,
                (
                    grant.grant_id,
                    grant.broker_firm_id,
                    grant.customs_district,
                    scopes_json,
                    grant.valid_from,
                    grant.valid_until,
                    grant.role,
                    1 if grant.revoked else 0,
                    next_rev,
                    now_iso,
                ),
            )
        return PortAclGrant(
            grant_id=grant.grant_id,
            broker_firm_id=grant.broker_firm_id,
            customs_district=grant.customs_district,
            allowed_scopes=tuple(sorted(set(grant.allowed_scopes))),
            valid_from=grant.valid_from,
            valid_until=grant.valid_until,
            role=grant.role,
            revoked=grant.revoked,
            revision=next_rev,
        )

    def revoke_grant(self, grant_id: str) -> bool:
        now_iso = utc_now_iso()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE port_acl_grants
                SET revoked = 1, revision = revision + 1, updated_at = ?
                WHERE grant_id = ?
                """,
                (now_iso, grant_id),
            )
            return cursor.rowcount > 0

    def list_grants_for_principal(self, principal: BrokerPrincipal) -> list[PortAclGrant]:
        with self._db.read_only() as conn:
            rows = conn.execute(
                """
                SELECT grant_id, broker_firm_id, customs_district, allowed_scopes_json,
                       valid_from, valid_until, role, revoked, revision
                FROM port_acl_grants
                WHERE broker_firm_id = ? AND customs_district = ?
                ORDER BY grant_id ASC
                """,
                (principal.broker_firm_id, principal.customs_district),
            ).fetchall()
        return [self._row_to_grant(row) for row in rows]

    def list_all_grants(self) -> list[PortAclGrant]:
        with self._db.read_only() as conn:
            rows = conn.execute(
                """
                SELECT grant_id, broker_firm_id, customs_district, allowed_scopes_json,
                       valid_from, valid_until, role, revoked, revision
                FROM port_acl_grants
                ORDER BY grant_id ASC
                """
            ).fetchall()
        return [self._row_to_grant(row) for row in rows]

    def compute_acl_epoch_digest(self) -> str:
        grants = self.list_all_grants()
        snapshot = [
            {
                "grant_id": g.grant_id,
                "broker_firm_id": g.broker_firm_id,
                "customs_district": g.customs_district,
                "allowed_scopes": list(g.allowed_scopes),
                "valid_from": g.valid_from,
                "valid_until": g.valid_until,
                "revoked": g.revoked,
                "revision": g.revision,
            }
            for g in grants
        ]
        return compute_canonical_digest(snapshot)[:24]

    @staticmethod
    def _row_to_grant(row) -> PortAclGrant:
        return PortAclGrant(
            grant_id=str(row["grant_id"]),
            broker_firm_id=str(row["broker_firm_id"]),
            customs_district=str(row["customs_district"]),
            allowed_scopes=tuple(json.loads(row["allowed_scopes_json"])),
            valid_from=str(row["valid_from"]),
            valid_until=str(row["valid_until"]),
            role=str(row["role"]),
            revoked=bool(row["revoked"]),
            revision=int(row["revision"]),
        )


def evaluate_ruling_access(
    principal: BrokerPrincipal,
    active_grants: Sequence[PortAclGrant],
    descriptor: RulingScopeDescriptor,
    boundary_deny_reason: str | None = None,
) -> AclDecision:
    """依据生效授权集对单条预裁定执行默认拒绝的权限判定。"""
    if not active_grants:
        return AclDecision(
            ruling_id=descriptor.ruling_id,
            allowed=False,
            reason_code=boundary_deny_reason or "NO_ACTIVE_PORT_GRANT",
            port_scope=descriptor.port_scope,
            matched_grant_ids=(),
        )
    matching_grants = [
        g.grant_id for g in active_grants if descriptor.port_scope in g.allowed_scopes
    ]
    if not matching_grants:
        return AclDecision(
            ruling_id=descriptor.ruling_id,
            allowed=False,
            reason_code="CROSS_PORT_SCOPE_DENIED",
            port_scope=descriptor.port_scope,
            matched_grant_ids=(),
        )
    if descriptor.port_scope != "GLOBAL" and descriptor.allowed_broker_firms:
        if principal.broker_firm_id not in descriptor.allowed_broker_firms:
            return AclDecision(
                ruling_id=descriptor.ruling_id,
                allowed=False,
                reason_code="BROKER_FIRM_NOT_AUTHORIZED",
                port_scope=descriptor.port_scope,
                matched_grant_ids=(),
            )
    return AclDecision(
        ruling_id=descriptor.ruling_id,
        allowed=True,
        reason_code="AUTHORIZED_PORT_SCOPE",
        port_scope=descriptor.port_scope,
        matched_grant_ids=tuple(matching_grants),
    )
