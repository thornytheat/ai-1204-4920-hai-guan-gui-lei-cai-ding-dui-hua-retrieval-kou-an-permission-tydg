"""M4 权限前置裁剪与版本指纹缓存失效的税则混合检索服务门面。"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

from tariff_rag_engine.abolish_chain_resolver.service import AbolishChainResolverService
from tariff_rag_engine.port_scope_acl_gate.contracts import BrokerPrincipal, RulingScopeDescriptor
from tariff_rag_engine.port_scope_acl_gate.service import PortScopeAclGateService
from tariff_rag_engine.ruling_hybrid_matcher.contracts import (
    HybridSearchRequest,
    HybridSearchResponse,
)
from tariff_rag_engine.ruling_hybrid_matcher.rrf_tariff_retriever import fuse_channels_with_rrf
from tariff_rag_engine.ruling_section_parser.service import RulingSectionParserService


class RulingHybridMatcherService:
    """串联 M5 生效态裁剪 + M3 口岸权限裁剪 + M1 保形分词 + RRF 秩融合检索。"""

    def __init__(
        self,
        parser_service: RulingSectionParserService,
        acl_service: PortScopeAclGateService,
        chain_service: AbolishChainResolverService,
        config: dict[str, Any] | None = None,
    ) -> None:
        cfg = config or {}
        self._parser = parser_service
        self._acl = acl_service
        self._chain = chain_service
        self.rrf_k = int(cfg.get("rrf_k", 60))
        self.lexical_weight = float(cfg.get("lexical_weight", 0.55))
        self.semantic_weight = float(cfg.get("semantic_weight", 0.45))
        self.bm25_k1 = float(cfg.get("bm25_k1", 1.4))
        self.bm25_b = float(cfg.get("bm25_b", 0.72))
        self.vector_dim = int(cfg.get("vector_dim", 64))
        self.cache_max_entries = int(cfg.get("cache_max_entries", 256))

        self._cache: OrderedDict[tuple[Any, ...], HybridSearchResponse] = OrderedDict()
        self._last_digests: tuple[str, str] | None = None
        self._invalidation_count: int = 0

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    @property
    def cache_invalidation_count(self) -> int:
        return self._invalidation_count

    def search(self, request: HybridSearchRequest) -> HybridSearchResponse:
        """执行权限前置裁剪、缓存指纹核验与 RRF 混合检索。"""
        chain_snapshot = self._chain.resolve_active_at(request.query_ts)
        acl_digest = self._acl.current_acl_epoch_digest()
        current_digests = (chain_snapshot.chain_version_digest, acl_digest)

        # 废止链或口岸权限表发生任意变更时，立即整批失效旧检索缓存
        if self._last_digests is not None and self._last_digests != current_digests:
            if self._cache:
                self._cache.clear()
                self._invalidation_count += 1
        self._last_digests = current_digests

        cache_key = (
            request.query_text.strip(),
            request.broker_firm_id,
            request.customs_district,
            request.query_ts,
            request.top_k,
            round(request.lexical_scale, 6),
            round(request.semantic_scale, 6),
            chain_snapshot.chain_version_digest,
            acl_digest,
        )
        if request.use_cache and cache_key in self._cache:
            cached = self._cache[cache_key]
            self._cache.move_to_end(cache_key)
            return HybridSearchResponse(
                query_text=cached.query_text,
                query_ts=cached.query_ts,
                broker_firm_id=cached.broker_firm_id,
                customs_district=cached.customs_district,
                chain_version_digest=cached.chain_version_digest,
                acl_epoch_digest=cached.acl_epoch_digest,
                cache_hit=True,
                cache_invalidation_count=self._invalidation_count,
                eligible_candidate_count=cached.eligible_candidate_count,
                pruned_by_abolish_count=cached.pruned_by_abolish_count,
                pruned_by_acl_count=cached.pruned_by_acl_count,
                hits=cached.hits,
            )

        # 1. M5 已完成查询时点废止/过期裁剪；2. M3 在打分前完成口岸关区与报关行权限前置裁剪
        principal = BrokerPrincipal(
            broker_firm_id=request.broker_firm_id,
            customs_district=request.customs_district,
        )
        descriptors = [
            RulingScopeDescriptor(
                ruling_id=rec.ruling_id,
                port_scope=rec.port_scope,
                allowed_broker_firms=rec.allowed_broker_firms,
            )
            for rec in chain_snapshot.active_rulings
        ]
        acl_summary = self._acl.prune_candidates_before_retrieval(
            principal=principal,
            candidates=descriptors,
            query_ts=request.query_ts,
        )
        allowed_id_set = set(acl_summary.authorized_ruling_ids)
        eligible_records = [
            rec for rec in chain_snapshot.active_rulings if rec.ruling_id in allowed_id_set
        ]

        query_terms = self._parser.extract_normalized_terms(request.query_text)
        parsed_docs = [
            self._parser.parse_ruling(rec.ruling_id, rec.raw_text)
            for rec in eligible_records
        ]
        doc_terms_list = [
            self._parser.extract_normalized_terms(rec.title)
            + [tok.normalized_term for tok in doc.tokens]
            for rec, doc in zip(eligible_records, parsed_docs)
        ]

        hits = fuse_channels_with_rrf(
            records=eligible_records,
            parsed_docs=parsed_docs,
            query_terms=query_terms,
            doc_terms_list=doc_terms_list,
            rrf_k=self.rrf_k,
            lexical_weight=self.lexical_weight,
            semantic_weight=self.semantic_weight,
            bm25_k1=self.bm25_k1,
            bm25_b=self.bm25_b,
            vector_dim=self.vector_dim,
            lexical_scale=request.lexical_scale,
            semantic_scale=request.semantic_scale,
            top_k=request.top_k,
        )

        response = HybridSearchResponse(
            query_text=request.query_text,
            query_ts=request.query_ts,
            broker_firm_id=request.broker_firm_id,
            customs_district=request.customs_district,
            chain_version_digest=chain_snapshot.chain_version_digest,
            acl_epoch_digest=acl_summary.acl_epoch_digest,
            cache_hit=False,
            cache_invalidation_count=self._invalidation_count,
            eligible_candidate_count=len(eligible_records),
            pruned_by_abolish_count=len(chain_snapshot.abolished_or_expired_ids),
            pruned_by_acl_count=len(acl_summary.pruned_ruling_ids),
            hits=hits,
        )

        if request.use_cache:
            self._cache[cache_key] = response
            if len(self._cache) > self.cache_max_entries:
                self._cache.popitem(last=False)
        return response
