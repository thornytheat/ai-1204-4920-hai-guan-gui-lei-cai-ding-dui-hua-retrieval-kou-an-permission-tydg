"""预裁定替代链环检测、半开生效窗重叠拦截、乐观锁写入、历史留存与恢复核心。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from tariff_rag_engine.abolish_chain_resolver.contracts import (
    CustomsRulingRecord,
    EffectiveWindowOverlapError,
    RulingIdentifierConflictError,
    RulingLifecycleStatus,
    RulingNotFoundError,
    RulingRestoreWindowUnrecoverableError,
    RulingStateTransitionError,
    StaleRulingVersionError,
    SupersessionCycleError,
    SupersessionTargetNotFoundError,
)
from tariff_rag_engine.core.ruling_wal_db import (
    RulingWalDatabase,
    compute_canonical_digest,
    parse_iso_utc,
    utc_now_iso,
)


def half_open_intervals_overlap(
    start_a: str,
    end_a: str | None,
    start_b: str,
    end_b: str | None,
) -> bool:
    """判断两个半开生效时间窗 [start, end) 是否重叠（None 表示无上限未来）。

    相邻首尾相接（如 end_a == start_b）返回 False，允许连续首尾衔接替代；
    存在任意严格正交叠区间则返回 True。
    """
    sa: datetime = parse_iso_utc(start_a)
    ea: datetime | None = parse_iso_utc(end_a) if end_a else None
    sb: datetime = parse_iso_utc(start_b)
    eb: datetime | None = parse_iso_utc(end_b) if end_b else None

    if ea is not None and sa >= ea:
        raise ValueError(f"invalid ruling effective interval [{start_a}, {end_a})")
    if eb is not None and sb >= eb:
        raise ValueError(f"invalid ruling effective interval [{start_b}, {end_b})")

    a_before_b_end = True if eb is None else (sa < eb)
    b_before_a_end = True if ea is None else (sb < ea)
    return a_before_b_end and b_before_a_end


def detect_cycle_on_new_edge(
    adjacency: dict[str, set[str]],
    from_id: str,
    to_id: str,
) -> tuple[str, ...] | None:
    """在加入有向边 from_id -> to_id 前进行 DFS 环路探测。"""
    if from_id == to_id:
        return (from_id, to_id)
    visited: set[str] = set()
    path: list[str] = [from_id]

    def dfs(current: str) -> bool:
        path.append(current)
        if current == from_id:
            return True
        visited.add(current)
        for nxt in sorted(adjacency.get(current, ())):
            if nxt == from_id:
                path.append(nxt)
                return True
            if nxt not in visited and dfs(nxt):
                return True
        path.pop()
        return False

    if dfs(to_id):
        return tuple(path)
    return None


def ruling_is_effective_at_timestamp(record: CustomsRulingRecord, query_ts: str) -> tuple[bool, str]:
    """按查询时点判定预裁定是否处于生效态且未被废止。"""
    q_dt = parse_iso_utc(query_ts)
    start_dt = parse_iso_utc(record.effective_from)
    if q_dt < start_dt:
        return (False, "NOT_YET_EFFECTIVE")
    if record.effective_until is not None:
        end_dt = parse_iso_utc(record.effective_until)
        if q_dt >= end_dt:
            return (False, "EFFECTIVE_WINDOW_EXPIRED")
    if record.abolished_at is not None:
        abolish_dt = parse_iso_utc(record.abolished_at)
        if q_dt >= abolish_dt:
            return (False, "ABOLISHED_AT_QUERY_TIME")
    if record.status == RulingLifecycleStatus.ABOLISHED and record.abolished_at is None:
        return (False, "STATUS_ABOLISHED")
    if record.status == RulingLifecycleStatus.SUSPENDED:
        return (False, "STATUS_SUSPENDED")
    return (True, "ACTIVE_EFFECTIVE")


_BUSINESS_FIELDS: tuple[str, ...] = (
    "ruling_family_key",
    "hs_code",
    "title",
    "port_scope",
    "allowed_broker_firms",
    "effective_from",
    "effective_until",
    "status",
    "abolished_at",
    "superseded_by",
    "version",
    "raw_text",
)


def _business_payload(record: CustomsRulingRecord) -> dict[str, Any]:
    payload = record.to_dict()
    return {key: payload[key] for key in _BUSINESS_FIELDS}


def _differing_business_fields(left: CustomsRulingRecord, right: CustomsRulingRecord) -> tuple[str, ...]:
    lp = _business_payload(left)
    rp = _business_payload(right)
    return tuple(key for key in _BUSINESS_FIELDS if lp[key] != rp[key])


class SupersessionWalRepository:
    """SQLite WAL 预裁定生命周期、替代边、全量历史与乐观锁持久化核心。"""

    def __init__(self, db: RulingWalDatabase) -> None:
        self._db = db

    # ------------------------------------------------------------------ 读工具
    def _load_edges_locked(self, conn: sqlite3.Connection) -> dict[str, set[str]]:
        rows = conn.execute(
            "SELECT from_ruling_id, to_ruling_id FROM ruling_supersession_edges"
        ).fetchall()
        adj: dict[str, set[str]] = {}
        for row in rows:
            adj.setdefault(str(row["from_ruling_id"]), set()).add(str(row["to_ruling_id"]))
        return adj

    @staticmethod
    def _fetch_locked(conn: sqlite3.Connection, ruling_id: str) -> CustomsRulingRecord | None:
        row = conn.execute(
            "SELECT * FROM customs_rulings WHERE ruling_id = ?",
            (ruling_id,),
        ).fetchone()
        return SupersessionWalRepository._row_to_record(row) if row else None

    def _assert_target_exists_locked(
        self,
        conn: sqlite3.Connection,
        target_id: str,
        source_id: str,
    ) -> None:
        row = conn.execute(
            "SELECT 1 FROM customs_rulings WHERE ruling_id = ?",
            (target_id,),
        ).fetchone()
        if row is None:
            raise SupersessionTargetNotFoundError(target_id, source_id)

    def _check_family_overlap_locked(
        self,
        conn: sqlite3.Connection,
        record: CustomsRulingRecord,
    ) -> None:
        """校验同家族半开生效窗互斥。

        已废止（``ABOLISHED``）裁定在任何查询时点都不可能生效，故不参与重叠判定；
        这样在废止替代链演进后恢复旧裁定、或登记与历史废止窗同域的新裁定才不会被误拦。
        """
        rows = conn.execute(
            """
            SELECT ruling_id, effective_from, effective_until, status
            FROM customs_rulings
            WHERE ruling_family_key = ? AND ruling_id != ? AND status != ?
            """,
            (record.ruling_family_key, record.ruling_id, RulingLifecycleStatus.ABOLISHED.value),
        ).fetchall()
        for row in rows:
            if half_open_intervals_overlap(
                record.effective_from,
                record.effective_until,
                str(row["effective_from"]),
                row["effective_until"],
            ):
                raise EffectiveWindowOverlapError(
                    family_key=record.ruling_family_key,
                    new_ruling_id=record.ruling_id,
                    conflict_ruling_id=str(row["ruling_id"]),
                )

    def _append_history_locked(
        self,
        conn: sqlite3.Connection,
        record: CustomsRulingRecord,
        event_type: str,
        *,
        prior: CustomsRulingRecord | None = None,
        effective_at: str | None = None,
        successor_ruling_id: str | None = None,
        recorded_at: str | None = None,
    ) -> None:
        prior_json = json.dumps(_business_payload(prior), ensure_ascii=False, sort_keys=True) if prior else None
        snapshot_json = json.dumps(_business_payload(record), ensure_ascii=False, sort_keys=True)
        conn.execute(
            """
            INSERT INTO ruling_version_history (
                ruling_id, version, event_type, effective_at, successor_ruling_id,
                prior_snapshot_json, snapshot_json, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.ruling_id,
                record.version,
                event_type,
                effective_at,
                successor_ruling_id,
                prior_json,
                snapshot_json,
                recorded_at or utc_now_iso(),
            ),
        )

    # ------------------------------------------------------------------ 登记
    def insert_ruling(self, record: CustomsRulingRecord) -> tuple[CustomsRulingRecord, str, tuple[str, ...]]:
        """登记单份预裁定。

        受理口径：
        - 全新编号：校验区间、替代目标存在性、成环与同家族生效窗后写入，记 ``REGISTERED``。
        - 同一编号且业务内容逐字段一致：幂等空操作（``IDEMPOTENT_NOOP``），绝不重置状态/版本。
        - 同一编号但内容不同：拒收 ``RulingIdentifierConflictError``，禁止借"重新登记"覆盖
          已废止/已修订记录的既有生命周期，变更必须走乐观锁修订、显式废止或显式恢复。
        """
        if record.effective_until is not None and parse_iso_utc(record.effective_from) >= parse_iso_utc(
            record.effective_until
        ):
            raise ValueError(f"ruling {record.ruling_id} requires effective_from < effective_until")
        now_iso = utc_now_iso()
        firms_json = json.dumps(list(record.allowed_broker_firms), ensure_ascii=False)
        with self._db.transaction() as conn:
            existing = self._fetch_locked(conn, record.ruling_id)
            if existing is not None:
                differing = _differing_business_fields(existing, record)
                if not differing:
                    return existing, "IDEMPOTENT_NOOP", ()
                raise RulingIdentifierConflictError(record.ruling_id, differing)

            if record.superseded_by:
                self._assert_target_exists_locked(conn, record.superseded_by, record.ruling_id)
                adj = self._load_edges_locked(conn)
                cycle = detect_cycle_on_new_edge(adj, record.ruling_id, record.superseded_by)
                if cycle is not None:
                    raise SupersessionCycleError(cycle)
            self._check_family_overlap_locked(conn, record)
            conn.execute(
                """
                INSERT INTO customs_rulings (
                    ruling_id, ruling_family_key, hs_code, title, port_scope,
                    allowed_broker_firms_json, effective_from, effective_until,
                    status, abolished_at, superseded_by, version, raw_text, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.ruling_id,
                    record.ruling_family_key,
                    record.hs_code,
                    record.title,
                    record.port_scope,
                    firms_json,
                    record.effective_from,
                    record.effective_until,
                    record.status.value,
                    record.abolished_at,
                    record.superseded_by,
                    max(1, record.version),
                    record.raw_text,
                    now_iso,
                ),
            )
            if record.superseded_by:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO ruling_supersession_edges
                        (from_ruling_id, to_ruling_id, recorded_at)
                    VALUES (?, ?, ?)
                    """,
                    (record.ruling_id, record.superseded_by, now_iso),
                )
            self._append_history_locked(conn, record, "REGISTERED", recorded_at=now_iso)
        return record, "REGISTERED", ()

    # ------------------------------------------------------------------ 替代边
    def add_supersession_edge(self, from_ruling_id: str, to_ruling_id: str) -> CustomsRulingRecord:
        """追加替代边：起点与目标必须均已存在，否则整笔拒收；无环后写入并记历史。"""
        now_iso = utc_now_iso()
        with self._db.transaction() as conn:
            source = self._fetch_locked(conn, from_ruling_id)
            if source is None:
                raise RulingNotFoundError(from_ruling_id)
            self._assert_target_exists_locked(conn, to_ruling_id, from_ruling_id)
            adj = self._load_edges_locked(conn)
            cycle = detect_cycle_on_new_edge(adj, from_ruling_id, to_ruling_id)
            if cycle is not None:
                raise SupersessionCycleError(cycle)
            conn.execute(
                """
                INSERT OR IGNORE INTO ruling_supersession_edges
                    (from_ruling_id, to_ruling_id, recorded_at)
                VALUES (?, ?, ?)
                """,
                (from_ruling_id, to_ruling_id, now_iso),
            )
            conn.execute(
                """
                UPDATE customs_rulings
                SET superseded_by = ?, version = version + 1, updated_at = ?
                WHERE ruling_id = ?
                """,
                (to_ruling_id, now_iso, from_ruling_id),
            )
            updated = self._fetch_locked(conn, from_ruling_id)
            assert updated is not None
            self._append_history_locked(
                conn,
                updated,
                "SUPERSEDED_LINK",
                prior=source,
                successor_ruling_id=to_ruling_id,
                recorded_at=now_iso,
            )
        return updated

    # ------------------------------------------------------------------ 乐观锁修订
    def optimistic_update_ruling(
        self,
        ruling_id: str,
        expected_version: int,
        *,
        title: str | None = None,
        hs_code: str | None = None,
        raw_text: str | None = None,
        effective_until: str | None = None,
    ) -> CustomsRulingRecord:
        """基于 expected_version 的乐观锁原子更新，完整保留修订前历史快照。"""
        now_iso = utc_now_iso()
        with self._db.transaction() as conn:
            current = self._fetch_locked(conn, ruling_id)
            if current is None:
                raise RulingNotFoundError(ruling_id)
            if current.version != expected_version:
                raise StaleRulingVersionError(ruling_id, expected_version, current.version)
            if current.status != RulingLifecycleStatus.ACTIVE:
                raise RulingStateTransitionError(ruling_id, current.status, "revise ruling content")
            updated = CustomsRulingRecord(
                ruling_id=current.ruling_id,
                ruling_family_key=current.ruling_family_key,
                hs_code=hs_code if hs_code is not None else current.hs_code,
                title=title if title is not None else current.title,
                port_scope=current.port_scope,
                allowed_broker_firms=current.allowed_broker_firms,
                effective_from=current.effective_from,
                effective_until=effective_until if effective_until is not None else current.effective_until,
                status=current.status,
                abolished_at=current.abolished_at,
                superseded_by=current.superseded_by,
                version=current.version + 1,
                raw_text=raw_text if raw_text is not None else current.raw_text,
            )
            self._check_family_overlap_locked(conn, updated)
            cursor = conn.execute(
                """
                UPDATE customs_rulings
                SET hs_code = ?, title = ?, raw_text = ?, effective_until = ?,
                    version = version + 1, updated_at = ?
                WHERE ruling_id = ? AND version = ?
                """,
                (
                    updated.hs_code,
                    updated.title,
                    updated.raw_text,
                    updated.effective_until,
                    now_iso,
                    ruling_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleRulingVersionError(ruling_id, expected_version, current.version)
            self._append_history_locked(conn, updated, "REVISED", prior=current, recorded_at=now_iso)
        return updated

    # ------------------------------------------------------------------ 废止
    def abolish_ruling_atomic(
        self,
        ruling_id: str,
        expected_version: int,
        abolished_at: str,
        successor: CustomsRulingRecord | None = None,
    ) -> tuple[CustomsRulingRecord, CustomsRulingRecord | None]:
        """在单一 SQLite WAL 事务内原子废止旧裁定并可选写入衔接新裁定。

        受理口径：
        - 乐观锁 ``expected_version`` 不符直接拒收（两笔改权/废止并发时旧版本被拦下）。
        - 已废止记录不得再次"废止"，必须先显式恢复，避免重复提交改写状态。
        - ``successor`` 指定的替代编号若已存在则拒收（不允许借废止覆盖既有记录）；
          仅引用 ``current.superseded_by`` 时该目标必须存在，否则按悬空替代拒收。
        - 废止前完整快照写入 ``ruling_version_history``（``ABOLISHED``），历史不可覆盖。
        """
        now_iso = utc_now_iso()
        with self._db.transaction() as conn:
            current = self._fetch_locked(conn, ruling_id)
            if current is None:
                raise RulingNotFoundError(ruling_id)
            if current.version != expected_version:
                raise StaleRulingVersionError(ruling_id, expected_version, current.version)
            if current.status == RulingLifecycleStatus.ABOLISHED and current.abolished_at is not None:
                raise RulingStateTransitionError(ruling_id, current.status, "abolish an already abolished ruling")

            if parse_iso_utc(abolished_at) <= parse_iso_utc(current.effective_from):
                raise ValueError("abolished_at must be strictly after effective_from")

            successor_id = successor.ruling_id if successor else current.superseded_by
            if successor is not None:
                if successor.ruling_id == ruling_id:
                    raise ValueError("successor_ruling_id must differ from the abolished ruling")
                if self._fetch_locked(conn, successor.ruling_id) is not None:
                    raise RulingIdentifierConflictError(successor.ruling_id, ("ruling_id",))
                if successor.effective_from and parse_iso_utc(successor.effective_from) < parse_iso_utc(
                    abolished_at
                ):
                    raise ValueError("successor effective_from must not precede abolished_at")
            elif successor_id:
                self._assert_target_exists_locked(conn, successor_id, ruling_id)

            if successor_id:
                adj = self._load_edges_locked(conn)
                cycle = detect_cycle_on_new_edge(adj, ruling_id, successor_id)
                if cycle is not None:
                    raise SupersessionCycleError(cycle)

            # 收口旧裁定的生效右边界：不早于原始右边界，避免废止反而延长生效窗。
            if current.effective_until is None:
                closed_until = abolished_at
            else:
                closed_until = (
                    abolished_at
                    if parse_iso_utc(abolished_at) <= parse_iso_utc(current.effective_until)
                    else current.effective_until
                )

            cursor = conn.execute(
                """
                UPDATE customs_rulings
                SET status = ?, abolished_at = ?, effective_until = ?,
                    superseded_by = ?, version = version + 1, updated_at = ?
                WHERE ruling_id = ? AND version = ?
                """,
                (
                    RulingLifecycleStatus.ABOLISHED.value,
                    abolished_at,
                    closed_until,
                    successor_id,
                    now_iso,
                    ruling_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleRulingVersionError(ruling_id, expected_version, current.version)
            abolished_rec = self._fetch_locked(conn, ruling_id)
            assert abolished_rec is not None
            self._append_history_locked(
                conn,
                abolished_rec,
                "ABOLISHED",
                prior=current,
                effective_at=abolished_at,
                successor_ruling_id=successor_id,
                recorded_at=now_iso,
            )

            if successor is not None:
                self._check_family_overlap_locked(conn, successor)
                firms_json = json.dumps(list(successor.allowed_broker_firms), ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO customs_rulings (
                        ruling_id, ruling_family_key, hs_code, title, port_scope,
                        allowed_broker_firms_json, effective_from, effective_until,
                        status, abolished_at, superseded_by, version, raw_text, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        successor.ruling_id,
                        successor.ruling_family_key,
                        successor.hs_code,
                        successor.title,
                        successor.port_scope,
                        firms_json,
                        successor.effective_from,
                        successor.effective_until,
                        successor.status.value,
                        successor.abolished_at,
                        successor.superseded_by,
                        max(1, successor.version),
                        successor.raw_text,
                        now_iso,
                    ),
                )
                self._append_history_locked(conn, successor, "REGISTERED", recorded_at=now_iso)
            if successor_id:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO ruling_supersession_edges
                        (from_ruling_id, to_ruling_id, recorded_at)
                    VALUES (?, ?, ?)
                    """,
                    (ruling_id, successor_id, now_iso),
                )
        return abolished_rec, successor

    # ------------------------------------------------------------------ 恢复
    def restore_ruling_atomic(
        self,
        ruling_id: str,
        expected_version: int,
    ) -> CustomsRulingRecord:
        """恢复误废裁定：从历史快照还原原生效窗，废止记录与历史版本全部保留。

        - 仅 ``ABOLISHED`` 记录可恢复；未废止记录恢复属于非法状态迁移，拒收。
        - 必须存在经由 ``abolish_ruling`` 写入的 ``ABOLISHED`` 历史快照，否则无法安全还原
          原始生效窗（覆盖式旧数据无历史即拒收）。
        - 恢复后的生效窗若与同家族现行裁定重叠，拒收并提示先处置替代裁定。
        - 恢复本身追加 ``RESTORED`` 历史，之前 ``ABOLISHED`` 事件与其前置快照永久保留。
        """
        now_iso = utc_now_iso()
        with self._db.transaction() as conn:
            current = self._fetch_locked(conn, ruling_id)
            if current is None:
                raise RulingNotFoundError(ruling_id)
            if current.version != expected_version:
                raise StaleRulingVersionError(ruling_id, expected_version, current.version)
            if current.status != RulingLifecycleStatus.ABOLISHED:
                raise RulingStateTransitionError(ruling_id, current.status, "restore a non-abolished ruling")

            history_row = conn.execute(
                """
                SELECT prior_snapshot_json FROM ruling_version_history
                WHERE ruling_id = ? AND event_type = 'ABOLISHED' AND prior_snapshot_json IS NOT NULL
                ORDER BY history_id DESC LIMIT 1
                """,
                (ruling_id,),
            ).fetchone()
            if history_row is None or history_row["prior_snapshot_json"] is None:
                raise RulingRestoreWindowUnrecoverableError(ruling_id)
            prior = json.loads(history_row["prior_snapshot_json"])

            restored = CustomsRulingRecord(
                ruling_id=current.ruling_id,
                ruling_family_key=str(prior["ruling_family_key"]),
                hs_code=str(prior["hs_code"]),
                title=str(prior["title"]),
                port_scope=str(prior["port_scope"]),
                allowed_broker_firms=tuple(str(f) for f in prior["allowed_broker_firms"]),
                effective_from=str(prior["effective_from"]),
                effective_until=str(prior["effective_until"]) if prior["effective_until"] else None,
                status=RulingLifecycleStatus.ACTIVE,
                abolished_at=None,
                superseded_by=None,
                version=current.version + 1,
                raw_text=str(prior["raw_text"]),
            )
            self._check_family_overlap_locked(conn, restored)
            conn.execute(
                """
                UPDATE customs_rulings
                SET hs_code = ?, title = ?, port_scope = ?, allowed_broker_firms_json = ?,
                    effective_from = ?, effective_until = ?, status = ?, abolished_at = NULL,
                    superseded_by = NULL, raw_text = ?, version = version + 1, updated_at = ?
                WHERE ruling_id = ? AND version = ?
                """,
                (
                    restored.hs_code,
                    restored.title,
                    restored.port_scope,
                    json.dumps(list(restored.allowed_broker_firms), ensure_ascii=False),
                    restored.effective_from,
                    restored.effective_until,
                    restored.status.value,
                    restored.raw_text,
                    now_iso,
                    ruling_id,
                    expected_version,
                ),
            )
            # 撤销当前生效的替代边（废止事件本身已永久留存于历史表）。
            conn.execute(
                "DELETE FROM ruling_supersession_edges WHERE from_ruling_id = ?",
                (ruling_id,),
            )
            self._append_history_locked(
                conn,
                restored,
                "RESTORED",
                prior=current,
                effective_at=now_iso,
                recorded_at=now_iso,
            )
        return restored

    # ------------------------------------------------------------------ 查询
    def get_ruling(self, ruling_id: str) -> CustomsRulingRecord | None:
        with self._db.read_only() as conn:
            return self._fetch_locked(conn, ruling_id)

    def list_all_rulings(self) -> list[CustomsRulingRecord]:
        with self._db.read_only() as conn:
            rows = conn.execute(
                "SELECT * FROM customs_rulings ORDER BY ruling_id ASC"
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def list_edges(self) -> list[tuple[str, str]]:
        with self._db.read_only() as conn:
            rows = conn.execute(
                "SELECT from_ruling_id, to_ruling_id FROM ruling_supersession_edges ORDER BY from_ruling_id, to_ruling_id"
            ).fetchall()
        return [(str(r["from_ruling_id"]), str(r["to_ruling_id"])) for r in rows]

    def list_history(self, ruling_id: str) -> list[dict[str, Any]]:
        with self._db.read_only() as conn:
            rows = conn.execute(
                """
                SELECT history_id, ruling_id, version, event_type, effective_at,
                       successor_ruling_id, prior_snapshot_json, snapshot_json, recorded_at
                FROM ruling_version_history
                WHERE ruling_id = ?
                ORDER BY history_id ASC
                """,
                (ruling_id,),
            ).fetchall()
        entries: list[dict[str, Any]] = []
        for row in rows:
            entries.append(
                {
                    "history_id": int(row["history_id"]),
                    "ruling_id": str(row["ruling_id"]),
                    "version": int(row["version"]),
                    "event_type": str(row["event_type"]),
                    "effective_at": row["effective_at"],
                    "successor_ruling_id": row["successor_ruling_id"],
                    "recorded_at": str(row["recorded_at"]),
                    "prior_snapshot": json.loads(row["prior_snapshot_json"])
                    if row["prior_snapshot_json"]
                    else None,
                    "snapshot": json.loads(row["snapshot_json"]),
                }
            )
        return entries

    def compute_chain_version_digest(self) -> str:
        """计算废止替代链与版本号及历史事件的全局规范化指纹（用于缓存失效）。"""
        rulings = self.list_all_rulings()
        edges = self.list_edges()
        with self._db.read_only() as conn:
            history_rows = conn.execute(
                "SELECT history_id, ruling_id, version, event_type, recorded_at FROM ruling_version_history"
            ).fetchall()
        material = {
            "rulings": [
                [
                    r.ruling_id,
                    r.version,
                    r.status.value,
                    r.effective_from,
                    r.effective_until,
                    r.abolished_at,
                    r.superseded_by,
                ]
                for r in rulings
            ],
            "edges": edges,
            "history": [
                [int(h["history_id"]), str(h["ruling_id"]), int(h["version"]), str(h["event_type"]), str(h["recorded_at"])]
                for h in history_rows
            ],
        }
        return compute_canonical_digest(material)[:24]

    @staticmethod
    def _row_to_record(row) -> CustomsRulingRecord:
        return CustomsRulingRecord(
            ruling_id=str(row["ruling_id"]),
            ruling_family_key=str(row["ruling_family_key"]),
            hs_code=str(row["hs_code"]),
            title=str(row["title"]),
            port_scope=str(row["port_scope"]),
            allowed_broker_firms=tuple(json.loads(row["allowed_broker_firms_json"])),
            effective_from=str(row["effective_from"]),
            effective_until=str(row["effective_until"]) if row["effective_until"] is not None else None,
            status=RulingLifecycleStatus(str(row["status"])),
            abolished_at=str(row["abolished_at"]) if row["abolished_at"] is not None else None,
            superseded_by=str(row["superseded_by"]) if row["superseded_by"] is not None else None,
            version=int(row["version"]),
            raw_text=str(row["raw_text"]),
        )
