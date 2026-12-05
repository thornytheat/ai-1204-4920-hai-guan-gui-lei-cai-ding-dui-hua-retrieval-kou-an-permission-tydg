"""M1 预裁定公告条文切分与字符级保形 Offset 索引公开门面。"""

from tariff_rag_engine.ruling_section_parser.contracts import (
    ConformalTextProjection,
    ConformalToken,
    ExtractedHsSpan,
    ParsedRulingDocument,
    ParsedRulingSection,
    SectionKind,
)
from tariff_rag_engine.ruling_section_parser.service import RulingSectionParserService

__all__ = [
    "ConformalTextProjection",
    "ConformalToken",
    "ExtractedHsSpan",
    "ParsedRulingDocument",
    "ParsedRulingSection",
    "RulingSectionParserService",
    "SectionKind",
]
