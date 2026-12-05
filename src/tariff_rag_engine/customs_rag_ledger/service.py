"""M7 端到端海关归类裁定咨询编排、归类答复单落盘与原子导出服务门面。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from tariff_rag_engine.abolish_chain_resolver.contracts import (
    EffectiveWindowOverlapError,
    StaleRulingVersionError,
    SupersessionCycleError,
)
from tariff_rag_engine.abolish_chain_resolver.service import AbolishChainResolverService
from tariff_rag_engine.core.ruling_wal_db import RulingWalDatabase, load_engine_policy
from tariff_rag_engine.customs_rag_ledger.contracts import (
    ConsultationRequest,
    LedgerExportSummary,
    TariffReplySlip,
)
from tariff_rag_engine.customs_rag_ledger.reply_audit_recorder import (
    ReplyLedgerWalStore,
    verify_zero_leakage_invariants,
)
from tariff_rag_engine.grounding_quote_checker.service import GroundingQuoteCheckerService
from tariff_rag_engine.port_scope_acl_gate.contracts import BrokerPrincipal, RulingScopeDescriptor
from tariff_rag_engine.port_scope_acl_gate.service import PortScopeAclGateService
from tariff_rag_engine.ruling_hybrid_matcher.contracts import HybridSearchRequest
from tariff_rag_engine.ruling_hybrid_matcher.service import RulingHybridMatcherService
from tariff_rag_engine.ruling_section_parser.service import RulingSectionParserService
from tariff_rag_engine.turn_context_merger.service import TurnContextMergerService


class CustomsRagLedgerService:
    """编排 M1..M6 全链路并落盘防篡改签名的归类答复单台账。"""

    def __init__(
        self,
        db_path: Path | str,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.policy = policy or load_engine_policy()
        self.db = RulingWalDatabase(db_path)
        self.parser = RulingSectionParserService(
            max_section_chars=int(self.policy.get("parser", {}).get("max_section_chars", 480))
        )
        self.dialogue = TurnContextMergerService(
            max_history_turns=int(self.policy.get("dialogue", {}).get("max_history_turns", 12))
        )
        self.acl = PortScopeAclGateService(self.db)
        self.chain = AbolishChainResolverService(self.db)
        self.matcher = RulingHybridMatcherService(
            parser_service=self.parser,
            acl_service=self.acl,
            chain_service=self.chain,
            config=self.policy.get("retrieval", {}),
        )
        self.grounding = GroundingQuoteCheckerService(
            parser_service=self.parser,
            chain_service=self.chain,
            config=self.policy.get("grounding", {}),
        )
        self._store = ReplyLedgerWalStore(self.db)

    def seed_from_sample_dir(self, sample_dir: Path | str) -> dict[str, Any]:
        """从样例目录导入预裁定生效/废止链与口岸 ACL 授权表（幂等可重入）。"""
        base = Path(sample_dir)
        rulings_doc = json.loads((base / "advance_rulings_chain.json").read_text(encoding="utf-8"))
        grants_doc = json.loads((base / "port_acl_grants.json").read_text(encoding="utf-8"))
        loaded_rulings = self.chain.bulk_register_rulings(rulings_doc["rulings"])
        loaded_grants = self.acl.bulk_register_grants(grants_doc["grants"])
        return {
            "rulings_loaded": len(loaded_rulings),
            "grants_loaded": len(loaded_grants),
            "chain_version_digest": self.chain.current_chain_version_digest(),
            "acl_epoch_digest": self.acl.current_acl_epoch_digest(),
            "journal_mode": self.db.journal_mode(),
        }

    def consult_and_record(self, request: ConsultationRequest | dict[str, Any]) -> TariffReplySlip:
        """执行完整多轮归类咨询、口岸权限裁剪、废止剔除、逐句核验并落盘答复单。"""
        req = self._coerce_request(request)
        merged = self.dialogue.merge_turns(
            session_id=req.session_id,
            turns=req.turns,
            default_port_district=req.customs_district,
        )
        search_res = self.matcher.search(
            HybridSearchRequest(
                query_text=merged.rewritten_query,
                broker_firm_id=req.broker_firm_id,
                customs_district=req.customs_district,
                query_ts=req.query_ts,
                top_k=req.top_k,
                lexical_scale=req.lexical_scale,
                semantic_scale=req.semantic_scale,
            )
        )
        grounding_res = self.grounding.compose_and_verify_from_hits(
            authorized_hits=search_res.hits,
            query_ts=req.query_ts,
            customs_domain_signal=merged.customs_domain_signal,
            explicit_requested_rulings=merged.referenced_ruling_ids,
        )

        principal = BrokerPrincipal(
            broker_firm_id=req.broker_firm_id,
            customs_district=req.customs_district,
        )
        zero_abolished, zero_unauth = verify_zero_leakage_invariants(
            principal=principal,
            query_ts=req.query_ts,
            verified_citations=grounding_res.verified_sentences,
            acl_service=self.acl,
            chain_service=self.chain,
        )

        reply_id = f"SLIP-{uuid.uuid4().hex[:12].upper()}"
        draft_slip = TariffReplySlip(
            reply_id=reply_id,
            session_id=req.session_id,
            broker_firm_id=req.broker_firm_id,
            customs_district=req.customs_district,
            query_ts=req.query_ts,
            rewritten_query=merged.rewritten_query,
            active_slots=merged.active_slots,
            decision_status=grounding_res.decision_status.value,
            resolved_hs_code=grounding_res.resolved_hs_code,
            primary_ruling_id=grounding_res.primary_ruling_id,
            calibrated_confidence=grounding_res.calibrated_confidence,
            abstention_reason=grounding_res.abstention_reason,
            acl_epoch_digest=search_res.acl_epoch_digest,
            chain_version_digest=search_res.chain_version_digest,
            cache_hit=search_res.cache_hit,
            eligible_candidate_count=search_res.eligible_candidate_count,
            pruned_by_abolish_count=search_res.pruned_by_abolish_count,
            pruned_by_acl_count=search_res.pruned_by_acl_count,
            zero_abolished_leakage=zero_abolished,
            zero_unauthorized_leakage=zero_unauth,
            verified_citations=tuple(s.to_dict() for s in grounding_res.verified_sentences),
            blocked_citations=tuple(s.to_dict() for s in grounding_res.blocked_sentences),
        )
        return self._store.persist_reply_slip(draft_slip)

    def get_reply_slip(self, reply_id: str) -> TariffReplySlip | None:
        return self._store.get_reply_slip(reply_id)

    def list_reply_slips(self, limit: int = 50) -> list[TariffReplySlip]:
        return self._store.list_reply_slips(limit=limit)

    def verify_slip_integrity(self, reply_id: str) -> bool:
        return self._store.verify_stored_signature(reply_id)

    def export_ledger_json(self, target_path: Path | str, limit: int = 200) -> LedgerExportSummary:
        return self._store.export_ledger_atomic(target_path=target_path, limit=limit)

    def run_degraded_diagnostics(self, sample_dir: Path | str) -> dict[str, Any]:
        """执行退化/边界对抗套件，验证全部 8 类陷阱拦截能力。"""
        base = Path(sample_dir)
        degraded = json.loads((base / "degraded_scenarios.json").read_text(encoding="utf-8"))["scenarios"]
        report: dict[str, Any] = {}

        # 1.  替代链环检测
        cyc = degraded["cyclic_abolish_chain"]
        try:
            self.chain.link_supersession(cyc["from_ruling_id"], cyc["to_ruling_id"])
            report["cyclic_abolish_chain"] = {"blocked": False}
        except SupersessionCycleError as exc:
            report["cyclic_abolish_chain"] = {
                "blocked": True,
                "trap": "",
                "cycle_path": list(exc.cycle_path),
            }

        # 2.  跨口岸越权探测 + 半开右边界精确拒访
        probe = degraded["cross_port_unauthorized_probe"]
        cross_slip = self.consult_and_record(
            {
                "session_id": "DEG-CROSS-PORT",
                "broker_firm_id": probe["broker_firm_id"],
                "customs_district": probe["customs_district"],
                "query_ts": probe["query_ts"],
                "turns": probe["turns"],
            }
        )
        b_probe = probe["boundary_probe"]
        boundary_acl = self.acl.prune_candidates_before_retrieval(
            principal=BrokerPrincipal(b_probe["broker_firm_id"], b_probe["customs_district"]),
            candidates=[RulingScopeDescriptor("GACC-2025-0201", "GLOBAL")],
            query_ts=b_probe["exact_end_ts"],
        )
        report["cross_port_unauthorized_probe"] = {
            "trap": "",
            "cross_port_decision": cross_slip.decision_status,
            "zero_unauthorized_leakage": cross_slip.zero_unauthorized_leakage,
            "boundary_authorized_count": len(boundary_acl.authorized_ruling_ids),
            "boundary_reason": boundary_acl.decisions[0].reason_code if boundary_acl.decisions else "",
        }

        # 3.  同家族生效窗重叠拦截
        ov = degraded["effective_window_overlap"]["ruling"]
        try:
            self.chain.register_ruling(ov)
            report["effective_window_overlap"] = {"blocked": False}
        except EffectiveWindowOverlapError as exc:
            report["effective_window_overlap"] = {
                "blocked": True,
                "trap": "",
                "conflict_ruling_id": exc.conflict_ruling_id,
            }

        # 4.  乐观锁过期版本号拦截
        stale = degraded["stale_optimistic_commit"]
        try:
            self.chain.update_ruling_with_optimistic_lock(
                stale["target_ruling_id"],
                expected_version=stale["stale_expected_version"],
                title=stale["new_title"],
            )
            report["stale_optimistic_commit"] = {"blocked": False}
        except StaleRulingVersionError as exc:
            report["stale_optimistic_commit"] = {
                "blocked": True,
                "trap": "",
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
            }

        # 5. 废止裁定引用陷阱核验
        cit_trap = degraded["abolished_citation_trap"]
        hits_for_trap = self.matcher.search(
            HybridSearchRequest(
                query_text="IGBT 功率模块 8541.5900",
                broker_firm_id="BRK-SH-HAIGANG",
                customs_district="SH-2200",
                query_ts=cit_trap["query_ts"],
            )
        ).hits
        trap_ver = self.grounding.verify_draft_sentences(
            draft_sentences=cit_trap["draft_sentences"],
            authorized_hits=hits_for_trap,
            query_ts=cit_trap["query_ts"],
            customs_domain_signal=0.9,
        )
        report["abolished_citation_trap"] = {
            "abolished_citations_blocked": trap_ver.abolished_citations_blocked,
            "verified_ruling_ids": [s.cited_ruling_id for s in trap_ver.verified_sentences],
            "blocked_ruling_ids": [s.cited_ruling_id for s in trap_ver.blocked_sentences],
        }

        # 6.  温度校准 OOD 无关查询拒答
        ood = degraded["ood_unrelated_query"]
        ood_slip = self.consult_and_record(
            {
                "session_id": "DEG-OOD-001",
                "broker_firm_id": ood["broker_firm_id"],
                "customs_district": ood["customs_district"],
                "query_ts": ood["query_ts"],
                "turns": ood["turns"],
            }
        )
        report["ood_unrelated_query"] = {
            "trap": "",
            "decision_status": ood_slip.decision_status,
            "resolved_hs_code": ood_slip.resolved_hs_code,
            "calibrated_confidence": round(ood_slip.calibrated_confidence, 4),
        }

        # 7.  单通道 300x 缩放 RRF 排序不变
        sc = degraded["channel_scale_distortion_300x"]
        base_res = self.matcher.search(
            HybridSearchRequest(
                query_text=sc["query_text"],
                broker_firm_id=sc["broker_firm_id"],
                customs_district=sc["customs_district"],
                query_ts=sc["query_ts"],
                lexical_scale=1.0,
                semantic_scale=1.0,
                use_cache=False,
            )
        )
        scaled_res = self.matcher.search(
            HybridSearchRequest(
                query_text=sc["query_text"],
                broker_firm_id=sc["broker_firm_id"],
                customs_district=sc["customs_district"],
                query_ts=sc["query_ts"],
                lexical_scale=float(sc["lexical_scale"]),
                semantic_scale=float(sc["semantic_scale"]),
                use_cache=False,
            )
        )
        base_ids = [h.ruling_id for h in base_res.hits]
        scaled_ids = [h.ruling_id for h in scaled_res.hits]
        report["channel_scale_distortion_300x"] = {
            "trap": "",
            "order_invariant": base_ids == scaled_ids and len(base_ids) > 0,
            "base_order": base_ids,
            "scaled_order": scaled_ids,
        }

        # 8.  全角税号与中英混排保形 Offset 零漂移
        fw = degraded["mixed_fullwidth_unicode_offset"]
        parsed_fw = self.parser.parse_ruling(fw["ruling_id"], fw["raw_text"])
        report["mixed_fullwidth_unicode_offset"] = {
            "trap": "",
            "max_offset_drift": parsed_fw.max_offset_drift,
            "extracted_hs_codes": [s.normalized_hs_code for s in parsed_fw.hs_spans],
            "raw_hs_excerpts": [
                fw["raw_text"][s.raw_start : s.raw_end] for s in parsed_fw.hs_spans
            ],
        }
        return report

    @staticmethod
    def _coerce_request(raw: ConsultationRequest | dict[str, Any]) -> ConsultationRequest:
        if isinstance(raw, ConsultationRequest):
            return raw
        return ConsultationRequest(
            session_id=str(raw["session_id"]),
            broker_firm_id=str(raw["broker_firm_id"]),
            customs_district=str(raw["customs_district"]),
            query_ts=str(raw["query_ts"]),
            turns=tuple(raw["turns"]),
            top_k=int(raw.get("top_k", 5)),
            lexical_scale=float(raw.get("lexical_scale", 1.0)),
            semantic_scale=float(raw.get("semantic_scale", 1.0)),
        )
