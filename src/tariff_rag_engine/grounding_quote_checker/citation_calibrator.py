"""温度校准概率缩放、OOD 拒答判定与逐句税号证据保形核验核心实现。"""

from __future__ import annotations

import math
from typing import Sequence

from tariff_rag_engine.grounding_quote_checker.contracts import (
    CalibrationDiagnostics,
    DraftClaimSentence,
)
from tariff_rag_engine.ruling_hybrid_matcher.contracts import RetrievedRulingHit


def temperature_scaled_sigmoid(logit: float, temperature: float) -> float:
    """对原始证据 logit 执行温度缩放 Sigmoid 校准。"""
    if temperature <= 0.0:
        raise ValueError("temperature must be strictly positive")
    scaled = max(-30.0, min(30.0, logit / temperature))
    return 1.0 / (1.0 + math.exp(-scaled))


def compute_evidence_logit(
    top_hit: RetrievedRulingHit | None,
    second_hit: RetrievedRulingHit | None,
    customs_domain_signal: float,
) -> float:
    """将词法饱和度、语义余弦、词元覆盖率与领域信号融合为连续证据 logit。"""
    if top_hit is None:
        return -6.0
    lex_strength = 1.0 - math.exp(-max(0.0, top_hit.lexical_score) / 4.2)
    sem_strength = max(0.0, min(1.0, top_hit.semantic_score))
    overlap = max(0.0, min(1.0, top_hit.term_overlap_ratio))
    margin = (
        max(0.0, top_hit.rrf_score - second_hit.rrf_score) * 35.0
        if second_hit is not None
        else 0.35
    )
    domain_centered = (max(0.0, min(1.0, customs_domain_signal)) - 0.35) * 3.8
    raw_logit = (
        -2.45
        + 2.50 * lex_strength
        + 2.15 * sem_strength
        + 2.20 * overlap
        + min(0.85, margin)
        + domain_centered
    )
    return raw_logit


def compute_calibration_diagnostics(
    logits: Sequence[float],
    labels: Sequence[int],
    temperature: float,
    num_bins: int = 5,
) -> CalibrationDiagnostics:
    """计算指定温度下的 Expected Calibration Error (ECE) 与 Brier Score。"""
    if len(logits) != len(labels) or not logits:
        return CalibrationDiagnostics(
            temperature=temperature, ece=0.0, brier_score=0.0, sample_count=0
        )
    probs = [temperature_scaled_sigmoid(z, temperature) for z in logits]
    n = len(probs)
    brier = sum((p - float(y)) ** 2 for p, y in zip(probs, labels)) / n

    ece = 0.0
    for b_idx in range(num_bins):
        lo = b_idx / num_bins
        hi = (b_idx + 1) / num_bins
        bucket = [
            (p, float(y))
            for p, y in zip(probs, labels)
            if (lo <= p < hi) or (b_idx == num_bins - 1 and p == 1.0)
        ]
        if not bucket:
            continue
        avg_conf = sum(p for p, _ in bucket) / len(bucket)
        avg_acc = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_conf - avg_acc)

    return CalibrationDiagnostics(
        temperature=temperature,
        ece=ece,
        brier_score=brier,
        sample_count=n,
    )


def fit_optimal_temperature(
    logits: Sequence[float],
    labels: Sequence[int],
    min_temp: float = 0.5,
    max_temp: float = 4.0,
    steps: int = 70,
) -> CalibrationDiagnostics:
    """在验证集上以最小负对数似然（NLL）拟合最优温度标量 T（纯标准库实现）。"""
    if len(logits) != len(labels) or not logits:
        raise ValueError("logits and labels must be non-empty and same length")
    best_t = 1.0
    best_nll = float("inf")
    step_size = (max_temp - min_temp) / max(1, steps)
    eps = 1e-12
    for idx in range(steps + 1):
        t = min_temp + idx * step_size
        nll = 0.0
        for z, y in zip(logits, labels):
            p = temperature_scaled_sigmoid(z, t)
            p_clip = max(eps, min(1.0 - eps, p))
            nll -= (y * math.log(p_clip) + (1 - y) * math.log(1.0 - p_clip))
        nll /= len(logits)
        if nll < best_nll:
            best_nll = nll
            best_t = t
    return compute_calibration_diagnostics(logits, labels, best_t)


def build_grounded_draft_from_hits(
    hits: Sequence[RetrievedRulingHit],
    max_sentences: int = 2,
) -> list[DraftClaimSentence]:
    """根据已裁剪的生效检索命中记录构造带税号与原文摘录的候选归类句。"""
    drafts: list[DraftClaimSentence] = []
    for idx, hit in enumerate(hits[: max(1, max_sentences)]):
        if idx == 0:
            sentence = (
                f"依据现行有效预裁定 {hit.ruling_id}（口岸范围 {hit.port_scope}），"
                f"申报商品应归入税则号列 {hit.hs_code}（{hit.title}）。"
            )
        else:
            sentence = (
                f"补充参考生效裁定 {hit.ruling_id}（税则号列 {hit.hs_code}），"
                f"可作为同关区核对佐证。"
            )
        drafts.append(
            DraftClaimSentence(
                sentence=sentence,
                cited_ruling_id=hit.ruling_id,
                cited_hs_code=hit.hs_code,
                quote_excerpt=hit.best_section_excerpt,
            )
        )
    return drafts
