"""M5 预裁定编号生命周期受理口径回归测试。

覆盖：
- 同一编号重复登记不得覆盖既有状态（废止后重提不改回旧状态）；
- 废止记录与历史版本永久保留；
- 误废裁定可恢复使用，恢复不抹除废止历史；
- 替代关系指向不存在的裁定时拒收；
- 两笔改权并发时旧版本按修订号被拦下；
- 每次提交返回受理回执（受理结果、最终版本、检索可达性）。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tariff_rag_engine.abolish_chain_resolver import (
    AbolishChainResolverService,
    CustomsRulingRecord,
    RulingIdentifierConflictError,
    RulingLifecycleStatus,
    RulingStateTransitionError,
    StaleRulingVersionError,
    SupersessionTargetNotFoundError,
)
from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase


def _record(**overrides) -> CustomsRulingRecord:
    base = dict(
        ruling_id="R-A",
        ruling_family_key="FAM-A",
        hs_code="8541.5900",
        title="现行裁定",
        port_scope="GLOBAL",
        allowed_broker_firms=(),
        effective_from="2025-01-01T00:00:00Z",
        effective_until=None,
        status=RulingLifecycleStatus.ACTIVE,
        version=1,
        raw_text="【归类决定】税号 8541.5900。",
    )
    base.update(overrides)
    return CustomsRulingRecord(**base)


class TestRulingIdentifierLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = RulingWalDatabase(Path(self._tmp.name) / "lifecycle.sqlite3")
        self.chain = AbolishChainResolverService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rebinding_same_id_after_abolition_is_rejected_not_resurrected(self) -> None:
        """废止后以同编号重提 ACTIVE 版本：拒收，状态不被悄悄改回 ACTIVE。"""
        self.chain.register_ruling(_record())
        self.chain.abolish_ruling("R-A", expected_version=1, abolished_at="2026-01-01T00:00:00Z")

        with self.assertRaises(RulingIdentifierConflictError) as ctx:
            self.chain.register_ruling(_record())  # 同编号、ACTIVE、version=1
        self.assertIn("status", ctx.exception.differing_fields)
        persisted = self.chain.get_ruling("R-A")
        assert persisted is not None
        self.assertEqual(persisted.status, RulingLifecycleStatus.ABOLISHED)
        self.assertIsNotNone(persisted.abolished_at)

    def test_exact_resubmission_is_idempotent_and_does_not_reset_version(self) -> None:
        """逐字段完全一致的重复登记是幂等空操作，不重置版本/状态。"""
        first = self.chain.register_ruling(_record())
        again = self.chain.register_ruling(_record())
        self.assertEqual(first.version, again.version)
        receipt = self.chain.register_ruling_with_receipt(_record()).receipt
        self.assertEqual(receipt.outcome, "IDEMPOTENT_NOOP")
        self.assertTrue(receipt.accepted)

    def test_abolish_rejects_repeated_abolition_without_restore(self) -> None:
        self.chain.register_ruling(_record())
        self.chain.abolish_ruling("R-A", expected_version=1, abolished_at="2026-01-01T00:00:00Z")
        with self.assertRaises(RulingStateTransitionError):
            self.chain.abolish_ruling("R-A", expected_version=2, abolished_at="2026-02-01T00:00:00Z")

    def test_history_and_abolition_record_are_preserved(self) -> None:
        """废止后历史表同时保留 REGISTERED 与 ABOLISHED 事件及废止前快照。"""
        self.chain.register_ruling(_record())
        abolished, _, _ = self.chain.abolish_ruling(
            "R-A", expected_version=1, abolished_at="2026-01-01T00:00:00Z"
        )
        events = self.chain.list_ruling_history("R-A")
        types = [e["event_type"] for e in events]
        self.assertIn("REGISTERED", types)
        self.assertIn("ABOLISHED", types)
        abolished_event = next(e for e in events if e["event_type"] == "ABOLISHED")
        self.assertIsNotNone(abolished_event["prior_snapshot"])
        self.assertEqual(abolished_event["prior_snapshot"]["status"], "ACTIVE")
        self.assertGreaterEqual(abolished.version, 2)

    def test_restore_reuses_original_window_and_keeps_abolition_history(self) -> None:
        """误废恢复后可检索到有效裁定，且废止记录与历史版本仍在。"""
        self.chain.register_ruling(_record(effective_until="2030-01-01T00:00:00Z"))
        self.chain.abolish_ruling("R-A", expected_version=1, abolished_at="2026-01-01T00:00:00Z")

        restored = self.chain.restore_ruling_with_receipt(
            "R-A", expected_version=2, probe_query_ts="2026-06-01T00:00:00Z"
        )
        assert restored.record is not None
        self.assertEqual(restored.receipt.retrievable, True)
        self.assertEqual(restored.receipt.retrieval_verdict, "ACTIVE_EFFECTIVE")
        self.assertEqual(restored.record.version, 3)
        # 原始右边界被还原（不是被废止时收口的 2026-01-01）
        self.assertEqual(restored.record.effective_until, "2030-01-01T00:00:00Z")
        self.assertIsNone(restored.record.abolished_at)

        events = self.chain.list_ruling_history("R-A")
        types = [e["event_type"] for e in events]
        self.assertIn("ABOLISHED", types)
        self.assertIn("RESTORED", types)
        self.assertEqual(self.chain.is_ruling_active_at("R-A", "2026-06-01T00:00:00Z")[0], True)

    def test_restore_rejects_non_abolished_and_missing_history(self) -> None:
        self.chain.register_ruling(_record())
        with self.assertRaises(RulingStateTransitionError):
            self.chain.restore_ruling_with_receipt("R-A", expected_version=1)

    def test_restore_refuses_when_family_window_now_overlaps(self) -> None:
        """恢复原生效窗会与同家族现行裁定重叠时拒收。"""
        self.chain.register_ruling(_record(effective_until="2029-01-01T00:00:00Z"))
        self.chain.abolish_ruling(
            "R-A",
            expected_version=1,
            abolished_at="2026-01-01T00:00:00Z",
            successor_ruling=_record(
                ruling_id="R-B",
                effective_from="2026-01-01T00:00:00Z",
                effective_until="2029-01-01T00:00:00Z",
                version=1,
            ),
        )
        from tariff_rag_engine.abolish_chain_resolver.contracts import (
            EffectiveWindowOverlapError,
        )

        with self.assertRaises(EffectiveWindowOverlapError):
            self.chain.restore_ruling_with_receipt("R-A", expected_version=2)

    def test_registration_with_dangling_supersession_target_is_rejected(self) -> None:
        with self.assertRaises(SupersessionTargetNotFoundError) as ctx:
            self.chain.register_ruling(_record(ruling_id="R-GHOST", superseded_by="R-MISSING"))
        self.assertEqual(ctx.exception.missing_ruling_id, "R-MISSING")
        self.assertIsNone(self.chain.get_ruling("R-GHOST"))

    def test_link_supersession_to_missing_target_is_rejected(self) -> None:
        self.chain.register_ruling(_record())
        with self.assertRaises(SupersessionTargetNotFoundError):
            self.chain.link_supersession("R-A", "R-MISSING")

    def test_concurrent_revision_second_submit_rejected_by_expected_version(self) -> None:
        """两笔改权并发到达，先提交成功，后到的旧版本按修订号被拦下。"""
        self.chain.register_ruling(_record())
        v1 = self.chain.update_ruling_with_optimistic_lock(
            "R-A", expected_version=1, title="第一笔改权"
        )
        self.assertEqual(v1.version, 2)
        with self.assertRaises(StaleRulingVersionError) as ctx:
            self.chain.update_ruling_with_optimistic_lock(
                "R-A", expected_version=1, title="并发旧版本改权"
            )
        self.assertEqual(ctx.exception.actual_version, 2)
        persisted = self.chain.get_ruling("R-A")
        assert persisted is not None
        self.assertEqual(persisted.title, "第一笔改权")

    def test_receipt_reports_final_version_and_retrievability(self) -> None:
        """登记回执写明受理结果、最终版本，以及后续咨询能否检索到有效裁定。"""
        result = self.chain.register_ruling_with_receipt(
            _record(effective_from="2026-01-01T00:00:00Z"),
            probe_query_ts="2026-06-01T00:00:00Z",
        )
        receipt = result.receipt
        self.assertTrue(receipt.accepted)
        self.assertEqual(receipt.final_version, 1)
        self.assertTrue(receipt.retrievable)
        self.assertEqual(receipt.retrieval_verdict, "ACTIVE_EFFECTIVE")
        self.assertTrue(receipt.history_preserved)

        # 未来时点（尚未生效）的探针应报告不可检索
        future = self.chain.register_ruling_with_receipt(
            _record(
                ruling_id="R-FUTURE",
                ruling_family_key="FAM-FUTURE",
                effective_from="2027-01-01T00:00:00Z",
            ),
            probe_query_ts="2026-06-01T00:00:00Z",
        )
        self.assertFalse(future.receipt.retrievable)
        self.assertEqual(future.receipt.retrieval_verdict, "NOT_YET_EFFECTIVE")

        # 废止回执：以废止生效时点为探针，旧裁定已不可检索且给出替代编号
        abolished = self.chain.abolish_ruling_with_receipt(
            "R-A",
            expected_version=1,
            abolished_at="2026-07-01T00:00:00Z",
            successor_ruling=_record(
                ruling_id="R-NEXT",
                effective_from="2026-07-01T00:00:00Z",
                effective_until="2030-01-01T00:00:00Z",
            ),
            probe_query_ts="2026-08-01T00:00:00Z",
        )
        self.assertFalse(abolished.receipt.retrievable)
        self.assertEqual(abolished.receipt.active_successor_id, "R-NEXT")
        self.assertEqual(abolished.receipt.metadata["created_successor_id"], "R-NEXT")

    def test_abolish_with_existing_successor_id_is_rejected(self) -> None:
        """废止时指定已存在的替代编号会覆盖旧记录，必须拒收。"""
        self.chain.register_ruling(_record())
        self.chain.register_ruling(
            _record(ruling_id="R-B", ruling_family_key="FAM-B", effective_from="2026-01-01T00:00:00Z")
        )
        with self.assertRaises(RulingIdentifierConflictError):
            self.chain.abolish_ruling(
                "R-A",
                expected_version=1,
                abolished_at="2026-01-01T00:00:00Z",
                successor_ruling=_record(
                    ruling_id="R-B", ruling_family_key="FAM-B", effective_from="2026-01-01T00:00:00Z"
                ),
            )

    def test_failed_resurrection_keeps_retrieval_entry_consistent(self) -> None:
        """登记入口与检索入口同口径：被拒重提后，检索入口仍只看到替代裁定。"""
        self.chain.register_ruling(_record())
        self.chain.abolish_ruling(
            "R-A",
            expected_version=1,
            abolished_at="2026-01-01T00:00:00Z",
            successor_ruling=_record(
                ruling_id="R-NEXT",
                effective_from="2026-01-01T00:00:00Z",
                effective_until="2030-01-01T00:00:00Z",
            ),
        )
        with self.assertRaises(RulingIdentifierConflictError):
            self.chain.register_ruling(_record(effective_until="2030-01-01T00:00:00Z"))

        snap = self.chain.resolve_active_at("2026-06-01T00:00:00Z")
        self.assertEqual([r.ruling_id for r in snap.active_rulings], ["R-NEXT"])
        self.assertEqual(snap.successor_map.get("R-A"), "R-NEXT")
        self.assertFalse(self.chain.is_ruling_active_at("R-A", "2026-06-01T00:00:00Z")[0])

    def test_history_append_mutates_chain_digest_for_cache_invalidation(self) -> None:
        self.chain.register_ruling(_record())
        before = self.chain.current_chain_version_digest()
        self.chain.update_ruling_with_optimistic_lock("R-A", expected_version=1, title="改权")
        after_revise = self.chain.current_chain_version_digest()
        self.assertNotEqual(before, after_revise)


if __name__ == "__main__":
    unittest.main()
