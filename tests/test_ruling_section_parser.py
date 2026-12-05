"""M1 ruling_section_parser 独立单元测试（含  保形 Offset 核验）。"""

from __future__ import annotations

import unittest

from tariff_rag_engine.ruling_section_parser import (
    RulingSectionParserService,
    SectionKind,
)


class TestRulingSectionParser(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = RulingSectionParserService(max_section_chars=240)

    def test_parse_standard_sections_with_exact_slices(self) -> None:
        raw = (
            "【公告编号】GACC-2025-0201\n"
            "【品名规格】工业变频器用 IGBT 功率模块，额定电压1200V。\n"
            "【归类决定】归入税则号列 8541.5900（其他半导体器件）。\n"
            "【依据条款】依据归类总规则一及第八十五章注释十二。"
        )
        doc = self.parser.parse_ruling("GACC-2025-0201", raw)
        self.assertEqual(doc.max_offset_drift, 0)
        self.assertEqual(len(doc.sections), 4)
        self.assertEqual(doc.sections[1].kind, SectionKind.COMMODITY_SPEC)
        self.assertEqual(doc.sections[2].kind, SectionKind.CLASSIFICATION_DECISION)
        for sec in doc.sections:
            self.assertEqual(raw[sec.raw_start : sec.raw_end], sec.raw_excerpt)

    def test_fullwidth_hs_and_unicode_conformal_offset(self) -> None:
        """全角税号、组合音标与兼容扩展字符映射回原文偏移零漂移。"""
        raw = (
            "【公告编号】GACC-2025-FW01\n"
            "【品名规格】Cafe\u0301级温控模组（Module-Ａ１，耐温125℃），含Al₂O₃基板。\n"
            "【归类决定】税则号列 ８５４１．５９００，备选对照 ３９２１．１９９０。"
        )
        doc = self.parser.parse_ruling("GACC-2025-FW01", raw)
        self.assertEqual(doc.max_offset_drift, 0)
        hs_codes = [s.normalized_hs_code for s in doc.hs_spans]
        self.assertEqual(hs_codes, ["8541.5900", "3921.1990"])
        self.assertEqual(
            raw[doc.hs_spans[0].raw_start : doc.hs_spans[0].raw_end],
            "８５４１．５９００",
        )
        self.assertEqual(
            raw[doc.hs_spans[1].raw_start : doc.hs_spans[1].raw_end],
            "３９２１．１９９０",
        )
        for tok in doc.tokens:
            self.assertEqual(raw[tok.raw_start : tok.raw_end], tok.raw_excerpt)

    def test_combining_mark_and_ligature_expansion_zero_drift(self) -> None:
        """连字 ﬁ 展开与组合重音符折叠后回映原文不发生右移错位。"""
        raw = "ﬁlter模组与Re\u0301sume\u0301标签，归入税则号列 ９０１３．８０９０。"
        proj = self.parser.project_text(raw)
        idx = proj.normalized_text.index("9013.8090")
        raw_start, raw_end = proj.map_norm_span_to_raw(idx, idx + len("9013.8090"))
        self.assertEqual(raw[raw_start:raw_end], "９０１３．８０９０")

    def test_locate_quote_offset_matches_normalized_hs_in_fullwidth_source(self) -> None:
        raw = "【归类决定】自2025年起归入税则号列 ８５４１．５９００（其他半导体器件）。"
        span = self.parser.locate_quote_offset(raw, "8541.5900")
        self.assertIsNotNone(span)
        assert span is not None
        self.assertEqual(raw[span[0] : span[1]], "８５４１．５９００")

    def test_long_section_splits_cleanly_at_sentence_boundary(self) -> None:
        parser = RulingSectionParserService(max_section_chars=80)
        raw = (
            "【品名规格】"
            + "工业级高精度直流无刷伺服电机驱动控制单元用于锂电涂布产线。"
            + "内置三相整流桥与PWM逆变器并支持CANopen通信协议。"
            + "外壳采用316L不锈钢防尘防腐封装并带冷却风道。"
        )
        doc = parser.parse_ruling("LONG-001", raw)
        self.assertGreaterEqual(len(doc.sections), 2)
        self.assertEqual(doc.max_offset_drift, 0)
        reconstructed = "".join(sec.raw_excerpt for sec in doc.sections)
        self.assertEqual(reconstructed, raw)

    def test_empty_ruling_id_or_small_chunk_rejected(self) -> None:
        with self.assertRaises(ValueError):
            RulingSectionParserService(max_section_chars=16)
        with self.assertRaises(ValueError):
            self.parser.parse_ruling("   ", "【归类决定】8541.5900")


if __name__ == "__main__":
    unittest.main()
