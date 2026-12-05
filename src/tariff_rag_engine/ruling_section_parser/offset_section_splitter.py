"""海关预裁定公告条文切分与字符级 [start, end) Offset 保形映射核心实现。"""

from __future__ import annotations

import re
import unicodedata
from typing import Sequence

from tariff_rag_engine.ruling_section_parser.contracts import (
    ConformalTextProjection,
    ConformalToken,
    ExtractedHsSpan,
    ParsedRulingSection,
    SectionKind,
)

SECTION_MARKER_RE = re.compile(r"【([^】]{2,20})】")
HS_CODE_NORM_RE = re.compile(r"(?<!\d)(\d{4})[\.\s-]?(\d{4}(?:\d{2})?)(?!\d)")
ASCII_TECH_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[._/-][a-z0-9]+)*", re.IGNORECASE)
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

HEADING_KIND_MAP: dict[str, SectionKind] = {
    "公告编号": SectionKind.BULLETIN_HEADER,
    "裁定编号": SectionKind.BULLETIN_HEADER,
    "品名规格": SectionKind.COMMODITY_SPEC,
    "商品描述": SectionKind.COMMODITY_SPEC,
    "归类决定": SectionKind.CLASSIFICATION_DECISION,
    "归类意见": SectionKind.CLASSIFICATION_DECISION,
    "依据条款": SectionKind.LEGAL_BASIS,
    "归类依据": SectionKind.LEGAL_BASIS,
    "生效说明": SectionKind.EFFECTIVE_NOTICE,
    "废止说明": SectionKind.EFFECTIVE_NOTICE,
}


def build_conformal_projection(raw_text: str) -> ConformalTextProjection:
    """逐字符群构建 NFKC 规范化文本与原文 [start, end) 偏移量保形映射。

    关键点：
    1. 将基字符与其后续组合附加符号（combining mark, Mn/Mc/Me）聚合为同一原文簇 [cluster_start, cluster_end)。
    2. 对每个原文簇单独执行 NFKC 规范化并转小写（同时处理全角数字/字母/标点与下标/连字扩展）。
    3. 规范化输出可能展开为多字符（如 ℃ -> °c, ﬁ -> fi），每个规范化字符都记录对应原文簇精确范围，
       确保任意规范化匹配区间回映到原文时零偏移漂移。
    """
    norm_chars: list[str] = []
    start_map: list[int] = []
    end_map: list[int] = []

    idx = 0
    total_len = len(raw_text)
    while idx < total_len:
        cluster_start = idx
        idx += 1
        while idx < total_len and unicodedata.combining(raw_text[idx]) != 0:
            idx += 1
        cluster_end = idx
        raw_cluster = raw_text[cluster_start:cluster_end]

        nfkc_cluster = unicodedata.normalize("NFKC", raw_cluster)
        # 剥离分解后残留的组合音标以支持 Café 与 Cafe 等价检索，但保留原文偏移簇
        stripped_cluster = "".join(
            ch for ch in unicodedata.normalize("NFD", nfkc_cluster)
            if unicodedata.category(ch) != "Mn"
        )
        folded = stripped_cluster.lower() if stripped_cluster else nfkc_cluster.lower()
        # 将中文全角句点、间隔号统一映射为半角点号以便税号识别
        folded = folded.replace("。", ".").replace("·", ".").replace("．", ".")
        if not folded:
            continue
        for out_ch in folded:
            norm_chars.append(out_ch)
            start_map.append(cluster_start)
            end_map.append(cluster_end)

    return ConformalTextProjection(
        raw_text=raw_text,
        normalized_text="".join(norm_chars),
        norm_to_raw_start=tuple(start_map),
        norm_to_raw_end=tuple(end_map),
    )


def format_canonical_hs_code(head_4: str, tail_digits: str) -> str:
    """将 8 位或 10 位税则号列规范化为 XXXX.XXXX 或 XXXX.XXXXXX 格式。"""
    return f"{head_4}.{tail_digits}"


def extract_conformal_hs_spans(
    projection: ConformalTextProjection,
    sections: Sequence[ParsedRulingSection],
) -> tuple[ExtractedHsSpan, ...]:
    """在规范化文本上识别全角/半角税号，并回映至原文精确字符偏移区间。"""
    extracted: list[ExtractedHsSpan] = []
    seen_ranges: set[tuple[int, int]] = set()
    for match in HS_CODE_NORM_RE.finditer(projection.normalized_text):
        head_4, tail = match.group(1), match.group(2)
        canonical_hs = format_canonical_hs_code(head_4, tail)
        raw_start, raw_end = projection.map_norm_span_to_raw(match.start(), match.end())
        if (raw_start, raw_end) in seen_ranges:
            continue
        seen_ranges.add((raw_start, raw_end))
        raw_hs_text = projection.raw_text[raw_start:raw_end]
        owner_section = "SEC-0"
        for sec in sections:
            if sec.raw_start <= raw_start and raw_end <= sec.raw_end:
                owner_section = sec.section_id
                break
        extracted.append(
            ExtractedHsSpan(
                normalized_hs_code=canonical_hs,
                raw_hs_text=raw_hs_text,
                raw_start=raw_start,
                raw_end=raw_end,
                section_id=owner_section,
            )
        )
    return tuple(extracted)


