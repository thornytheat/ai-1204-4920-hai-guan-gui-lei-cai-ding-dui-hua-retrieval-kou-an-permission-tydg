"""M1 预裁定公告条文切分与保形 Offset 索引契约定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class SectionKind(str, Enum):
    BULLETIN_HEADER = "bulletin_header"
    COMMODITY_SPEC = "commodity_spec"
    CLASSIFICATION_DECISION = "classification_decision"
    LEGAL_BASIS = "legal_basis"
    EFFECTIVE_NOTICE = "effective_notice"
    GENERAL_CLAUSE = "general_clause"


@dataclass(frozen=True)
class ConformalTextProjection:
    """原文与规范化文本之间的字符级双射/保形映射表。"""

    raw_text: str
    normalized_text: str
    norm_to_raw_start: tuple[int, ...]
    norm_to_raw_end: tuple[int, ...]

    def map_norm_span_to_raw(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        if not self.normalized_text or norm_start >= norm_end:
            return (0, 0)
        clamped_start = max(0, min(norm_start, len(self.normalized_text) - 1))
        clamped_end = max(clamped_start + 1, min(norm_end, len(self.normalized_text)))
        raw_start = self.norm_to_raw_start[clamped_start]
        raw_end = self.norm_to_raw_end[clamped_end - 1]
        return (raw_start, raw_end)

    def raw_slice_for_norm_span(self, norm_start: int, norm_end: int) -> str:
        raw_start, raw_end = self.map_norm_span_to_raw(norm_start, norm_end)
        return self.raw_text[raw_start:raw_end]


@dataclass(frozen=True)
class ConformalToken:
    """携带原文精确 [raw_start, raw_end) 偏移量的中英混排词元。"""

    normalized_term: str
    raw_excerpt: str
    raw_start: int
    raw_end: int
    token_kind: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExtractedHsSpan:
    """从预裁定原文中提取的税则号列及其精确原文偏移区间。"""

    normalized_hs_code: str
    raw_hs_text: str
    raw_start: int
    raw_end: int
    section_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ParsedRulingSection:
    """切分后的预裁定结构化条文切片。"""

    ruling_id: str
    section_id: str
    kind: SectionKind
    heading: str
    raw_excerpt: str
    normalized_text: str
    raw_start: int
    raw_end: int
    hs_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["kind"] = self.kind.value
        return payload


@dataclass(frozen=True)
class ParsedRulingDocument:
    """完整的预裁定公告解析结果。"""

    ruling_id: str
    raw_text: str
    normalized_text: str
    sections: tuple[ParsedRulingSection, ...]
    hs_spans: tuple[ExtractedHsSpan, ...]
    tokens: tuple[ConformalToken, ...]
    max_offset_drift: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ruling_id": self.ruling_id,
            "section_count": len(self.sections),
            "hs_codes": sorted({span.normalized_hs_code for span in self.hs_spans}),
            "hs_spans": [span.to_dict() for span in self.hs_spans],
            "sections": [sec.to_dict() for sec in self.sections],
            "token_count": len(self.tokens),
            "max_offset_drift": self.max_offset_drift,
        }
