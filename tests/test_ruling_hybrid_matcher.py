"""M4 ruling_hybrid_matcher 独立单元测试（含  单通道缩放不变性与  缓存指纹失效）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tariff_rag_engine.abolish_chain_resolver import AbolishChainResolverService
from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase
from tariff_rag_engine.port_scope_acl_gate import PortScopeAclGateService
from tariff_rag_engine.ruling_hybrid_matcher import (
    HybridSearchRequest,
    RulingHybridMatcherService,
)
from tariff_rag_engine.ruling_section_parser import RulingSectionParserService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestRulingHybridMatcher(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = RulingWalDatabase(Path(self._tmp.name) / "matcher.sqlite3")
        self.parser = RulingSectionParserService()
        self.acl = PortScopeAclGateService(self.db)
        self.chain = AbolishChainResolverService(self.db)

        rulings = json.loads((SAMPLE_DIR / "advance_rulings_chain.json").read_text(encoding="utf-8"))["rulings"]
        grants = json.loads((SAMPLE_DIR / "port_acl_grants.json").read_text(encoding="utf-8"))["grants"]
        self.chain.bulk_register_rulings(rulings)
        self.acl.bulk_register_grants(grants)
        self.matcher = RulingHybridMatcherService(self.parser, self.acl, self.chain)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rrf_ranking_strictly_invariant_under_300x_channel_scale(self) -> None:
        """词法通道乘以 300.0x 或语义通道乘以 500.0x 后 RRF 排序与分数严格不变。"""
        base = self.matcher.search(
            HybridSearchRequest(
                query_text="IGBT 功率模块 1200V 直流24V 8541.5900",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts="2026-05-15T10:00:00Z",
                lexical_scale=1.0,
                semantic_scale=1.0,
                use_cache=False,
            )
        )
        lex_300 = self.matcher.search(
            HybridSearchRequest(
                query_text="IGBT 功率模块 1200V 直流24V 8541.5900",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts="2026-05-15T10:00:00Z",
                lexical_scale=300.0,
                semantic_scale=1.0,
                use_cache=False,
            )
        )
        sem_500 = self.matcher.search(
            HybridSearchRequest(
                query_text="IGBT 功率模块 1200V 直流24V 8541.5900",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts="2026-05-15T10:00:00Z",
                lexical_scale=1.0,
                semantic_scale=500.0,
                use_cache=False,
            )
        )
        self.assertGreater(len(base.hits), 0)
        self.assertEqual([h.ruling_id for h in base.hits], [h.ruling_id for h in lex_300.hits])
        self.assertEqual([h.ruling_id for h in base.hits], [h.ruling_id for h in sem_500.hits])
        for h1, h2 in zip(base.hits, lex_300.hits):
            self.assertAlmostEqual(h1.rrf_score, h2.rrf_score, places=10)
            self.assertEqual(h1.lexical_rank, h2.lexical_rank)
            self.assertEqual(h1.semantic_rank, h2.semantic_rank)

    def test_pre_retrieval_pruning_excludes_abolished_and_other_ports(self) -> None:
        res = self.matcher.search(
            HybridSearchRequest(
                query_text="车载激光雷达 905nm VCSEL 光学模组 IGBT 8541.2900",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts="2026-05-15T10:00:00Z",
            )
        )
        hit_ids = {h.ruling_id for h in res.hits}
        # 已废止裁定和深圳/宁波关区裁定均不得进入候选集
        self.assertNotIn("GACC-2023-0101", hit_ids)
        self.assertNotIn("GACC-2024-0510", hit_ids)
        self.assertNotIn("SZ5300-2025-0412", hit_ids)
        self.assertNotIn("NB3100-2025-0620", hit_ids)
        self.assertGreaterEqual(res.pruned_by_abolish_count, 2)
        self.assertGreaterEqual(res.pruned_by_acl_count, 2)

    def test_abolish_update_invalidates_retrieval_cache(self) -> None:
        """废止链发生变更后，chain_version_digest 改变并触发旧检索缓存立即失效。"""
        req = HybridSearchRequest(
            query_text="锂电涂布产线 伺服驱动器 直流24V 不锈钢防尘壳体",
            broker_firm_id="BRK-SH-HAIGANG",
            customs_district="SH-2200",
            query_ts="2026-06-15T10:00:00Z",
        )
        first = self.matcher.search(req)
        second = self.matcher.search(req)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(first.hits[0].ruling_id, "SH2200-2025-0318")

        # 触发废止替代事件
        evt = json.loads((SAMPLE_DIR / "abolish_update_events.json").read_text(encoding="utf-8"))["events"][0]
        self.chain.abolish_ruling(
            ruling_id=evt["target_ruling_id"],
            expected_version=int(evt["expected_version"]),
            abolished_at=evt["abolished_at"],
            successor_ruling=evt["successor_ruling"],
        )

        third = self.matcher.search(req)
        self.assertFalse(third.cache_hit)
        self.assertGreaterEqual(third.cache_invalidation_count, 1)
        self.assertNotEqual(first.chain_version_digest, third.chain_version_digest)
        self.assertEqual(third.hits[0].ruling_id, "SH2200-2026-0601")
        self.assertNotIn("SH2200-2025-0318", {h.ruling_id for h in third.hits})

    def test_acl_revocation_also_invalidates_retrieval_cache(self) -> None:
        req = HybridSearchRequest(
            query_text="伺服驱动器 PWM CANopen",
            broker_firm_id="BRK-SH-HAIGANG",
            customs_district="SH-2200",
            query_ts="2026-05-15T10:00:00Z",
        )
        r1 = self.matcher.search(req)
        self.assertGreater(len(r1.hits), 0)
        self.acl.revoke_grant("ACL-SH-001")
        r2 = self.matcher.search(req)
        self.assertFalse(r2.cache_hit)
        self.assertEqual(len(r2.hits), 0)
        self.assertNotEqual(r1.acl_epoch_digest, r2.acl_epoch_digest)

    def test_best_section_offsets_slice_raw_text_verbatim(self) -> None:
        res = self.matcher.search(
            HybridSearchRequest(
                query_text="聚乙烯 氧化铝 陶瓷涂覆 锂电池隔膜 3921.1990",
                broker_firm_id="BRK-SZ-YANTIAN",
                customs_district="SZ-5300",
                query_ts="2026-05-15T10:00:00Z",
            )
        )
        self.assertEqual(res.hits[0].ruling_id, "GACC-2025-0705")
        hit = res.hits[0]
        self.assertEqual(
            hit.raw_text[hit.best_section_start : hit.best_section_end],
            hit.best_section_excerpt,
        )

    def test_non_positive_channel_scale_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.matcher.search(
                HybridSearchRequest(
                    query_text="IGBT",
                    broker_firm_id="BRK-SH-HAIGANG",
                    customs_district="SH-2200",
                    query_ts="2026-05-15T10:00:00Z",
                    lexical_scale=0.0,
                    use_cache=False,
                )
            )


if __name__ == "__main__":
    unittest.main()
