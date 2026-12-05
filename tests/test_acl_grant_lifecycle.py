"""M3 口岸授权编号生命周期受理口径回归测试。

覆盖：
- 撤回的授权再登记不得悄悄恢复，必须显式复权；
- 两笔改权并发时旧版本按修订号被拦下；
- 授权修订/撤回/复权历史版本全部保留；
- 每次提交返回受理回执（受理结果、最终修订号、授权检索可达性）。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase
from tariff_rag_engine.port_scope_acl_gate import (
    BrokerPrincipal,
    PortAclGrant,
    PortScopeAclGateService,
    RevokedGrantReRegistrationError,
    RulingScopeDescriptor,
    StaleAclRevisionError,
)


def _grant(**overrides) -> PortAclGrant:
    base = dict(
        grant_id="G-1",
        broker_firm_id="BRK-SH-HAIGANG",
        customs_district="SH-2200",
        allowed_scopes=("GLOBAL", "SH-2200"),
        valid_from="2025-01-01T00:00:00Z",
        valid_until="2027-01-01T00:00:00Z",
    )
    base.update(overrides)
    return PortAclGrant(**base)


class TestAclGrantLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = RulingWalDatabase(Path(self._tmp.name) / "acl_lifecycle.sqlite3")
        self.acl = PortScopeAclGateService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _authorized(self, query_ts: str = "2025-06-01T00:00:00Z") -> tuple[str, ...]:
        summary = self.acl.prune_candidates_before_retrieval(
            BrokerPrincipal("BRK-SH-HAIGANG", "SH-2200"),
            [RulingScopeDescriptor("R-GLOBAL", "GLOBAL")],
            query_ts,
        )
        return summary.authorized_ruling_ids

    def test_reregistration_of_revoked_grant_cannot_silently_restore(self) -> None:
        self.acl.register_grant(_grant())
        self.assertTrue(self.acl.revoke_grant("G-1"))

        with self.assertRaises(RevokedGrantReRegistrationError):
            self.acl.register_grant(_grant())
        self.assertEqual(self._authorized(), ())
        persisted = self.acl.list_grants()[0]
        self.assertTrue(persisted.revoked)

    def test_explicit_restore_reuses_window_and_keeps_revocation_history(self) -> None:
        self.acl.register_grant(_grant())
        self.acl.revoke_grant("G-1")
        result = self.acl.restore_grant_with_receipt("G-1", probe_query_ts="2025-06-01T00:00:00Z")
        assert result.grant is not None
        self.assertFalse(result.grant.revoked)
        self.assertTrue(result.receipt.retrievable)
        self.assertEqual(self._authorized(), ("R-GLOBAL",))

        events = self.acl.list_grant_history("G-1")
        types = [e["event_type"] for e in events]
        self.assertIn("REGISTERED", types)
        self.assertIn("REVOKED", types)
        self.assertIn("RESTORED", types)
        # 历史中保留被撤回的版本快照
        self.assertTrue(any(e["snapshot"]["revoked"] for e in events))

    def test_concurrent_grant_revision_stale_submit_rejected(self) -> None:
        self.acl.register_grant(_grant())  # revision 1
        first = self.acl.register_grant_with_receipt(
            _grant(allowed_scopes=("GLOBAL", "SH-2200", "NB-3100")), expected_revision=1
        )
        assert first.grant is not None
        self.assertEqual(first.grant.revision, 2)

        with self.assertRaises(StaleAclRevisionError) as ctx:
            self.acl.register_grant_with_receipt(
                _grant(allowed_scopes=("GLOBAL",)), expected_revision=1
            )
        self.assertEqual(ctx.exception.actual_revision, 2)

    def test_exact_re_registration_is_idempotent(self) -> None:
        first = self.acl.register_grant_with_receipt(_grant()).grant
        second = self.acl.register_grant_with_receipt(_grant())
        assert first is not None and second.grant is not None
        self.assertEqual(second.receipt.outcome, "IDEMPOTENT_NOOP")
        self.assertEqual(second.grant.revision, first.revision)

    def test_revocation_requires_matching_revision_when_provided(self) -> None:
        self.acl.register_grant(_grant())
        with self.assertRaises(StaleAclRevisionError):
            self.acl.revoke_grant("G-1", expected_revision=2)
        self.assertTrue(self.acl.revoke_grant("G-1", expected_revision=1))

    def test_receipt_reports_final_revision_and_retrievability(self) -> None:
        result = self.acl.register_grant_with_receipt(
            _grant(valid_from="2026-01-01T00:00:00Z", valid_until="2027-01-01T00:00:00Z"),
            probe_query_ts="2025-06-01T00:00:00Z",
        )
        self.assertTrue(result.receipt.accepted)
        self.assertEqual(result.receipt.final_version, 1)
        self.assertFalse(result.receipt.retrievable)
        self.assertEqual(result.receipt.retrieval_verdict, "GRANT_NOT_IN_EFFECTIVE_WINDOW")
        self.assertEqual(result.receipt.target_id, "G-1")

    def test_register_cannot_flip_revoked_flag_directly(self) -> None:
        self.acl.register_grant(_grant())
        with self.assertRaises(ValueError):
            self.acl.register_grant(_grant(revoked=True, revision=2))


if __name__ == "__main__":
    unittest.main()
