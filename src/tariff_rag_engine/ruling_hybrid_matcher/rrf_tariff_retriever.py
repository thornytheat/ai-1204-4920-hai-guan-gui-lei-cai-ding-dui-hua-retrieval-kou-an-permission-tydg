"""税则 BM25 词法通道、纯标准库语义向量通道与 RRF 秩融合打分核心。"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from typing import Sequence

from tariff_rag_engine.abolish_chain_resolver.contracts import CustomsRulingRecord
from tariff_rag_engine.ruling_hybrid_matcher.contracts import RetrievedRulingHit
from tariff_rag_engine.ruling_section_parser.contracts import ParsedRulingDocument, ParsedRulingSection

# 海关领域核心语义概念簇，用于在零外部模型下构造稳定的语义投影子空间
CUSTOMS_SEMANTIC_CONCEPTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("semiconductor_power", ("igbt", "晶体管", "半导体", "功率模块", "1200v", "门极", "8541", "铜基板")),
    ("servo_inverter", ("伺服", "驱动器", "变流器", "逆变", "pwm", "canopen", "380v", "8504", "涂布")),
    ("lidar_optics", ("激光雷达", "lidar", "905nm", "vcsel", "透镜", "光学", "9013", "固态")),
    ("battery_separator", ("锂电池", "隔膜", "聚乙烯", "微孔", "陶瓷", "氧化铝", "泡沫", "3921", "3920")),
    ("industrial_valve", ("隔膜阀", "阀门", "气动", "316l", "ptfe", "dn25", "8481", "不锈钢")),
    ("customs_bonded", ("保税", "口岸", "关区", "预裁定", "税则", "归类", "申报", "进口")),
)


def _term_weight(term: str) -> float:
    if "." in term and len(term) >= 9 and term[:4].isdigit():
        return 2.4
    if term.isascii() and any(ch.isalpha() for ch in term):
        return 1.45
    return 1.0


def build_dense_semantic_vector(terms: Sequence[str], dim: int = 64) -> tuple[float, ...]:
    """基于哈希特征投影 + 海关领域概念槽位构建 L2 归一化稠密向量（纯标准库实现）。"""
    vec = [0.0] * dim
    if not terms:
        return tuple(vec)
    counts = Counter(terms)
    concept_base = dim - len(CUSTOMS_SEMANTIC_CONCEPTS)
    joined_terms = " ".join(counts.keys()).lower()

    for term, freq in counts.items():
        weight = (1.0 + math.log(freq)) * _term_weight(term)
        digest = hashlib.blake2b(term.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "little") % max(1, concept_base)
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * weight

    for offset, (_, cues) in enumerate(CUSTOMS_SEMANTIC_CONCEPTS):
        slot = concept_base + offset
        if 0 <= slot < dim:
            hits = sum(1 for cue in cues if cue in joined_terms)
            if hits > 0:
                vec[slot] += 1.6 * math.sqrt(float(hits))

    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return tuple(0.0 for _ in range(dim))
    return tuple(v / norm for v in vec)


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    raw = sum(a * b for a, b in zip(vec_a, vec_b))
    return max(0.0, min(1.0, raw))


def compute_bm25_scores(
    query_terms: Sequence[str],
    doc_terms_list: Sequence[Sequence[str]],
    *,
    k1: float = 1.4,
    b: float = 0.72,
    scale: float = 1.0,
) -> list[float]:
    """在已裁剪的合法文档子集上计算 Okapi BM25 词法相关性分数。"""
    if scale <= 0.0:
        raise ValueError("lexical_scale must be strictly positive")
    n_docs = len(doc_terms_list)
    if n_docs == 0 or not query_terms:
        return [0.0] * n_docs

    avgdl = sum(len(d) for d in doc_terms_list) / max(1, n_docs)
    df: Counter[str] = Counter()
    tf_list: list[Counter[str]] = []
    for d_terms in doc_terms_list:
        c = Counter(d_terms)
        tf_list.append(c)
        for t in c:
            df[t] += 1

    unique_q = list(dict.fromkeys(query_terms))
    scores: list[float] = []
    for doc_idx, tf_map in enumerate(tf_list):
        doc_len = max(1, len(doc_terms_list[doc_idx]))
        total = 0.0
        for q_term in unique_q:
            tf = tf_map.get(q_term, 0)
            if tf <= 0:
                continue
            doc_freq = df.get(q_term, 0)
            idf = math.log(1.0 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))
            denom = tf + k1 * (1.0 - b + b * (doc_len / max(1.0, avgdl)))
            total += _term_weight(q_term) * idf * (tf * (k1 + 1.0) / denom)
        scores.append(total * scale)
    return scores


def select_best_section(
    query_term_set: set[str],
    parsed_doc: ParsedRulingDocument,
) -> ParsedRulingSection:
    """在命中的预裁定中选取与查询最相关且优先含归类决定/税号的切片。"""
    if not parsed_doc.sections:
        return ParsedRulingSection(
            ruling_id=parsed_doc.ruling_id,
            section_id=f"{parsed_doc.ruling_id}#S00",
            kind=parsed_doc.sections[0].kind if parsed_doc.sections else None,  # type: ignore[arg-type]
            heading="全文",
            raw_excerpt=parsed_doc.raw_text,
            normalized_text=parsed_doc.normalized_text,
            raw_start=0,
            raw_end=len(parsed_doc.raw_text),
            hs_codes=(),
        )

    best = parsed_doc.sections[0]
    best_score = -1.0
    for sec in parsed_doc.sections:
        sec_norm = sec.normalized_text
        overlap = sum(1 for t in query_term_set if t and t in sec_norm)
        kind_bonus = 2.5 if sec.kind.value == "classification_decision" else (
            1.2 if sec.kind.value == "commodity_spec" else 0.3
        )
        hs_bonus = 1.5 if sec.hs_codes else 0.0
        score = overlap + kind_bonus + hs_bonus
        if score > best_score:
            best_score = score
            best = sec
    return best


def fuse_channels_with_rrf(
    records: Sequence[CustomsRulingRecord],
    parsed_docs: Sequence[ParsedRulingDocument],
    query_terms: Sequence[str],
    doc_terms_list: Sequence[Sequence[str]],
    *,
    rrf_k: int = 60,
    lexical_weight: float = 0.55,
    semantic_weight: float = 0.45,
    bm25_k1: float = 1.4,
    bm25_b: float = 0.72,
    vector_dim: int = 64,
    lexical_scale: float = 1.0,
    semantic_scale: float = 1.0,
    top_k: int = 5,
) -> tuple[RetrievedRulingHit, ...]:
    """执行 BM25 + 语义余弦的 RRF 秩融合（单通道正数常数倍缩放严格不变，）。"""
    if lexical_scale <= 0.0 or semantic_scale <= 0.0:
        raise ValueError("channel scales must be strictly positive")
    if not records:
        return ()

    lex_scores = compute_bm25_scores(
        query_terms, doc_terms_list, k1=bm25_k1, b=bm25_b, scale=lexical_scale
    )
    q_vec = build_dense_semantic_vector(query_terms, dim=vector_dim)
    sem_scores = [
        cosine_similarity(q_vec, build_dense_semantic_vector(d_terms, dim=vector_dim)) * semantic_scale
        for d_terms in doc_terms_list
    ]

    indices = list(range(len(records)))
    # 按分数降序、ruling_id 升序稳定排序，获取 1-based 通道名次
    lex_order = sorted(indices, key=lambda i: (-lex_scores[i], records[i].ruling_id))
    sem_order = sorted(indices, key=lambda i: (-sem_scores[i], records[i].ruling_id))
    lex_rank = {idx: rank for rank, idx in enumerate(lex_order, start=1)}
    sem_rank = {idx: rank for rank, idx in enumerate(sem_order, start=1)}

    q_set = set(query_terms)
    hits: list[RetrievedRulingHit] = []
    for i, rec in enumerate(records):
        l_rank = lex_rank[i]
        s_rank = sem_rank[i]
        rrf = lexical_weight / (rrf_k + l_rank) + semantic_weight / (rrf_k + s_rank)
        d_set = set(doc_terms_list[i])
        overlap = (len(q_set & d_set) / max(1, len(q_set))) if q_set else 0.0
        best_sec = select_best_section(q_set, parsed_docs[i])
        hits.append(
            RetrievedRulingHit(
                ruling_id=rec.ruling_id,
                hs_code=rec.hs_code,
                title=rec.title,
                port_scope=rec.port_scope,
                version=rec.version,
                rrf_score=rrf,
                lexical_score=lex_scores[i],
                semantic_score=sem_scores[i],
                lexical_rank=l_rank,
                semantic_rank=s_rank,
                term_overlap_ratio=overlap,
                best_section_id=best_sec.section_id,
                best_section_excerpt=best_sec.raw_excerpt,
                best_section_start=best_sec.raw_start,
                best_section_end=best_sec.raw_end,
                raw_text=rec.raw_text,
            )
        )

    # RRF 分数仅依赖两通道排名，单通道正数倍缩放不改变 l_rank、s_rank 与最终排序
    hits.sort(
        key=lambda h: (
            -round(h.rrf_score, 12),
            h.lexical_rank + h.semantic_rank,
            h.ruling_id,
        )
    )
    return tuple(hits[: max(1, top_k)])
