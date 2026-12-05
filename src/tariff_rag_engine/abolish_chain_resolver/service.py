"""M5 预裁定生效/废止替代链、版本指纹失效与受理回执服务门面。"""

from __future__ import annotations

from typing import Any, Sequence

from tariff_rag_engine.abolish_chain_resolver.contracts import (
    ChainResolutionSnapshot,
    CustomsRulingRecord,
    RulingLifecycleStatus,
    RulingSubmissionResult,
)
from tariff_rag_engine.abolish_chain_resolver.supersession_dag_engine import (
    SupersessionWalRepository,
    ruling_is_effective_at_timestamp,
)
from tariff_rag_engine.core.receipts import SubmissionReceipt, new_receipt_id
from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase, utc_now_iso


class AbolishChainResolverService:
    """管理预裁定生效窗、废止替代 DAG、乐观锁更新、恢复与缓存失效指纹。"""

    def __init__(self, db: RulingWalDatabase) -> None:
        self._repo = SupersessionWalRepository(db)

    # ------------------------------------------------------------------ 登记
    def register_ruling(self, raw_ruling: CustomsRulingRecord | dict[str, Any]) -> CustomsRulingRecord:
        """注册单份预裁定并返回最终记录（兼容旧签名；不产生回执）。"""
        return self.register_ruling_with_receipt(raw_ruling).record  # type: ignore[return-value]

    def register_ruling_with_receipt(
        self,
        raw_ruling: CustomsRulingRecord | dict[str, Any],
        *,
        probe_query_ts: str | None = None,
    ) -> RulingSubmissionResult:
        """登记预裁定并返回受理回执（最终版本、检索可达性、历史留存情况）。"""
        record = self._coerce_ruling(raw_ruling)
        stored, outcome, ignored = self._repo.insert_ruling(record)
        receipt = self._build_receipt(
            operation="REGISTER_RULING",
            record=stored,
            outcome=outcome,
            checked_at=probe_query_ts or utc_now_iso(),
            lifecycle_ignored_fields=ignored,
            accepted=True,
        )
        return RulingSubmissionResult(record=stored, created_successor=None, receipt=receipt)

    def bulk_register_rulings(
        self,
        rulings: Sequence[CustomsRulingRecord | dict[str, Any]],
    ) -> list[CustomsRulingRecord]:
        """批量注册预裁定集合。

        历史数据导入时按 ``superseded_by`` 依赖反向排序，确保替代目标先落库，
        从而不因"替代关系指向尚不存在的裁定"被拒收；每条仍逐笔校验。
        """
        coerced = [self._coerce_ruling(item) for item in rulings]
        ordered: list[CustomsRulingRecord] = []
        pending = list(coerced)
        seen: set[str] = set()
        # 迭代剥离：目标已就绪（在已处理集合或最终顺序中）者先入列
        while pending:
            progressed = False
            for record in sorted(pending, key=lambda r: r.ruling_id):
                target = record.superseded_by
                if target is None or target in seen or not any(
                    r.ruling_id == target for r in coerced
                ):
                    ordered.append(record)
                    seen.add(record.ruling_id)
                    pending.remove(record)
                    progressed = True
                    break
            if not progressed:
                # 存在环或互相依赖，交由逐笔登记抛出成环/悬空错误
                for record in pending:
                    ordered.append(record)
                break
        results: list[CustomsRulingRecord] = []
        for record in ordered:
            results.append(self.register_ruling(record))
        return results

    def link_supersession(self, from_ruling_id: str, to_ruling_id: str) -> str:
        """追加替代边并验证无环/目标存在，返回变更后的最新链指纹。"""
        self._repo.add_supersession_edge(from_ruling_id, to_ruling_id)
        return self._repo.compute_chain_version_digest()

    def link_supersession_with_receipt(
        self,
        from_ruling_id: str,
        to_ruling_id: str,
        *,
        probe_query_ts: str | None = None,
    ) -> RulingSubmissionResult:
        updated = self._repo.add_supersession_edge(from_ruling_id, to_ruling_id)
        receipt = self._build_receipt(
            operation="LINK_SUPERSESSION",
            record=updated,
            outcome="SUPERSEDED_LINK",
            checked_at=probe_query_ts or utc_now_iso(),
            accepted=True,
        )
        return RulingSubmissionResult(record=updated, created_successor=None, receipt=receipt)

    # ------------------------------------------------------------------ 修订
    def update_ruling_with_optimistic_lock(
        self,
        ruling_id: str,
        expected_version: int,
        *,
        title: str | None = None,
        hs_code: str | None = None,
        raw_text: str | None = None,
        effective_until: str | None = None,
    ) -> CustomsRulingRecord:
        """带乐观锁版本号检查的预裁定修订（兼容旧签名）。"""
        return self._repo.optimistic_update_ruling(
            ruling_id=ruling_id,
            expected_version=expected_version,
            title=title,
            hs_code=hs_code,
            raw_text=raw_text,
            effective_until=effective_until,
        )

    # ------------------------------------------------------------------ 废止
    def abolish_ruling(
        self,
        ruling_id: str,
        expected_version: int,
        abolished_at: str,
        successor_ruling: CustomsRulingRecord | dict[str, Any] | None = None,
    ) -> tuple[CustomsRulingRecord, CustomsRulingRecord | None, str]:
        """原子废止旧裁定并可选写入替代裁定，返回新链版本指纹（兼容旧签名）。"""
        result = self.abolish_ruling_with_receipt(
            ruling_id,
            expected_version,
            abolished_at,
            successor_ruling,
            probe_query_ts=abolished_at,
        )
        return result.record, result.created_successor, self._repo.compute_chain_version_digest()  # type: ignore[return-value]

    def abolish_ruling_with_receipt(
        self,
        ruling_id: str,
        expected_version: int,
        abolished_at: str,
        successor_ruling: CustomsRulingRecord | dict[str, Any] | None = None,
        *,
        probe_query_ts: str | None = None,
    ) -> RulingSubmissionResult:
        """原子废止并返回受理回执，回执以废止生效时点为探针确认检索可达性。"""
        successor_obj = self._coerce_ruling(successor_ruling) if successor_ruling is not None else None
        abolished, created = self._repo.abolish_ruling_atomic(
            ruling_id=ruling_id,
            expected_version=expected_version,
            abolished_at=abolished_at,
            successor=successor_obj,
        )
        receipt = self._build_receipt(
            operation="ABOLISH_RULING",
            record=abolished,
            outcome="ABOLISHED",
            checked_at=probe_query_ts or abolished_at,
            accepted=True,
            created_successor=created,
        )
        return RulingSubmissionResult(record=abolished, created_successor=created, receipt=receipt)

    # ------------------------------------------------------------------ 恢复
    def restore_ruling_with_receipt(
        self,
        ruling_id: str,
        expected_version: int,
        *,
        probe_query_ts: str | None = None,
    ) -> RulingSubmissionResult:
        """恢复误废裁定，废止历史保留，回执说明恢复后检索可达性。"""
        restored = self._repo.restore_ruling_atomic(ruling_id, expected_version)
        receipt = self._build_receipt(
            operation="RESTORE_RULING",
            record=restored,
            outcome="RESTORED",
            checked_at=probe_query_ts or utc_now_iso(),
            accepted=True,
        )
        return RulingSubmissionResult(record=restored, created_successor=None, receipt=receipt)

    def build_rejection_receipt(
        self,
        operation: str,
        target_id: str,
        *,
        checked_at: str,
        rejection_code: str,
        detail: str,
    ) -> SubmissionReceipt:
        """为被拒收的提交构造回执（受理结果 False，附带拒收码）。"""
        return SubmissionReceipt(
            receipt_id=new_receipt_id(),
            operation=operation,
            target_id=target_id,
            accepted=False,
            outcome="REJECTED",
            final_version=None,
            checked_at=checked_at,
            retrievable=False,
            retrieval_verdict="SUBMISSION_REJECTED",
            chain_version_digest=self._repo.compute_chain_version_digest(),
            history_preserved=True,
            rejection_code=rejection_code,
            detail=detail,
        )

    # ------------------------------------------------------------------ 查询
    def get_ruling(self, ruling_id: str) -> CustomsRulingRecord | None:
        return self._repo.get_ruling(ruling_id)

    def list_all_rulings(self) -> list[CustomsRulingRecord]:
        return self._repo.list_all_rulings()

    def list_ruling_history(self, ruling_id: str) -> list[dict[str, Any]]:
        """返回该编号的全部版本与生命周期事件（只追加、不可覆盖）。"""
        return self._repo.list_history(ruling_id)

    def current_chain_version_digest(self) -> str:
        return self._repo.compute_chain_version_digest()

    def is_ruling_active_at(self, ruling_id: str, query_ts: str) -> tuple[bool, str, str | None]:
        """供核验层查询单份裁定在 query_ts 是否有效，若已废止则追踪其现行替代编号。"""
        record = self._repo.get_ruling(ruling_id)
        if record is None:
            return (False, "RULING_NOT_FOUND", None)
        active, reason = ruling_is_effective_at_timestamp(record, query_ts)
        if active:
            return (True, reason, None)
        terminal = self._trace_active_successor(ruling_id, query_ts)
        return (False, reason, terminal)

    def resolve_active_at(self, query_ts: str) -> ChainResolutionSnapshot:
        """按查询时点裁剪废止与过期裁定，返回生效集合、替代映射与链指纹。"""
        all_rulings = self._repo.list_all_rulings()
        active_list: list[CustomsRulingRecord] = []
        inactive_ids: list[str] = []
        by_id = {r.ruling_id: r for r in all_rulings}

        for rec in all_rulings:
            ok, _ = ruling_is_effective_at_timestamp(rec, query_ts)
            if ok:
                active_list.append(rec)
            else:
                inactive_ids.append(rec.ruling_id)

        successor_map: dict[str, str] = {}
        for inactive_id in inactive_ids:
            terminal = self._trace_active_successor_in_map(inactive_id, by_id, query_ts)
            if terminal is not None:
                successor_map[inactive_id] = terminal

        return ChainResolutionSnapshot(
            query_ts=query_ts,
            chain_version_digest=self._repo.compute_chain_version_digest(),
            active_rulings=tuple(active_list),
            abolished_or_expired_ids=tuple(sorted(inactive_ids)),
            successor_map=successor_map,
        )

    # ------------------------------------------------------------------ 内部
    def _trace_active_successor(self, start_id: str, query_ts: str) -> str | None:
        by_id = {r.ruling_id: r for r in self._repo.list_all_rulings()}
        return self._trace_active_successor_in_map(start_id, by_id, query_ts)

    @staticmethod
    def _trace_active_successor_in_map(
        start_id: str,
        by_id: dict[str, CustomsRulingRecord],
        query_ts: str,
    ) -> str | None:
        visited: set[str] = set()
        cursor = start_id
        while cursor in by_id and cursor not in visited:
            visited.add(cursor)
            nxt = by_id[cursor].superseded_by
            if not nxt or nxt not in by_id:
                return None
            ok, _ = ruling_is_effective_at_timestamp(by_id[nxt], query_ts)
            if ok:
                return nxt
            cursor = nxt
        return None

    def _build_receipt(
        self,
        *,
        operation: str,
        record: CustomsRulingRecord,
        outcome: str,
        checked_at: str,
        accepted: bool,
        created_successor: CustomsRulingRecord | None = None,
        lifecycle_ignored_fields: tuple[str, ...] = (),
    ) -> SubmissionReceipt:
        active, verdict, successor = self.is_ruling_active_at(record.ruling_id, checked_at)
        return SubmissionReceipt(
            receipt_id=new_receipt_id(),
            operation=operation,
            target_id=record.ruling_id,
            accepted=accepted,
            outcome=outcome,
            final_version=record.version,
            checked_at=checked_at,
            retrievable=active,
            retrieval_verdict=verdict,
            active_successor_id=successor,
            chain_version_digest=self._repo.compute_chain_version_digest(),
            history_preserved=True,
            lifecycle_ignored_fields=lifecycle_ignored_fields,
            metadata={
                "status": record.status.value,
                "created_successor_id": created_successor.ruling_id if created_successor else None,
                "history_event_count": len(self._repo.list_history(record.ruling_id)),
            },
        )

    @staticmethod
    def _coerce_ruling(raw: CustomsRulingRecord | dict[str, Any]) -> CustomsRulingRecord:
        if isinstance(raw, CustomsRulingRecord):
            return raw
        return CustomsRulingRecord(
            ruling_id=str(raw["ruling_id"]),
            ruling_family_key=str(raw["ruling_family_key"]),
            hs_code=str(raw["hs_code"]),
            title=str(raw["title"]),
            port_scope=str(raw.get("port_scope", "GLOBAL")),
            allowed_broker_firms=tuple(str(f) for f in raw.get("allowed_broker_firms", ())),
            effective_from=str(raw["effective_from"]),
            effective_until=str(raw["effective_until"]) if raw.get("effective_until") else None,
            status=RulingLifecycleStatus(str(raw.get("status", "ACTIVE"))),
            abolished_at=str(raw["abolished_at"]) if raw.get("abolished_at") else None,
            superseded_by=str(raw["superseded_by"]) if raw.get("superseded_by") else None,
            version=int(raw.get("version", 1)),
            raw_text=str(raw.get("raw_text", "")),
        )