def split_ruling_into_sections(
    ruling_id: str,
    raw_text: str,
    max_section_chars: int = 480,
) -> tuple[ParsedRulingSection, ...]:
    """按预裁定公告标头【品名规格】/【归类决定】等切分条文，保证 raw_text[start:end] 严丝合缝。"""
    if not raw_text:
        return ()
    markers = list(SECTION_MARKER_RE.finditer(raw_text))
    raw_blocks: list[tuple[str, SectionKind, int, int]] = []
    if not markers:
        raw_blocks.append(("正文条款", SectionKind.GENERAL_CLAUSE, 0, len(raw_text)))
    else:
        if markers[0].start() > 0:
            prefix = raw_text[: markers[0].start()]
            if prefix.strip():
                lead_start = len(prefix) - len(prefix.lstrip())
                lead_end = len(prefix.rstrip())
                raw_blocks.append(("前置说明", SectionKind.BULLETIN_HEADER, lead_start, lead_end))
        for pos, marker in enumerate(markers):
            heading = marker.group(1).strip()
            block_start = marker.start()
            block_end = markers[pos + 1].start() if pos + 1 < len(markers) else len(raw_text)
            trimmed_end = block_end
            while trimmed_end > block_start and raw_text[trimmed_end - 1] in "\r\n \t":
                trimmed_end -= 1
            kind = HEADING_KIND_MAP.get(heading, SectionKind.GENERAL_CLAUSE)
            raw_blocks.append((heading, kind, block_start, trimmed_end))

    sections: list[ParsedRulingSection] = []
    sec_counter = 0
    for heading, kind, b_start, b_end in raw_blocks:
        cursor = b_start
        while cursor < b_end:
            chunk_end = min(b_end, cursor + max_section_chars)
            if chunk_end < b_end:
                # 优先在句末标点截断，保持语义完整
                window = raw_text[cursor:chunk_end]
                cut = max(window.rfind("。"), window.rfind("；"), window.rfind("\n"))
                if cut > max_section_chars // 3:
                    chunk_end = cursor + cut + 1
            excerpt = raw_text[cursor:chunk_end]
            proj = build_conformal_projection(excerpt)
            hs_found = tuple(
                sorted(
                    {
                        format_canonical_hs_code(m.group(1), m.group(2))
                        for m in HS_CODE_NORM_RE.finditer(proj.normalized_text)
                    }
                )
            )
            sec_counter += 1
            sections.append(
                ParsedRulingSection(
                    ruling_id=ruling_id,
                    section_id=f"{ruling_id}#S{sec_counter:02d}",
                    kind=kind,
                    heading=heading,
                    raw_excerpt=excerpt,
                    normalized_text=proj.normalized_text,
                    raw_start=cursor,
                    raw_end=chunk_end,
                    hs_codes=hs_found,
                )
            )
            cursor = chunk_end
    return tuple(sections)


def tokenize_with_conformal_offsets(projection: ConformalTextProjection) -> tuple[ConformalToken, ...]:
    """在中英混排与全角数字文本上产出带精确原文 [raw_start, raw_end) 偏移的词元序列。"""
    tokens: list[ConformalToken] = []
    norm_text = projection.normalized_text

    # 1. 优先提取规范化税则号列词元
    for match in HS_CODE_NORM_RE.finditer(norm_text):
        canonical = format_canonical_hs_code(match.group(1), match.group(2))
        r_start, r_end = projection.map_norm_span_to_raw(match.start(), match.end())
        tokens.append(
            ConformalToken(
                normalized_term=canonical,
                raw_excerpt=projection.raw_text[r_start:r_end],
                raw_start=r_start,
                raw_end=r_end,
                token_kind="hs_code",
            )
        )

    # 2. 提取英文/数字型号词元（如 igbt, 1200v, module-a1, canopen, 316l）
    for match in ASCII_TECH_TOKEN_RE.finditer(norm_text):
        term = match.group(0).strip("._/-")
        if len(term) < 2:
            continue
        r_start, r_end = projection.map_norm_span_to_raw(match.start(), match.end())
        tokens.append(
            ConformalToken(
                normalized_term=term,
                raw_excerpt=projection.raw_text[r_start:r_end],
                raw_start=r_start,
                raw_end=r_end,
                token_kind="ascii_tech",
            )
        )

    # 3. 提取中文连续片段的双字与单字词元（兼顾海关专业名词精确召回）
    for match in CJK_RUN_RE.finditer(norm_text):
        run_text = match.group(0)
        run_base = match.start()
        if len(run_text) == 1:
            r_start, r_end = projection.map_norm_span_to_raw(run_base, run_base + 1)
            tokens.append(
                ConformalToken(
                    normalized_term=run_text,
                    raw_excerpt=projection.raw_text[r_start:r_end],
                    raw_start=r_start,
                    raw_end=r_end,
                    token_kind="cjk_unigram",
                )
            )
            continue
        for offset in range(len(run_text) - 1):
            bg = run_text[offset : offset + 2]
            r_start, r_end = projection.map_norm_span_to_raw(run_base + offset, run_base + offset + 2)
            tokens.append(
                ConformalToken(
                    normalized_term=bg,
                    raw_excerpt=projection.raw_text[r_start:r_end],
                    raw_start=r_start,
                    raw_end=r_end,
                    token_kind="cjk_bigram",
                )
            )

    tokens.sort(key=lambda item: (item.raw_start, item.raw_end, item.token_kind))
    return tuple(tokens)
