"""HTTP API 受理口径回归：回执、同编号覆盖拒收、恢复、撤回复权与历史查询。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tariff_rag_engine.api import TariffApiRouter, dispatch
from tariff_rag_engine.customs_rag_ledger import CustomsRagLedgerService

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class TestApiAcceptanceReceipts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.service = CustomsRagLedgerService(db_path=Path(self._tmp.name) / "api.sqlite3")
        self.service.seed_from_sample_dir(SAMPLE_DIR)
        self.router = TariffApiRouter(
            service=self.service,
            sample_dir=SAMPLE_DIR,
            export_dir=Path(self._tmp.name) / "exports",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_register_returns_receipt_with_version_and_retrievability(self) -> None:
        payload = {
            "ruling_id": "NEW-0001",
            "ruling_family_key": "FAM-NEW",
            "hs_code": "8481.8040",
            "title": "新登记裁定",
            "port_scope": "GLOBAL",
            "allowed_broker_firms": [],
            "effective_from": "2026-01-01T00:00:00Z",
            "status": "ACTIVE",
            "raw_text": "【归类决定】税则号列 8481.8040。",
            "probe_query_ts": "2026-06-01T00:00:00Z",
        }
        status, body = dispatch("POST", "/api/rulings", payload, router=self.router)
        self.assertEqual(status, 201)
        receipt = body["receipt"]
        self.assertTrue(receipt["accepted"])
        self.assertEqual(receipt["final_version"], 1)
        self.assertTrue(receipt["retrievable"])
        self.assertEqual(receipt["retrieval_verdict"], "ACTIVE_EFFECTIVE")

    def test_reregistering_abolished_id_is_409_with_rejection_receipt(self) -> None:
        # 先废止 GACC-2023-0101 之后以同编号 ACTIVE 重提
        status, body = dispatch(
            "POST",
            "/api/rulings",
            {
                "ruling_id": "GACC-2023-0101",
                "ruling_family_key": "FAM-IGBT-MODULE",
                "hs_code": "8541.2900",
                "title": "旧版IGBT模块裁定",
                "port_scope": "GLOBAL",
                "allowed_broker_firms": [],
                "effective_from": "2023-01-01T00:00:00Z",
                "effective_until": "2025-01-01T00:00:00Z",
                "status": "ACTIVE",
                "raw_text": "重提旧版",
            },
            router=self.router,
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "RulingIdentifierConflictError")
        self.assertFalse(body["receipt"]["accepted"])
        self.assertEqual(body["receipt"]["rejection_code"], "IDENTIFIER_ALREADY_EXISTS")
        # 状态未被改回 ACTIVE
        _, rulings = dispatch("GET", "/api/rulings", None, router=self.router)
        target = next(r for r in rulings["rulings"] if r["ruling_id"] == "GACC-2023-0101")
        self.assertEqual(target["status"], "ABOLISHED")

    def test_dangling_supersession_target_is_422(self) -> None:
        status, body = dispatch(
            "POST",
            "/api/rulings",
            {
                "ruling_id": "GHOST-0001",
                "ruling_family_key": "FAM-GHOST",
                "hs_code": "8481.8040",
                "title": "指向不存在裁定的登记",
                "port_scope": "GLOBAL",
                "allowed_broker_firms": [],
                "effective_from": "2026-01-01T00:00:00Z",
                "status": "ACTIVE",
                "superseded_by": "NO-SUCH-RULING",
                "raw_text": "【归类决定】8481.8040",
            },
            router=self.router,
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"], "SupersessionTargetNotFoundError")

    def test_abolish_then_restore_round_trip_keeps_history(self) -> None:
        evt_status, evt = dispatch(
            "POST",
            "/api/rulings/abolish",
            {
                "ruling_id": "SH2200-2025-0318",
                "expected_version": 1,
                "abolished_at": "2026-06-01T00:00:00Z",
                "successor_ruling": {
                    "ruling_id": "SH2200-2026-0601",
                    "ruling_family_key": "FAM-SH-SERVO-CTRL",
                    "hs_code": "8504.4091",
                    "title": "2026修订版",
                    "port_scope": "SH-2200",
                    "allowed_broker_firms": ["BRK-SH-HAIGANG"],
                    "effective_from": "2026-06-01T00:00:00Z",
                    "status": "ACTIVE",
                    "raw_text": "【归类决定】8504.4091",
                },
                "probe_query_ts": "2026-08-01T00:00:00Z",
            },
            router=self.router,
        )
        self.assertEqual(evt_status, 200)
        self.assertFalse(evt["receipt"]["retrievable"])
        self.assertEqual(evt["receipt"]["active_successor_id"], "SH2200-2026-0601")

        # 取代替代裁定后恢复旧裁定：先废止新裁定，再恢复旧裁定
        dispatch(
            "POST",
            "/api/rulings/abolish",
            {"ruling_id": "SH2200-2026-0601", "expected_version": 1, "abolished_at": "2026-09-01T00:00:00Z"},
            router=self.router,
        )
        status, restored = dispatch(
            "POST",
            "/api/rulings/restore",
            {
                "ruling_id": "SH2200-2025-0318",
                "expected_version": 2,
                "probe_query_ts": "2026-08-01T00:00:00Z",
            },
            router=self.router,
        )
        self.assertEqual(status, 200)
        self.assertTrue(restored["receipt"]["retrievable"])

        _, history = dispatch(
            "GET", "/api/rulings/history?ruling_id=SH2200-2025-0318", None, router=self.router
        )
        types = [e["event_type"] for e in history["events"]]
        self.assertIn("ABOLISHED", types)
        self.assertIn("RESTORED", types)

    def test_revoked_grant_reregistration_is_409_and_restore_route_works(self) -> None:
        status, revoked = dispatch(
            "POST", "/api/acl/revoke", {"grant_id": "ACL-SH-001"}, router=self.router
        )
        self.assertEqual(status, 200)
        self.assertTrue(revoked["receipt"]["accepted"])
        self.assertEqual(revoked["receipt"]["outcome"], "REVOKED")
        self.assertFalse(revoked["receipt"]["retrievable"])

        grant_payload = {
            "grant_id": "ACL-SH-001",
            "broker_firm_id": "BRK-SH-HAIGANG",
            "customs_district": "SH-2200",
            "allowed_scopes": ["GLOBAL", "SH-2200"],
            "valid_from": "2025-01-01T00:00:00Z",
            "valid_until": "2027-01-01T00:00:00Z",
        }
        status, body = dispatch("POST", "/api/acl/grants", grant_payload, router=self.router)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "RevokedGrantReRegistrationError")
        self.assertEqual(
            body["receipt"]["rejection_code"], "GRANT_REVOKED_REQUIRES_EXPLICIT_RESTORE"
        )

        status, restored = dispatch(
            "POST",
            "/api/acl/restore",
            {"grant_id": "ACL-SH-001", "probe_query_ts": "2026-05-15T10:00:00Z"},
            router=self.router,
        )
        self.assertEqual(status, 200)
        self.assertTrue(restored["receipt"]["retrievable"])

        _, history = dispatch(
            "GET", "/api/acl/history?grant_id=ACL-SH-001", None, router=self.router
        )
        self.assertIn("REVOKED", [e["event_type"] for e in history["events"]])

    def test_concurrent_acl_revision_stale_submit_is_409(self) -> None:
        first_status, _ = dispatch(
            "POST",
            "/api/acl/grants",
            {
                "grant_id": "ACL-NB-001",
                "broker_firm_id": "BRK-NB-BEILUN",
                "customs_district": "NB-3100",
                "allowed_scopes": ["GLOBAL", "NB-3100", "SH-2200"],
                "valid_from": "2025-06-01T00:00:00Z",
                "valid_until": "2026-12-31T00:00:00Z",
                "expected_revision": 1,
            },
            router=self.router,
        )
        self.assertEqual(first_status, 201)
        status, body = dispatch(
            "POST",
            "/api/acl/grants",
            {
                "grant_id": "ACL-NB-001",
                "broker_firm_id": "BRK-NB-BEILUN",
                "customs_district": "NB-3100",
                "allowed_scopes": ["GLOBAL"],
                "valid_from": "2025-06-01T00:00:00Z",
                "valid_until": "2026-12-31T00:00:00Z",
                "expected_revision": 1,
            },
            router=self.router,
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "StaleAclRevisionError")


if __name__ == "__main__":
    unittest.main()
