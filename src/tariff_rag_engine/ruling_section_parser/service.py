"""M1 预裁定公告条文解析与保形偏移核验服务门面。"""

from __future__ import annotations

from typing import Sequence

from tariff_rag_engine.ruling_section_parser.contracts import (
    ConformalTextProjection,
    ConformalToken,
    ParsedRulingDocument,
)
from tariff_rag_engine.ruling_section_parser.offset_section_splitter import (
    build_conformal_projection,
    extract_conformal_hs_spans,
    split_ruling_into_sections,
    tokenize_with_conformal_offsets,
)


class RulingSectionParserService:
    """对外提供预裁定条文切分、保形 Offset 映射与中英混排分词能力。"""

    def __init__(self, max_section_chars: int = 480) -> None:
        if max_section_chars < 64:
            raise ValueError("max_section_chars must be >= 64")
        self.max_section_chars = max_section_chars

    def project_text(self, raw_text: str) -> ConformalTextProjection:
        """构建原文到规范化文本的字符级保形映射。"""
        return build_conformal_projection(raw_text)

    def tokenize_query(self, raw_query: str) -> tuple[ConformalToken, ...]:
        """对查询或任意文本执行中英混排保形分词。"""
        projection = build_conformal_projection(raw_query)
        return tokenize_with_conformal_offsets(projection)

    def extract_normalized_terms(self, raw_text: str) -> list[str]:
        """返回供检索通道使用的规范化词元列表（含税号、英文型号与中文双字项）。"""
        return [tok.normalized_term for tok in self.tokenize_query(raw_text)]

    def parse_ruling(self, ruling_id: str, raw_text: str) -> ParsedRulingDocument:
        """解析单份海关预裁定公告并验证所有切片/税号/词元偏移零漂移。"""
        if not ruling_id.strip():
            raise ValueError("ruling_id must not be empty")
        projection = build_conformal_projection(raw_text)
        sections = split_ruling_into_sections(
            ruling_id=ruling_id,
            raw_text=raw_text,
            max_section_chars=self.max_section_chars,
        )
        hs_spans = extract_conformal_hs_spans(projection, sections)
        tokens = tokenize_with_conformal_offsets(projection)
        max_drift = self._verify_conformal_invariants(raw_text, sections, hs_spans, tokens)
        return ParsedRulingDocument(
            ruling_id=ruling_id,
            raw_text=raw_text,
            normalized_text=projection.normalized_text,
            sections=sections,
            hs_spans=hs_spans,
            tokens=tokens,
            max_offset_drift=max_drift,
        )

    def locate_quote_offset(self, raw_text: str, query_excerpt: str) -> tuple[int, int] | None:
        """在原文中定位任意规范化或全角引文，返回精确原文 [start, end)。"""
        if not raw_text or not query_excerpt.strip():
            return None
        direct_idx = raw_text.find(query_excerpt)
        if direct_idx >= 0:
            return (direct_idx, direct_idx + len(query_excerpt))
        doc_proj = build_conformal_projection(raw_text)
        q_proj = build_conformal_projection(query_excerpt.strip())
        if not q_proj.normalized_text:
            return None
        norm_idx = doc_proj.normalized_text.find(q_proj.normalized_text)
        if norm_idx < 0:
            return None
        return doc_proj.map_norm_span_to_raw(norm_idx, norm_idx + len(q_proj.normalized_text))

    def _verify_conformal_invariants(
        self,
        raw_text: str,
        sections: Sequence,
        hs_spans: Sequence,
        tokens: Sequence,
    ) -> int:
        max_drift = 0
        for sec in sections:
            actual = raw_text[sec.raw_start : sec.raw_end]
            if actual != sec.raw_excerpt:
                max_drift = max(max_drift, abs(len(actual) - len(sec.raw_excerpt)) + 1)
        for span in hs_spans:
            actual = raw_text[span.raw_start : span.raw_end]
            if actual != span.raw_hs_text:
                max_drift = max(max_drift, abs(len(actual) - len(span.raw_hs_text)) + 1)
        for tok in tokens:
            actual = raw_text[tok.raw_start : tok.raw_end]
            if actual != tok.raw_excerpt:
                max_drift = max(max_drift, abs(len(actual) - len(tok.raw_excerpt)) + 1)
        return max_drift
