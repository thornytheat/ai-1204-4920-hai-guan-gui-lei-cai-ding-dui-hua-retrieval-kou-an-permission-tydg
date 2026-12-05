"""M3 port_scope_acl_gate 独立单元测试（含  半开授权窗口边界核验）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase
from tariff_rag_engine.port_scope_acl_gate import (
    BrokerPrincipal,
    InvalidGrantWindowError,
    PortAclGrant,
    PortScopeAclGateService,
    RulingScopeDescriptor,
)


class TestPortScopeAclGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = RulingWalDatabase(Path(self._tmp.name) / "acl.sqlite3")
        self.acl = PortScopeAclGateService(self.db)
        self.acl.register_grant(
            PortAclGrant(
                grant_id="G-SH-01",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                allowed_scopes=("GLOBAL", "SH-2200"),
                valid_from="2025-01-01T00:00:00Z",
                valid_until="2026-01-01T00:00:00Z",
            )
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_left_boundary_inclusive_right_boundary_exclusive(self) -> None:
        """半开区间 [valid_from, valid_until) 左闭放行、右开精确拒访。"""
        principal = BrokerPrincipal("BRK-SH-HAIGANG", "SH-2200")
        cand = [RulingScopeDescriptor("R-GLOBAL", "GLOBAL")]

        # 精确命中 valid_from -> 放行
        at_start = self.acl.prune_candidates_before_retrieval(
            principal, cand, "2025-01-01T00:00:00Z"
        )
        self.assertEqual(at_start.authorized_ruling_ids, ("R-GLOBAL",))

        # 精确命中 valid_until -> 过期拒访（右开）
        at_end = self.acl.prune_candidates_before_retrieval(
            principal, cand, "2026-01-01T00:00:00Z"
        )
        self.assertEqual(at_end.authorized_ruling_ids, ())
        self.assertEqual(at_end.decisions[0].reason_code, "EXPIRED_AT_RIGHT_BOUNDARY")

        # 早于 valid_from -> 未生效拒访
        before_start = self.acl.prune_candidates_before_retrieval(
            principal, cand, "2024-12-31T23:59:59Z"
        )
        self.assertEqual(before_start.authorized_ruling_ids, ())
        self.assertEqual(before_start.decisions[0].reason_code, "NOT_YET_EFFECTIVE")

    def test_cross_port_ruling_pruned_before_retrieval(self) -> None:
        principal = BrokerPrincipal("BRK-SH-HAIGANG", "SH-2200")
        candidates = [
            RulingScopeDescriptor("GACC-01", "GLOBAL"),
            RulingScopeDescriptor("SH-01", "SH-2200", ("BRK-SH-HAIGANG",)),
            RulingScopeDescriptor("SZ-01", "SZ-5300", ("BRK-SZ-YANTIAN",)),
        ]
        summary = self.acl.prune_candidates_before_retrieval(
            principal, candidates, "2025-06-01T00:00:00Z"
        )
        self.assertEqual(summary.authorized_ruling_ids, ("GACC-01", "SH-01"))
        self.assertEqual(summary.pruned_ruling_ids, ("SZ-01",))

    def test_broker_firm_whitelist_blocks_same_port_unlisted_firm(self) -> None:
        principal = BrokerPrincipal("BRK-SH-HAIGANG", "SH-2200")
        restricted = [
            RulingScopeDescriptor("SH-PRIV", "SH-2200", ("BRK-SH-OTHER",)),
        ]
        summary = self.acl.prune_candidates_before_retrieval(
            principal, restricted, "2025-06-01T00:00:00Z"
        )
        self.assertEqual(summary.authorized_ruling_ids, ())
        self.assertEqual(summary.decisions[0].reason_code, "BROKER_FIRM_NOT_AUTHORIZED")

    def test_revoke_grant_mutates_acl_epoch_digest_and_denies(self) -> None:
        before_digest = self.acl.current_acl_epoch_digest()
        revoked = self.acl.revoke_grant("G-SH-01")
        self.assertTrue(revoked)
        after_digest = self.acl.current_acl_epoch_digest()
        self.assertNotEqual(before_digest, after_digest)
        summary = self.acl.prune_candidates_before_retrieval(
            BrokerPrincipal("BRK-SH-HAIGANG", "SH-2200"),
            [RulingScopeDescriptor("GACC-01", "GLOBAL")],
            "2025-06-01T00:00:00Z",
        )
        self.assertEqual(summary.authorized_ruling_ids, ())
        self.assertEqual(summary.decisions[0].reason_code, "GRANT_REVOKED")

    def test_inverted_or_zero_length_grant_window_rejected(self) -> None:
        with self.assertRaises(InvalidGrantWindowError):
            self.acl.register_grant(
                PortAclGrant(
                    grant_id="G-BAD",
                    broker_firm_id="BRK-X",
                    customs_district="SH-2200",
                    allowed_scopes=("GLOBAL",),
                    valid_from="2026-01-01T00:00:00Z",
                    valid_until="2026-01-01T00:00:00Z",
                )
            )

    def test_sqlite_wal_mode_enabled_for_acl_persistence(self) -> None:
        self.assertEqual(self.db.journal_mode(), "wal")
        self.assertEqual(len(self.acl.list_grants()), 1)


if __name__ == "__main__":
    unittest.main()
