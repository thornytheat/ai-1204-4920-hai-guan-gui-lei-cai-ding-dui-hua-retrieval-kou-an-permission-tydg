"""端到端集成测试：覆盖全链路咨询、废止失效联动、CLI demo/degraded 与 HTTP API dispatch。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tariff_rag_engine.api import TariffApiRouter, dispatch
from tariff_rag_engine.customs_rag_ledger import CustomsRagLedgerService

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class TestEndToEndTariffRag(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.export_dir = Path(self._tmp.name) / "exports"
        self.service = CustomsRagLedgerService(db_path=self.db_path)
        self.service.seed_from_sample_dir(SAMPLE_DIR)
        self.router = TariffApiRouter(
            service=self.service,
            sample_dir=SAMPLE_DIR,
            export_dir=self.export_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_pipeline_consult_abolish_cache_invalidation_and_reconsult(self) -> None:
        consults = json.loads((SAMPLE_DIR / "broker_consultations.json").read_text(encoding="utf-8"))["consultations"]
        servo_req = dict(consults[1])
        servo_req["query_ts"] = "2026-06-15T10:00:00Z"

        # 废止前查询命中旧版上海伺服预裁定
        s1 = self.service.consult_and_record(servo_req)
        self.assertEqual(s1.primary_ruling_id, "SH2200-2025-0318")
        self.assertEqual(s1.resolved_hs_code, "8504.4099")
        self.assertFalse(s1.cache_hit)

        # 二次同查询命中缓存
        s2 = self.service.consult_and_record(servo_req)
        self.assertTrue(s2.cache_hit)

        # 通过 API 执行废止并发布 2026 修订版
        evt = json.loads((SAMPLE_DIR / "abolish_update_events.json").read_text(encoding="utf-8"))["events"][0]
        status, body = dispatch(
            "POST",
            "/api/rulings/abolish",
            {
                "ruling_id": evt["target_ruling_id"],
                "expected_version": evt["expected_version"],
                "abolished_at": evt["abolished_at"],
                "successor_ruling": evt["successor_ruling"],
            },
            router=self.router,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["successor_ruling"]["ruling_id"], "SH2200-2026-0601")

        # 废止后再次查询，缓存已失效并自动切换至 8504.4091
        s3 = self.service.consult_and_record(servo_req)
        self.assertFalse(s3.cache_hit)
        self.assertEqual(s3.primary_ruling_id, "SH2200-2026-0601")
        self.assertEqual(s3.resolved_hs_code, "8504.4091")

    def test_http_dispatch_healthz_routes_and_domain_endpoints(self) -> None:
        code, health = dispatch("GET", "/healthz", None, router=self.router)
        self.assertEqual(code, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["journal_mode"], "wal")

        code, routes = dispatch("GET", "/routes", None, router=self.router)
        self.assertEqual(code, 200)
        route_paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/consult", route_paths)
        self.assertIn("/api/rulings/abolish", route_paths)

        code, rulings = dispatch("GET", "/api/rulings", None, router=self.router)
        self.assertEqual(code, 200)
        self.assertGreaterEqual(rulings["count"], 7)

        code, grants = dispatch("GET", "/api/acl/grants", None, router=self.router)
        self.assertEqual(code, 200)
        self.assertGreaterEqual(grants["count"], 5)

    def test_http_dispatch_consult_ledger_and_atomic_export(self) -> None:
        code, resp = dispatch(
            "POST",
            "/api/consult",
            {
                "session_id": "HTTP-S-001",
                "broker_firm_id": "BRK-SZ-YANTIAN",
                "customs_district": "SZ-5300",
                "query_ts": "2026-05-15T10:00:00Z",
                "turns": [
                    {
                        "turn_index": 1,
                        "speaker": "broker",
                        "text": "深圳关区进口车载半固态激光雷达 905nm VCSEL 光学模组，归哪个税号？",
                    }
                ],
            },
            router=self.router,
        )
        self.assertEqual(code, 200)
        self.assertEqual(resp["reply_slip"]["resolved_hs_code"], "9013.8090")
        self.assertEqual(resp["reply_slip"]["primary_ruling_id"], "SZ5300-2025-0412")

        code, led = dispatch("GET", "/api/ledger?limit=10", None, router=self.router)
        self.assertEqual(code, 200)
        self.assertEqual(led["count"], 1)

        code, exp = dispatch(
            "POST",
            "/api/ledger/export",
            {"filename": "api_ledger.json"},
            router=self.router,
        )
        self.assertEqual(code, 200)
        self.assertTrue(Path(exp["export"]["export_path"]).is_file())

    def test_http_dispatch_rejects_stale_abolish_with_409(self) -> None:
        code, err = dispatch(
            "POST",
            "/api/rulings/abolish",
            {
                "ruling_id": "GACC-2023-0101",
                "expected_version": 99,
                "abolished_at": "2026-05-01T00:00:00Z",
            },
            router=self.router,
        )
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "StaleRulingVersionError")

    def test_cli_demo_command_emits_valid_structured_json(self) -> None:
        env = {"PYTHONPATH": str(PROJECT_ROOT / "src")}
        proc = subprocess.run(
            [sys.executable, "-m", "tariff_rag_engine.cli", "demo"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "demo")
        self.assertEqual(payload["abolish_transition"]["post_abolish_hs_code"], "8504.4091")
        self.assertTrue(payload["cache_hit_verification"]["cache_hit"])
        self.assertFalse(payload["abolish_transition"]["post_abolish_cache_hit"])

    def test_cli_degraded_command_emits_all_trap_verifications(self) -> None:
        env = {"PYTHONPATH": str(PROJECT_ROOT / "src")}
        proc = subprocess.run(
            [sys.executable, "-m", "tariff_rag_engine.cli", "degraded"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "degraded")
        diag = payload["diagnostics"]
        self.assertTrue(diag["cyclic_abolish_chain"]["blocked"])
        self.assertTrue(diag["effective_window_overlap"]["blocked"])
        self.assertTrue(diag["stale_optimistic_commit"]["blocked"])
        self.assertEqual(diag["ood_unrelated_query"]["decision_status"], "ABSTAIN_OOD")
        self.assertTrue(diag["channel_scale_distortion_300x"]["order_invariant"])
        self.assertEqual(diag["mixed_fullwidth_unicode_offset"]["max_offset_drift"], 0)


if __name__ == "__main__":
    unittest.main()
