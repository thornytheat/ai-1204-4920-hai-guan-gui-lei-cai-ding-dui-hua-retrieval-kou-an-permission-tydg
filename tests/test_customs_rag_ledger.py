"""M7 customs_rag_ledger 独立单元测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tariff_rag_engine.customs_rag_ledger import (
    CustomsRagLedgerService,
    LedgerLeakageViolationError,
)
from tariff_rag_engine.customs_rag_ledger.reply_audit_recorder import (
    verify_zero_leakage_invariants,
)
from tariff_rag_engine.grounding_quote_checker import VerifiedSentenceQuote
from tariff_rag_engine.port_scope_acl_gate import BrokerPrincipal

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestCustomsRagLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ledger.sqlite3"
        self.service = CustomsRagLedgerService(db_path=self.db_path)
        self.service.seed_from_sample_dir(SAMPLE_DIR)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_consult_and_record_persists_signed_slip_with_zero_leakage(self) -> None:
        consults = json.loads((SAMPLE_DIR / "broker_consultations.json").read_text(encoding="utf-8"))["consultations"]
        slip = self.service.consult_and_record(consults[0])
        self.assertEqual(slip.decision_status, "GROUNDED_ANSWER")
        self.assertEqual(slip.resolved_hs_code, "8541.5900")
        self.assertEqual(slip.primary_ruling_id, "GACC-2025-0201")
        self.assertTrue(slip.zero_abolished_leakage)
        self.assertTrue(slip.zero_unauthorized_leakage)
        self.assertTrue(self.service.verify_slip_integrity(slip.reply_id))

        loaded = self.service.get_reply_slip(slip.reply_id)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.reply_signature, slip.reply_signature)

    def test_atomic_json_export_produces_valid_verifiable_bundle(self) -> None:
        consults = json.loads((SAMPLE_DIR / "broker_consultations.json").read_text(encoding="utf-8"))["consultations"]
        for req in consults:
            self.service.consult_and_record(req)
        export_file = Path(self._tmp.name) / "out" / "ledger_bundle.json"
        summary = self.service.export_ledger_json(export_file)
        self.assertEqual(summary.record_count, 3)
        self.assertTrue(export_file.is_file())
        parsed = json.loads(export_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["record_count"], 3)
        self.assertEqual(parsed["bundle_digest"], summary.bundle_digest)

    def test_zero_leakage_gate_blocks_abolished_citation_injection(self) -> None:
        bad_quote = VerifiedSentenceQuote(
            sentence="错误放行旧裁定",
            cited_ruling_id="GACC-2023-0101",
            cited_hs_code="8541.2900",
            verified=True,
            verdict_code="VERIFIED_ACTIVE_CITATION",
            span_start=0,
            span_end=10,
            quote_excerpt="8541.2900",
            ruling_status_at_query="ACTIVE_EFFECTIVE",
            port_scope="GLOBAL",
        )
        with self.assertRaises(LedgerLeakageViolationError):
            verify_zero_leakage_invariants(
                principal=BrokerPrincipal("BRK-SH-HAIGANG", "SH-2200"),
                query_ts="2026-05-15T10:00:00Z",
                verified_citations=[bad_quote],
                acl_service=self.service.acl,
                chain_service=self.service.chain,
            )

    def test_zero_leakage_gate_blocks_cross_port_ruling_injection(self) -> None:
        unauth_quote = VerifiedSentenceQuote(
            sentence="越权引用深圳关区裁定",
            cited_ruling_id="SZ5300-2025-0412",
            cited_hs_code="9013.8090",
            verified=True,
            verdict_code="VERIFIED_ACTIVE_CITATION",
            span_start=0,
            span_end=10,
            quote_excerpt="9013.8090",
            ruling_status_at_query="ACTIVE_EFFECTIVE",
            port_scope="SZ-5300",
        )
        with self.assertRaises(LedgerLeakageViolationError):
            verify_zero_leakage_invariants(
                principal=BrokerPrincipal("BRK-SH-HAIGANG", "SH-2200"),
                query_ts="2026-05-15T10:00:00Z",
                verified_citations=[unauth_quote],
                acl_service=self.service.acl,
                chain_service=self.service.chain,
            )

    def test_list_reply_slips_respects_limit_and_descending_order(self) -> None:
        consults = json.loads((SAMPLE_DIR / "broker_consultations.json").read_text(encoding="utf-8"))["consultations"]
        for req in consults:
            self.service.consult_and_record(req)
        limited = self.service.list_reply_slips(limit=2)
        self.assertEqual(len(limited), 2)

    def test_degraded_diagnostics_bundle_passes_all_eight_checks(self) -> None:
        diag = self.service.run_degraded_diagnostics(SAMPLE_DIR)
        self.assertTrue(diag["cyclic_abolish_chain"]["blocked"])
        self.assertTrue(diag["effective_window_overlap"]["blocked"])
        self.assertTrue(diag["stale_optimistic_commit"]["blocked"])
        self.assertEqual(diag["abolished_citation_trap"]["abolished_citations_blocked"], 1)
        self.assertEqual(diag["ood_unrelated_query"]["decision_status"], "ABSTAIN_OOD")
        self.assertTrue(diag["channel_scale_distortion_300x"]["order_invariant"])
        self.assertEqual(diag["mixed_fullwidth_unicode_offset"]["max_offset_drift"], 0)
        self.assertEqual(diag["cross_port_unauthorized_probe"]["boundary_authorized_count"], 0)


if __name__ == "__main__":
    unittest.main()
