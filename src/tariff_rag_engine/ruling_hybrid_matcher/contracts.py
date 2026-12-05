"""M4 税则混合检索与 RRF 秩融合契约定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class HybridSearchRequest:
    """带主体权限、查询时点与通道缩放参数的混合检索请求。"""

    query_text: str
    broker_firm_id: str
    customs_district: str
    query_ts: str
    top_k: int = 5
    lexical_scale: float = 1.0
    semantic_scale: float = 1.0
    use_cache: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RetrievedRulingHit:
    """经权限与生效态前置裁剪后命中的预裁定候选及其最佳证据切片。"""

    ruling_id: str
    hs_code: str
    title: str
    port_scope: str
    version: int
    rrf_score: float
    lexical_score: float
    semantic_score: float
    lexical_rank: int
    semantic_rank: int
    term_overlap_ratio: float
    best_section_id: str
    best_section_excerpt: str
    best_section_start: int
    best_section_end: int
    raw_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ruling_id": self.ruling_id,
            "hs_code": self.hs_code,
            "title": self.title,
            "port_scope": self.port_scope,
            "version": self.version,
            "rrf_score": round(self.rrf_score, 6),
            "lexical_score": round(self.lexical_score, 6),
            "semantic_score": round(self.semantic_score, 6),
            "lexical_rank": self.lexical_rank,
            "semantic_rank": self.semantic_rank,
            "term_overlap_ratio": round(self.term_overlap_ratio, 4),
            "best_section_id": self.best_section_id,
            "best_section_excerpt": self.best_section_excerpt,
            "best_section_start": self.best_section_start,
            "best_section_end": self.best_section_end,
        }


@dataclass(frozen=True)
class HybridSearchResponse:
    """混合检索响应，包含裁剪统计、缓存命中状态与组合指纹。"""

    query_text: str
    query_ts: str
    broker_firm_id: str
    customs_district: str
    chain_version_digest: str
    acl_epoch_digest: str
    cache_hit: bool
    cache_invalidation_count: int
    eligible_candidate_count: int
    pruned_by_abolish_count: int
    pruned_by_acl_count: int
    hits: tuple[RetrievedRulingHit, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_text": self.query_text,
            "query_ts": self.query_ts,
            "broker_firm_id": self.broker_firm_id,
            "customs_district": self.customs_district,
            "chain_version_digest": self.chain_version_digest,
            "acl_epoch_digest": self.acl_epoch_digest,
            "cache_hit": self.cache_hit,
            "cache_invalidation_count": self.cache_invalidation_count,
            "eligible_candidate_count": self.eligible_candidate_count,
            "pruned_by_abolish_count": self.pruned_by_abolish_count,
            "pruned_by_acl_count": self.pruned_by_acl_count,
            "hits": [h.to_dict() for h in self.hits],
        }
