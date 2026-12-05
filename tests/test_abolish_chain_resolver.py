"""M5 abolish_chain_resolver 独立单元测试（含  /  /  / ）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tariff_rag_engine.abolish_chain_resolver import (
    AbolishChainResolverService,
    CustomsRulingRecord,
    EffectiveWindowOverlapError,
    RulingLifecycleStatus,
    StaleRulingVersionError,
    SupersessionCycleError,
)
from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase


class TestAbolishChainResolver(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = RulingWalDatabase(Path(self._tmp.name) / "chain.sqlite3")
        self.chain = AbolishChainResolverService(self.db)
        self.chain.register_ruling(
            CustomsRulingRecord(
                ruling_id="R-2023",
                ruling_family_key="FAM-A",
                hs_code="8541.2900",
                title="旧版IGBT模块裁定",
                port_scope="GLOBAL",
                allowed_broker_firms=(),
                effective_from="2023-01-01T00:00:00Z",
                effective_until="2025-01-01T00:00:00Z",
                status=RulingLifecycleStatus.ABOLISHED,
                abolished_at="2025-01-01T00:00:00Z",
                superseded_by="R-2025",
                version=2,
                raw_text="【归类决定】税则号列 8541.2900。",
            )
        )
        self.chain.register_ruling(
            CustomsRulingRecord(
                ruling_id="R-2025",
                ruling_family_key="FAM-A",
                hs_code="8541.5900",
                title="现行IGBT模块裁定",
                port_scope="GLOBAL",
                allowed_broker_firms=(),
                effective_from="2025-01-01T00:00:00Z",
                effective_until=None,
                status=RulingLifecycleStatus.ACTIVE,
                version=1,
                raw_text="【归类决定】税则号列 8541.5900。",
            )
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cycle_detection_rejects_back_edge_and_self_loop(self) -> None:
        """拦截回环边 R-2025 -> R-2023 与自环边 R-2025 -> R-2025。"""
        with self.assertRaises(SupersessionCycleError) as ctx:
            self.chain.link_supersession("R-2025", "R-2023")
        self.assertIn("R-2025", ctx.exception.cycle_path)
        self.assertIn("R-2023", ctx.exception.cycle_path)

        with self.assertRaises(SupersessionCycleError):
            self.chain.link_supersession("R-2025", "R-2025")

    def test_effective_window_overlap_intercepted_while_abutment_allowed(self) -> None:
        """拦截同家族重叠生效窗，允许首尾紧邻衔接（end_a == start_b）。"""
        # R-2023 [2023-01-01, 2025-01-01) 与 R-2025 [2025-01-01, None) 首尾衔接已成功注册
        self.assertEqual(len(self.chain.list_all_rulings()), 2)

        # 注册与 R-2025 重叠的同家族裁定必须被拦截
        with self.assertRaises(EffectiveWindowOverlapError) as ctx:
            self.chain.register_ruling(
                CustomsRulingRecord(
                    ruling_id="R-2025-DUP",
                    ruling_family_key="FAM-A",
                    hs_code="8541.5900",
                    title="冲突裁定",
                    port_scope="GLOBAL",
                    allowed_broker_firms=(),
                    effective_from="2025-06-01T00:00:00Z",
                    effective_until="2026-06-01T00:00:00Z",
                    status=RulingLifecycleStatus.ACTIVE,
                    version=1,
                    raw_text="冲突",
                )
            )
        self.assertEqual(ctx.exception.conflict_ruling_id, "R-2025")

    def test_optimistic_lock_rejects_stale_version_commit(self) -> None:
        """乐观锁版本号过期时拒绝写入且保持原数据不变。"""
        updated = self.chain.update_ruling_with_optimistic_lock(
            "R-2025", expected_version=1, title="现行IGBT模块裁定(修订)"
        )
        self.assertEqual(updated.version, 2)

        # 使用过期的 expected_version=1 再次提交必须抛 StaleRulingVersionError
        with self.assertRaises(StaleRulingVersionError) as ctx:
            self.chain.update_ruling_with_optimistic_lock(
                "R-2025", expected_version=1, title="并发脏写"
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)
        persisted = self.chain.get_ruling("R-2025")
        assert persisted is not None
        self.assertEqual(persisted.title, "现行IGBT模块裁定(修订)")

    def test_abolish_mutates_chain_version_digest(self) -> None:
        """原子废止并新增替代裁定后，链版本指纹必变且旧裁定在废止时点后失效。"""
        digest_before = self.chain.current_chain_version_digest()
        successor = CustomsRulingRecord(
            ruling_id="R-2026",
            ruling_family_key="FAM-A",
            hs_code="8541.5910",
            title="2026细化版IGBT模块裁定",
            port_scope="GLOBAL",
            allowed_broker_firms=(),
            effective_from="2026-06-01T00:00:00Z",
            effective_until=None,
            status=RulingLifecycleStatus.ACTIVE,
            version=1,
            raw_text="【归类决定】税则号列 8541.5910。",
        )
        abolished, created, digest_after = self.chain.abolish_ruling(
            ruling_id="R-2025",
            expected_version=1,
            abolished_at="2026-06-01T00:00:00Z",
            successor_ruling=successor,
        )
        self.assertNotEqual(digest_before, digest_after)
        self.assertEqual(abolished.status, RulingLifecycleStatus.ABOLISHED)
        self.assertIsNotNone(created)

        # 查询时点在 2026-06-15 时，R-2025 已被裁剪，仅 R-2026 有效
        snap = self.chain.resolve_active_at("2026-06-15T00:00:00Z")
        self.assertEqual([r.ruling_id for r in snap.active_rulings], ["R-2026"])
        self.assertEqual(snap.successor_map.get("R-2023"), "R-2026")
        self.assertEqual(snap.successor_map.get("R-2025"), "R-2026")

    def test_point_in_time_resolution_respects_historical_window(self) -> None:
        # 2024-06-01 时 R-2023 仍在生效窗内且早于 abolished_at (2025-01-01)
        hist_snap = self.chain.resolve_active_at("2024-06-01T00:00:00Z")
        self.assertEqual([r.ruling_id for r in hist_snap.active_rulings], ["R-2023"])

        # 2025-01-01 精确切换点，R-2023 过期废止，R-2025 生效
        switch_snap = self.chain.resolve_active_at("2025-01-01T00:00:00Z")
        self.assertEqual([r.ruling_id for r in switch_snap.active_rulings], ["R-2025"])

    def test_is_ruling_active_at_reports_successor_for_abolished(self) -> None:
        ok, reason, successor = self.chain.is_ruling_active_at("R-2023", "2026-01-01T00:00:00Z")
        self.assertFalse(ok)
        self.assertEqual(reason, "EFFECTIVE_WINDOW_EXPIRED")
        self.assertEqual(successor, "R-2025")


if __name__ == "__main__":
    unittest.main()
