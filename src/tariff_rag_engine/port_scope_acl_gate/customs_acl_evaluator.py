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
    GrantNotFoundError,
    InvalidGrantWindowError,
    PortAclGrant,
    RevokedGrantReRegistrationError,
    RulingScopeDescriptor,
    StaleAclRevisionError,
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

    @staticmethod
    def _validate_window(grant: PortAclGrant) -> None:
        start_dt = parse_iso_utc(grant.valid_from)
        end_dt = parse_iso_utc(grant.valid_until)
        if start_dt >= end_dt:
            raise InvalidGrantWindowError(
                f"grant {grant.grant_id} has invalid half-open window [{grant.valid_from}, {grant.valid_until})"
            )

    @staticmethod
    def _fetch_locked(conn, grant_id: str) -> PortAclGrant | None:
        row = conn.execute(
            """
            SELECT grant_id, broker_firm_id, customs_district, allowed_scopes_json,
                   valid_from, valid_until, role, revoked, revision
            FROM port_acl_grants
            WHERE grant_id = ?
            """,
            (grant_id,),
        ).fetchone()
        return CustomsAclRepository._row_to_grant(row) if row else None

    def _append_history_locked(
        self,
        conn,
        grant: PortAclGrant,
        event_type: str,
        *,
        prior: PortAclGrant | None,
        now_iso: str,
    ) -> None:
        prior_json = json.dumps(prior.to_dict(), ensure_ascii=False, sort_keys=True) if prior else None
        snapshot_json = json.dumps(grant.to_dict(), ensure_ascii=False, sort_keys=True)
        conn.execute(
            """
            INSERT INTO port_acl_grant_history (
                grant_id, revision, event_type, prior_snapshot_json, snapshot_json, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (grant.grant_id, grant.revision, event_type, prior_json, snapshot_json, now_iso),
        )

    @staticmethod
    def _write_locked(conn, grant: PortAclGrant, now_iso: str) -> None:
        scopes_json = json.dumps(sorted(set(grant.allowed_scopes)), ensure_ascii=False)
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
                grant.revision,
                now_iso,
            ),
        )

    def upsert_grant(
        self,
        grant: PortAclGrant,
        *,
        expected_revision: int | None = None,
    ) -> tuple[PortAclGrant, str]:
        """登记或改版授权。

        受理口径：
        - 全新编号：直接登记，记 ``REGISTERED``。
        - 已撤回（``revoked=1``）的编号：普通登记一律拒收 ``RevokedGrantReRegistrationError``，
          必须显式 ``restore_grant``，杜绝"撤回的授权再登记悄悄恢复"。
        - 已有记录改版：若提供 ``expected_revision`` 则严格比对（旧版本并发提交被拦下），
          否则接受为受控改版；``revoked`` 字段不得在改版中翻转。
        - 每次变更追加 ``port_acl_grant_history``，历史永不覆盖。

        返回 ``(最终授权, 事件类型)``。
        """
        self._validate_window(grant)
        now_iso = utc_now_iso()
        with self._db.transaction() as conn:
            existing = self._fetch_locked(conn, grant.grant_id)
            if existing is None:
                stored = PortAclGrant(
                    grant_id=grant.grant_id,
                    broker_firm_id=grant.broker_firm_id,
                    customs_district=grant.customs_district,
                    allowed_scopes=tuple(sorted(set(grant.allowed_scopes))),
                    valid_from=grant.valid_from,
                    valid_until=grant.valid_until,
                    role=grant.role,
                    revoked=False,
                    revision=max(1, grant.revision),
                )
                self._write_locked(conn, stored, now_iso)
                self._append_history_locked(conn, stored, "REGISTERED", prior=None, now_iso=now_iso)
                return stored, "REGISTERED"

            if existing.revoked:
                if grant.revoked:
                    return existing, "IDEMPOTENT_NOOP"
                raise RevokedGrantReRegistrationError(existing.grant_id, existing.revision)
            if grant.revoked:
                raise ValueError(
                    "cannot flip revoked flag via register_grant; use revoke_grant/restore_grant"
                )

            desired = (
                grant.broker_firm_id,
                grant.customs_district,
                tuple(sorted(set(grant.allowed_scopes))),
                grant.valid_from,
                grant.valid_until,
                grant.role,
            )
            current = (
                existing.broker_firm_id,
                existing.customs_district,
                tuple(sorted(set(existing.allowed_scopes))),
                existing.valid_from,
                existing.valid_until,
                existing.role,
            )
            if desired == current and expected_revision is None:
                return existing, "IDEMPOTENT_NOOP"

            if expected_revision is not None and expected_revision != existing.revision:
                raise StaleAclRevisionError(grant.grant_id, expected_revision, existing.revision)

            updated = PortAclGrant(
                grant_id=grant.grant_id,
                broker_firm_id=grant.broker_firm_id,
                customs_district=grant.customs_district,
                allowed_scopes=tuple(sorted(set(grant.allowed_scopes))),
                valid_from=grant.valid_from,
                valid_until=grant.valid_until,
                role=grant.role,
                revoked=False,
                revision=existing.revision + 1,
            )
            self._write_locked(conn, updated, now_iso)
            self._append_history_locked(conn, updated, "REVISED", prior=existing, now_iso=now_iso)
            return updated, "REVISED"

    def revoke_grant(self, grant_id: str, *, expected_revision: int | None = None) -> bool:
        now_iso = utc_now_iso()
        with self._db.transaction() as conn:
            existing = self._fetch_locked(conn, grant_id)
            if existing is None:
                return False
            if existing.revoked:
                return False
            if expected_revision is not None and expected_revision != existing.revision:
                raise StaleAclRevisionError(grant_id, expected_revision, existing.revision)
            revoked = PortAclGrant(
                grant_id=existing.grant_id,
                broker_firm_id=existing.broker_firm_id,
                customs_district=existing.customs_district,
                allowed_scopes=existing.allowed_scopes,
                valid_from=existing.valid_from,
                valid_until=existing.valid_until,
                role=existing.role,
                revoked=True,
                revision=existing.revision + 1,
            )
            self._write_locked(conn, revoked, now_iso)
            self._append_history_locked(conn, revoked, "REVOKED", prior=existing, now_iso=now_iso)
            return True

    def restore_grant(
        self,
        grant_id: str,
        *,
        expected_revision: int | None = None,
    ) -> PortAclGrant:
        """显式恢复已撤回授权（唯一允许 revoked 1 -> 0 的路径），历史保留。"""
        now_iso = utc_now_iso()
        with self._db.transaction() as conn:
            existing = self._fetch_locked(conn, grant_id)
            if existing is None:
                raise GrantNotFoundError(grant_id)
            if not existing.revoked:
                raise ValueError(f"grant {grant_id} is not revoked; restore is a no-op transition")
            if expected_revision is not None and expected_revision != existing.revision:
                raise StaleAclRevisionError(grant_id, expected_revision, existing.revision)
            restored = PortAclGrant(
                grant_id=existing.grant_id,
                broker_firm_id=existing.broker_firm_id,
                customs_district=existing.customs_district,
                allowed_scopes=existing.allowed_scopes,
                valid_from=existing.valid_from,
                valid_until=existing.valid_until,
                role=existing.role,
                revoked=False,
                revision=existing.revision + 1,
            )
            self._write_locked(conn, restored, now_iso)
            self._append_history_locked(conn, restored, "RESTORED", prior=existing, now_iso=now_iso)
            return restored

    def list_grant_history(self, grant_id: str) -> list[dict[str, Any]]:
        with self._db.read_only() as conn:
            rows = conn.execute(
                """
                SELECT history_id, grant_id, revision, event_type, snapshot_json, recorded_at
                FROM port_acl_grant_history
                WHERE grant_id = ?
                ORDER BY history_id ASC
                """,
                (grant_id,),
            ).fetchall()
        return [
            {
                "history_id": int(r["history_id"]),
                "grant_id": str(r["grant_id"]),
                "revision": int(r["revision"]),
                "event_type": str(r["event_type"]),
                "recorded_at": str(r["recorded_at"]),
                "snapshot": json.loads(r["snapshot_json"]),
            }
            for r in rows
        ]

    def get_grant(self, grant_id: str) -> PortAclGrant | None:
        with self._db.read_only() as conn:
            return self._fetch_locked(conn, grant_id)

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
