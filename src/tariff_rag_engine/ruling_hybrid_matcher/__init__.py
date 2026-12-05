"""M4 权限前置裁剪后的税则 BM25 + 语义向量 RRF 秩融合检索公开门面。"""

from tariff_rag_engine.ruling_hybrid_matcher.contracts import (
    HybridSearchRequest,
    HybridSearchResponse,
    RetrievedRulingHit,
)
from tariff_rag_engine.ruling_hybrid_matcher.service import RulingHybridMatcherService

__all__ = [
    "HybridSearchRequest",
    "HybridSearchResponse",
    "RetrievedRulingHit",
    "RulingHybridMatcherService",
]
