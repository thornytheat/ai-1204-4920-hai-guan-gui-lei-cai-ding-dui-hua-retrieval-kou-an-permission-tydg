"""归类答复单终审零泄漏门禁、SHA-256 防篡改签名、SQLite WAL 持久化与原子 JSON 导出。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from tariff_rag_engine.abolish_chain_resolver.service import AbolishChainResolverService
from tariff_rag_engine.core.ruling_wal_db import (
    RulingWalDatabase,
    atomic_write_json,
    compute_canonical_digest,
    utc_now_iso,
)
from tariff_rag_engine.customs_rag_ledger.contracts import (
    LedgerExportSummary,
    LedgerLeakageViolationError,
    TariffReplySlip,
)
from tariff_rag_engine.grounding_quote_checker.contracts import VerifiedSentenceQuote
from tariff_rag_engine.port_scope_acl_gate.contracts import BrokerPrincipal, RulingScopeDescriptor
from tariff_rag_engine.port_scope_acl_gate.service import PortScopeAclGateService


def compute_reply_signature(slip_payload: dict[str, Any]) -> str:
    """对归类答复单核心业务字段计算防篡改 SHA-256 摘要签名。"""
    signable = {
        "reply_id": slip_payload["reply_id"],
        "session_id": slip_payload["session_id"],
        "broker_firm_id": slip_payload["broker_firm_id"],
        "customs_district": slip_payload["customs_district"],
        "query_ts": slip_payload["query_ts"],
        "decision_status": slip_payload["decision_status"],
        "resolved_hs_code": slip_payload["resolved_hs_code"],
        "primary_ruling_id": slip_payload["primary_ruling_id"],
        "acl_epoch_digest": slip_payload["acl_epoch_digest"],
        "chain_version_digest": slip_payload["chain_version_digest"],
        "verified_citations": slip_payload["verified_citations"],
    }
    return compute_canonical_digest(signable)


def verify_zero_leakage_invariants(
    principal: BrokerPrincipal,
    query_ts: str,
    verified_citations: Sequence[VerifiedSentenceQuote],
    acl_service: PortScopeAclGateService,
    chain_service: AbolishChainResolverService,
) -> tuple[bool, bool]:
    """终审双保险：在答复单落盘前再次核验零废止引用与零越权口岸引用。"""
    for quote in verified_citations:
        active, status_reason, _ = chain_service.is_ruling_active_at(quote.cited_ruling_id, query_ts)
        if not active:
            raise LedgerLeakageViolationError(
                f"abolished/inactive ruling leaked into reply: {quote.cited_ruling_id} ({status_reason})"
            )
        rec = chain_service.get_ruling(quote.cited_ruling_id)
        if rec is None:
            raise LedgerLeakageViolationError(f"missing ruling record: {quote.cited_ruling_id}")
        acl_check = acl_service.prune_candidates_before_retrieval(
            principal=principal,
            candidates=[
                RulingScopeDescriptor(
                    ruling_id=rec.ruling_id,
                    port_scope=rec.port_scope,
                    allowed_broker_firms=rec.allowed_broker_firms,
                )
            ],
            query_ts=query_ts,
        )
        if rec.ruling_id not in acl_check.authorized_ruling_ids:
            raise LedgerLeakageViolationError(
                f"unauthorized port-scoped ruling leaked into reply: {rec.ruling_id} ({rec.port_scope})"
            )
    return (True, True)


class ReplyLedgerWalStore:
    """SQLite WAL 归类答复单及逐句引用审计表存储与原子导出器。"""

    def __init__(self, db: RulingWalDatabase) -> None:
        self._db = db

    def persist_reply_slip(self, slip: TariffReplySlip) -> TariffReplySlip:
        created_at = slip.created_at or utc_now_iso()
        payload_dict = slip.to_dict()
        payload_dict["created_at"] = created_at
        signature = compute_reply_signature(payload_dict)
        payload_dict["reply_signature"] = signature
        serialized = json.dumps(payload_dict, ensure_ascii=False, sort_keys=True)

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO tariff_reply_ledger (
                    reply_id, session_id, broker_firm_id, customs_district, query_ts,
                    decision_status, resolved_hs_code, calibrated_confidence,
                    acl_epoch_digest, chain_version_digest, reply_signature,
                    payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slip.reply_id,
                    slip.session_id,
                    slip.broker_firm_id,
                    slip.customs_district,
                    slip.query_ts,
                    slip.decision_status,
                    slip.resolved_hs_code,
                    slip.calibrated_confidence,
                    slip.acl_epoch_digest,
                    slip.chain_version_digest,
                    signature,
                    serialized,
                    created_at,
                ),
            )
            for cit in slip.verified_citations:
                conn.execute(
                    """
                    INSERT INTO reply_citation_audit (
                        reply_id, ruling_id, hs_code, span_start, span_end,
                        quote_excerpt, ruling_status_at_query, port_scope
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        slip.reply_id,
                        str(cit["cited_ruling_id"]),
                        str(cit["cited_hs_code"]),
                        int(cit["span_start"]),
                        int(cit["span_end"]),
                        str(cit["quote_excerpt"]),
                        str(cit["ruling_status_at_query"]),
                        str(cit["port_scope"]),
                    ),
                )

        return TariffReplySlip(
            reply_id=slip.reply_id,
            session_id=slip.session_id,
            broker_firm_id=slip.broker_firm_id,
            customs_district=slip.customs_district,
            query_ts=slip.query_ts,
            rewritten_query=slip.rewritten_query,
            active_slots=slip.active_slots,
            decision_status=slip.decision_status,
            resolved_hs_code=slip.resolved_hs_code,
            primary_ruling_id=slip.primary_ruling_id,
            calibrated_confidence=slip.calibrated_confidence,
            abstention_reason=slip.abstention_reason,
            acl_epoch_digest=slip.acl_epoch_digest,
            chain_version_digest=slip.chain_version_digest,
            cache_hit=slip.cache_hit,
            eligible_candidate_count=slip.eligible_candidate_count,
            pruned_by_abolish_count=slip.pruned_by_abolish_count,
            pruned_by_acl_count=slip.pruned_by_acl_count,
            zero_abolished_leakage=slip.zero_abolished_leakage,
            zero_unauthorized_leakage=slip.zero_unauthorized_leakage,
            verified_citations=slip.verified_citations,
            blocked_citations=slip.blocked_citations,
            reply_signature=signature,
            created_at=created_at,
        )

    def get_reply_slip(self, reply_id: str) -> TariffReplySlip | None:
        with self._db.read_only() as conn:
            row = conn.execute(
                "SELECT payload_json FROM tariff_reply_ledger WHERE reply_id = ?",
                (reply_id,),
            ).fetchone()
        if row is None:
            return None
        return self._payload_to_slip(json.loads(row["payload_json"]))

    def list_reply_slips(self, limit: int = 50) -> list[TariffReplySlip]:
        with self._db.read_only() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM tariff_reply_ledger
                ORDER BY created_at DESC, reply_id DESC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
        return [self._payload_to_slip(json.loads(r["payload_json"])) for r in rows]

    def verify_stored_signature(self, reply_id: str) -> bool:
        slip = self.get_reply_slip(reply_id)
        if slip is None:
            return False
        expected = compute_reply_signature(slip.to_dict())
        return expected == slip.reply_signature

    def export_ledger_atomic(self, target_path: Path | str, limit: int = 200) -> LedgerExportSummary:
        slips = self.list_reply_slips(limit=limit)
        exported_at = utc_now_iso()
        bundle = {
            "schema": "tariff_reply_ledger_export_v1",
            "exported_at": exported_at,
            "record_count": len(slips),
            "records": [s.to_dict() for s in slips],
        }
        bundle_digest = compute_canonical_digest(bundle["records"])
        bundle["bundle_digest"] = bundle_digest
        dest = atomic_write_json(target_path, bundle)
        return LedgerExportSummary(
            export_path=str(dest),
            record_count=len(slips),
            bundle_digest=bundle_digest,
            exported_at=exported_at,
        )

    @staticmethod
    def _payload_to_slip(data: dict[str, Any]) -> TariffReplySlip:
        return TariffReplySlip(
            reply_id=str(data["reply_id"]),
            session_id=str(data["session_id"]),
            broker_firm_id=str(data["broker_firm_id"]),
            customs_district=str(data["customs_district"]),
            query_ts=str(data["query_ts"]),
            rewritten_query=str(data["rewritten_query"]),
            active_slots=dict(data.get("active_slots", {})),
            decision_status=str(data["decision_status"]),
            resolved_hs_code=data.get("resolved_hs_code"),
            primary_ruling_id=data.get("primary_ruling_id"),
            calibrated_confidence=float(data["calibrated_confidence"]),
            abstention_reason=data.get("abstention_reason"),
            acl_epoch_digest=str(data["acl_epoch_digest"]),
            chain_version_digest=str(data["chain_version_digest"]),
            cache_hit=bool(data["cache_hit"]),
            eligible_candidate_count=int(data["eligible_candidate_count"]),
            pruned_by_abolish_count=int(data["pruned_by_abolish_count"]),
            pruned_by_acl_count=int(data["pruned_by_acl_count"]),
            zero_abolished_leakage=bool(data["zero_abolished_leakage"]),
            zero_unauthorized_leakage=bool(data["zero_unauthorized_leakage"]),
            verified_citations=tuple(data.get("verified_citations", ())),
            blocked_citations=tuple(data.get("blocked_citations", ())),
            reply_signature=str(data.get("reply_signature", "")),
            created_at=str(data.get("created_at", "")),
        )
