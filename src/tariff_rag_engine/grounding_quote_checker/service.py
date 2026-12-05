"""M6 逐句税号归类证据核验与温度校准 OOD 拒答服务门面。"""

from __future__ import annotations

from typing import Any, Sequence

from tariff_rag_engine.abolish_chain_resolver.service import AbolishChainResolverService
from tariff_rag_engine.grounding_quote_checker.citation_calibrator import (
    build_grounded_draft_from_hits,
    compute_calibration_diagnostics,
    compute_evidence_logit,
    fit_optimal_temperature,
    temperature_scaled_sigmoid,
)
from tariff_rag_engine.grounding_quote_checker.contracts import (
    CalibrationDiagnostics,
    DraftClaimSentence,
    GroundingDecisionStatus,
    GroundingVerificationResult,
    VerifiedSentenceQuote,
)
from tariff_rag_engine.ruling_hybrid_matcher.contracts import RetrievedRulingHit
from tariff_rag_engine.ruling_section_parser.service import RulingSectionParserService


class GroundingQuoteCheckerService:
    """执行逐句引用保形核验、零废止裁定引用强制门禁与温度校准 OOD 拒答。"""

    def __init__(
        self,
        parser_service: RulingSectionParserService,
        chain_service: AbolishChainResolverService,
        config: dict[str, Any] | None = None,
    ) -> None:
        cfg = config or {}
        self._parser = parser_service
        self._chain = chain_service
        self.temperature = float(cfg.get("temperature", 1.35))
        self.ood_abstention_threshold = float(cfg.get("ood_abstention_threshold", 0.48))
        self.min_evidence_overlap = float(cfg.get("min_evidence_overlap", 0.22))

    def calibrate_temperature(
        self,
        logits: Sequence[float],
        labels: Sequence[int],
    ) -> CalibrationDiagnostics:
        """在标注校准集上拟合最优温度标量并更新当前校准器温度。"""
        diag = fit_optimal_temperature(logits, labels)
        self.temperature = diag.temperature
        return diag

    def evaluate_calibration(
        self,
        logits: Sequence[float],
        labels: Sequence[int],
    ) -> CalibrationDiagnostics:
        """评估当前温度参数在验证样本上的 ECE 与 Brier Score。"""
        return compute_calibration_diagnostics(logits, labels, self.temperature)

    def verify_draft_sentences(
        self,
        draft_sentences: Sequence[DraftClaimSentence | dict[str, Any]],
        authorized_hits: Sequence[RetrievedRulingHit],
        query_ts: str,
        customs_domain_signal: float = 0.85,
        explicit_requested_rulings: Sequence[str] = (),
    ) -> GroundingVerificationResult:
        """对候选归类句执行逐句废止态拦截、权限在集校验、原文保形偏移核验与 OOD 拒答。"""
        coerced = [self._coerce_draft(item) for item in draft_sentences]
        hit_by_id = {hit.ruling_id: hit for hit in authorized_hits}
        top_hit = authorized_hits[0] if authorized_hits else None
        second_hit = authorized_hits[1] if len(authorized_hits) > 1 else None
        raw_logit = compute_evidence_logit(top_hit, second_hit, customs_domain_signal)
        calibrated_conf = temperature_scaled_sigmoid(raw_logit, self.temperature)

        # 1. 非海关税则领域的 OOD 查询直接拒答
        if customs_domain_signal < 0.20:
            return GroundingVerificationResult(
                decision_status=GroundingDecisionStatus.ABSTAIN_OOD,
                resolved_hs_code=None,
                primary_ruling_id=None,
                raw_logit=raw_logit,
                calibrated_confidence=min(calibrated_conf, 0.25),
                temperature=self.temperature,
                abstention_reason="OOD_NON_CUSTOMS_DOMAIN_QUERY",
            )

        # 2. 若报关员明确指名查阅某份受限或已废止预裁定，但该裁定不在已裁剪授权生效命中集中，则拒绝编造替身
        if explicit_requested_rulings:
            missing_explicit = [rid for rid in explicit_requested_rulings if rid not in hit_by_id]
            if missing_explicit and len(missing_explicit) == len(explicit_requested_rulings):
                return GroundingVerificationResult(
                    decision_status=GroundingDecisionStatus.ABSTAIN_UNAUTHORIZED_OR_UNAVAILABLE,
                    resolved_hs_code=None,
                    primary_ruling_id=None,
                    raw_logit=raw_logit,
                    calibrated_confidence=min(calibrated_conf, 0.30),
                    temperature=self.temperature,
                    abstention_reason=f"REQUESTED_RULING_UNAUTHORIZED_OR_INACTIVE:{','.join(missing_explicit)}",
                )

        # 3. 逐句执行废止裁定零引用核验 + 权限在集核验 + 原文 Offset 保形核验
        verified: list[VerifiedSentenceQuote] = []
        blocked: list[VerifiedSentenceQuote] = []
        abolished_blocked = 0
        unauthorized_blocked = 0

        for draft in coerced:
            is_active, status_reason, active_successor = self._chain.is_ruling_active_at(
                draft.cited_ruling_id, query_ts
            )
            if not is_active:
                abolished_blocked += 1
                blocked.append(
                    VerifiedSentenceQuote(
                        sentence=draft.sentence,
                        cited_ruling_id=draft.cited_ruling_id,
                        cited_hs_code=draft.cited_hs_code,
                        verified=False,
                        verdict_code="ABOLISHED_CITATION_BLOCKED",
                        span_start=0,
                        span_end=0,
                        quote_excerpt="",
                        ruling_status_at_query=status_reason,
                        port_scope="UNKNOWN",
                        active_successor_id=active_successor,
                    )
                )
                continue

            hit = hit_by_id.get(draft.cited_ruling_id)
            if hit is None:
                unauthorized_blocked += 1
                blocked.append(
                    VerifiedSentenceQuote(
                        sentence=draft.sentence,
                        cited_ruling_id=draft.cited_ruling_id,
                        cited_hs_code=draft.cited_hs_code,
                        verified=False,
                        verdict_code="UNAUTHORIZED_OR_UNRETRIEVED_RULING",
                        span_start=0,
                        span_end=0,
                        quote_excerpt="",
                        ruling_status_at_query=status_reason,
                        port_scope="RESTRICTED",
                    )
                )
                continue

            if hit.hs_code != draft.cited_hs_code:
                blocked.append(
                    VerifiedSentenceQuote(
                        sentence=draft.sentence,
                        cited_ruling_id=draft.cited_ruling_id,
                        cited_hs_code=draft.cited_hs_code,
                        verified=False,
                        verdict_code="HS_CODE_MISMATCH",
                        span_start=0,
                        span_end=0,
                        quote_excerpt="",
                        ruling_status_at_query=status_reason,
                        port_scope=hit.port_scope,
                    )
                )
                continue

            span = self._locate_verified_quote_span(hit, draft)
            if span is None:
                blocked.append(
                    VerifiedSentenceQuote(
                        sentence=draft.sentence,
                        cited_ruling_id=draft.cited_ruling_id,
                        cited_hs_code=draft.cited_hs_code,
                        verified=False,
                        verdict_code="QUOTE_OFFSET_UNVERIFIED",
                        span_start=0,
                        span_end=0,
                        quote_excerpt="",
                        ruling_status_at_query=status_reason,
                        port_scope=hit.port_scope,
                    )
                )
                continue

            s_start, s_end = span
            verified.append(
                VerifiedSentenceQuote(
                    sentence=draft.sentence,
                    cited_ruling_id=hit.ruling_id,
                    cited_hs_code=hit.hs_code,
                    verified=True,
                    verdict_code="VERIFIED_ACTIVE_CITATION",
                    span_start=s_start,
                    span_end=s_end,
                    quote_excerpt=hit.raw_text[s_start:s_end],
                    ruling_status_at_query=status_reason,
                    port_scope=hit.port_scope,
                )
            )

        # 4. 证据强度或温度校准置信度低于阈值时触发拒答
        if (
            not verified
            or top_hit is None
            or calibrated_conf < self.ood_abstention_threshold
            or (top_hit.term_overlap_ratio < self.min_evidence_overlap and top_hit.lexical_score < 1.5)
        ):
            return GroundingVerificationResult(
                decision_status=GroundingDecisionStatus.ABSTAIN_INSUFFICIENT_EVIDENCE,
                resolved_hs_code=None,
                primary_ruling_id=None,
                raw_logit=raw_logit,
                calibrated_confidence=calibrated_conf,
                temperature=self.temperature,
                abstention_reason="LOW_CALIBRATED_CONFIDENCE_OR_NO_VERIFIED_CITATION",
                verified_sentences=(),
                blocked_sentences=tuple(blocked),
                abolished_citations_blocked=abolished_blocked,
                unauthorized_citations_blocked=unauthorized_blocked,
            )

        primary = verified[0]
        return GroundingVerificationResult(
            decision_status=GroundingDecisionStatus.GROUNDED_ANSWER,
            resolved_hs_code=primary.cited_hs_code,
            primary_ruling_id=primary.cited_ruling_id,
            raw_logit=raw_logit,
            calibrated_confidence=calibrated_conf,
            temperature=self.temperature,
            abstention_reason=None,
            verified_sentences=tuple(verified),
            blocked_sentences=tuple(blocked),
            abolished_citations_blocked=abolished_blocked,
            unauthorized_citations_blocked=unauthorized_blocked,
        )

    def compose_and_verify_from_hits(
        self,
        authorized_hits: Sequence[RetrievedRulingHit],
        query_ts: str,
        customs_domain_signal: float,
        explicit_requested_rulings: Sequence[str] = (),
    ) -> GroundingVerificationResult:
        """从检索结果自动组织归类陈述并完成逐句保形引用与校准拒答核验。"""
        drafts = build_grounded_draft_from_hits(authorized_hits, max_sentences=1)
        return self.verify_draft_sentences(
            draft_sentences=drafts,
            authorized_hits=authorized_hits,
            query_ts=query_ts,
            customs_domain_signal=customs_domain_signal,
            explicit_requested_rulings=explicit_requested_rulings,
        )

    def _locate_verified_quote_span(
        self,
        hit: RetrievedRulingHit,
        draft: DraftClaimSentence,
    ) -> tuple[int, int] | None:
        if draft.quote_excerpt:
            span = self._parser.locate_quote_offset(hit.raw_text, draft.quote_excerpt)
            if span is not None:
                return span
        hs_span = self._parser.locate_quote_offset(hit.raw_text, draft.cited_hs_code)
        if hs_span is not None:
            return hs_span
        if 0 <= hit.best_section_start < hit.best_section_end <= len(hit.raw_text):
            return (hit.best_section_start, hit.best_section_end)
        return None

    @staticmethod
    def _coerce_draft(raw: DraftClaimSentence | dict[str, Any]) -> DraftClaimSentence:
        if isinstance(raw, DraftClaimSentence):
            return raw
        return DraftClaimSentence(
            sentence=str(raw["sentence"]),
            cited_ruling_id=str(raw["cited_ruling_id"]),
            cited_hs_code=str(raw["cited_hs_code"]),
            quote_excerpt=str(raw.get("quote_excerpt", "")),
        )
