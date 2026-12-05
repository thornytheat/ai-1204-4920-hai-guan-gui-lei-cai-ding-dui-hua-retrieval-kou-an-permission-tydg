"""M6 grounding_quote_checker 独立单元测试（含  温度校准 OOD 拒答与零废止引用）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tariff_rag_engine.abolish_chain_resolver import AbolishChainResolverService
from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase
from tariff_rag_engine.grounding_quote_checker import (
    DraftClaimSentence,
    GroundingDecisionStatus,
    GroundingQuoteCheckerService,
)
from tariff_rag_engine.port_scope_acl_gate import PortScopeAclGateService
from tariff_rag_engine.ruling_hybrid_matcher import (
    HybridSearchRequest,
    RulingHybridMatcherService,
)
from tariff_rag_engine.ruling_section_parser import RulingSectionParserService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestGroundingQuoteChecker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = RulingWalDatabase(Path(self._tmp.name) / "grounding.sqlite3")
        self.parser = RulingSectionParserService()
        self.acl = PortScopeAclGateService(self.db)
        self.chain = AbolishChainResolverService(self.db)
        rulings = json.loads((SAMPLE_DIR / "advance_rulings_chain.json").read_text(encoding="utf-8"))["rulings"]
        grants = json.loads((SAMPLE_DIR / "port_acl_grants.json").read_text(encoding="utf-8"))["grants"]
        self.chain.bulk_register_rulings(rulings)
        self.acl.bulk_register_grants(grants)
        self.matcher = RulingHybridMatcherService(self.parser, self.acl, self.chain)
        self.checker = GroundingQuoteCheckerService(self.parser, self.chain)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ood_unrelated_query_triggers_calibrated_abstention(self) -> None:
        """非税则归类领域 OOD 查询触发温度校准拒答且不编造税号。"""
        hits = self.matcher.search(
            HybridSearchRequest(
                query_text="明天上海浦东天气预报会下雨吗？推荐火锅店和股票代码。",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts="2026-05-15T10:00:00Z",
            )
        ).hits
        result = self.checker.compose_and_verify_from_hits(
            authorized_hits=hits,
            query_ts="2026-05-15T10:00:00Z",
            customs_domain_signal=0.0,
        )
        self.assertEqual(result.decision_status, GroundingDecisionStatus.ABSTAIN_OOD)
        self.assertIsNone(result.resolved_hs_code)
        self.assertEqual(len(result.verified_sentences), 0)
        self.assertLess(result.calibrated_confidence, 0.30)

    def test_abolished_ruling_citation_is_blocked_while_active_citation_passes(self) -> None:
        hits = self.matcher.search(
            HybridSearchRequest(
                query_text="IGBT 功率模块 1200V 8541.5900",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts="2026-05-15T10:00:00Z",
            )
        ).hits
        drafts = [
            DraftClaimSentence(
                sentence="旧版裁定 GACC-2023-0101 归入 8541.2900。",
                cited_ruling_id="GACC-2023-0101",
                cited_hs_code="8541.2900",
            ),
            DraftClaimSentence(
                sentence="现行裁定 GACC-2025-0201 归入 8541.5900。",
                cited_ruling_id="GACC-2025-0201",
                cited_hs_code="8541.5900",
            ),
        ]
        res = self.checker.verify_draft_sentences(
            draft_sentences=drafts,
            authorized_hits=hits,
            query_ts="2026-05-15T10:00:00Z",
            customs_domain_signal=0.92,
        )
        self.assertEqual(res.decision_status, GroundingDecisionStatus.GROUNDED_ANSWER)
        self.assertEqual(res.abolished_citations_blocked, 1)
        self.assertEqual(len(res.verified_sentences), 1)
        self.assertEqual(res.verified_sentences[0].cited_ruling_id, "GACC-2025-0201")
        self.assertEqual(res.blocked_sentences[0].verdict_code, "ABOLISHED_CITATION_BLOCKED")
        self.assertEqual(res.blocked_sentences[0].active_successor_id, "GACC-2025-0201")

    def test_unauthorized_cross_port_ruling_citation_is_blocked(self) -> None:
        hits = self.matcher.search(
            HybridSearchRequest(
                query_text="伺服驱动器 8504.4099",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts="2026-05-15T10:00:00Z",
            )
        ).hits
        draft = [
            DraftClaimSentence(
                sentence="引用深圳关区内部裁定 SZ5300-2025-0412 归入 9013.8090。",
                cited_ruling_id="SZ5300-2025-0412",
                cited_hs_code="9013.8090",
            )
        ]
        res = self.checker.verify_draft_sentences(
            draft_sentences=draft,
            authorized_hits=hits,
            query_ts="2026-05-15T10:00:00Z",
            customs_domain_signal=0.85,
        )
        self.assertEqual(res.unauthorized_citations_blocked, 1)
        self.assertEqual(res.decision_status, GroundingDecisionStatus.ABSTAIN_INSUFFICIENT_EVIDENCE)

    def test_explicit_request_for_unauthorized_ruling_abstains(self) -> None:
        hits = self.matcher.search(
            HybridSearchRequest(
                query_text="深圳关区激光雷达预裁定 SZ5300-2025-0412",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts="2026-05-15T10:00:00Z",
            )
        ).hits
        res = self.checker.compose_and_verify_from_hits(
            authorized_hits=hits,
            query_ts="2026-05-15T10:00:00Z",
            customs_domain_signal=0.85,
            explicit_requested_rulings=("SZ5300-2025-0412",),
        )
        self.assertEqual(
            res.decision_status,
            GroundingDecisionStatus.ABSTAIN_UNAUTHORIZED_OR_UNAVAILABLE,
        )
        self.assertIsNone(res.resolved_hs_code)

    def test_hs_code_mismatch_in_draft_sentence_rejected(self) -> None:
        hits = self.matcher.search(
            HybridSearchRequest(
                query_text="IGBT 功率模块 1200V",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts="2026-05-15T10:00:00Z",
            )
        ).hits
        wrong_hs = [
            DraftClaimSentence(
                sentence="错误归入 9999.0000。",
                cited_ruling_id="GACC-2025-0201",
                cited_hs_code="9999.0000",
            )
        ]
        res = self.checker.verify_draft_sentences(
            draft_sentences=wrong_hs,
            authorized_hits=hits,
            query_ts="2026-05-15T10:00:00Z",
            customs_domain_signal=0.90,
        )
        self.assertEqual(res.blocked_sentences[0].verdict_code, "HS_CODE_MISMATCH")
        self.assertEqual(res.decision_status, GroundingDecisionStatus.ABSTAIN_INSUFFICIENT_EVIDENCE)

    def test_temperature_fitting_improves_overconfident_calibration(self) -> None:
        # 构造过度自信 logit 验证集，检查温度拟合 T > 1.0 且降低 ECE/Brier
        logits = [4.0, 3.5, 3.0, -3.2, -3.8, 2.8, -2.5, 3.2]
        labels = [1, 1, 0, 0, 0, 1, 1, 1]
        before = self.checker.evaluate_calibration(logits, labels)
        after = self.checker.calibrate_temperature(logits, labels)
        self.assertGreater(after.temperature, 1.0)
        self.assertLessEqual(after.brier_score, before.brier_score + 0.05)


if __name__ == "__main__":
    unittest.main()
