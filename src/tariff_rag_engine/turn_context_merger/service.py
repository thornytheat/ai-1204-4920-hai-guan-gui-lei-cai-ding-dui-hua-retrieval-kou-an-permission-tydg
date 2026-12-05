"""M2 报关员多轮对话上下文融合与查询改写服务门面。"""

from __future__ import annotations

from typing import Any, Sequence

from tariff_rag_engine.turn_context_merger.contracts import (
    DialogueTurn,
    MergedConsultationContext,
)
from tariff_rag_engine.turn_context_merger.slot_dialogue_fuser import (
    compute_customs_domain_signal,
    fuse_dialogue_slots,
)


class TurnContextMergerService:
    """将报关员多轮追问融合为结构化槽位快照与自包含检索查询。"""

    def __init__(self, max_history_turns: int = 12) -> None:
        if max_history_turns < 1:
            raise ValueError("max_history_turns must be >= 1")
        self.max_history_turns = max_history_turns

    def coerce_turns(self, raw_turns: Sequence[DialogueTurn | dict[str, Any]]) -> list[DialogueTurn]:
        """将原始 JSON 字典列表规范化为 DialogueTurn 对象序列。"""
        coerced: list[DialogueTurn] = []
        for idx, item in enumerate(raw_turns, start=1):
            if isinstance(item, DialogueTurn):
                coerced.append(item)
            else:
                coerced.append(
                    DialogueTurn(
                        turn_index=int(item.get("turn_index", idx)),
                        speaker=str(item.get("speaker", "broker")),
                        text=str(item.get("text", "")).strip(),
                    )
                )
        return coerced[-self.max_history_turns :]

    def merge_turns(
        self,
        session_id: str,
        turns: Sequence[DialogueTurn | dict[str, Any]],
        default_port_district: str | None = None,
    ) -> MergedConsultationContext:
        """执行多轮上下文槽位继承/覆盖并构建改写后的检索文本。"""
        coerced = self.coerce_turns(turns)
        if not coerced:
            raise ValueError("consultation turns must not be empty")
        (
            active_slots,
            provenance,
            inherited_names,
            overridden_names,
            mentioned_hs,
            referenced_rulings,
            anaphora_resolved,
        ) = fuse_dialogue_slots(coerced, default_port_district=default_port_district)

        domain_signal = compute_customs_domain_signal(coerced, active_slots)
        latest_utterance = coerced[-1].text
        rewritten = self._compose_rewritten_query(coerced, active_slots, domain_signal)

        return MergedConsultationContext(
            session_id=session_id,
            turn_count=len(coerced),
            latest_utterance=latest_utterance,
            rewritten_query=rewritten,
            active_slots=active_slots,
            slot_provenance=provenance,
            inherited_slot_names=inherited_names,
            overridden_slot_names=overridden_names,
            mentioned_hs_codes=mentioned_hs,
            referenced_ruling_ids=referenced_rulings,
            anaphora_resolved=anaphora_resolved,
            customs_domain_signal=domain_signal,
        )

    def _compose_rewritten_query(
        self,
        turns: Sequence[DialogueTurn],
        active_slots: dict[str, str],
        domain_signal: float,
    ) -> str:
        if domain_signal < 0.15 and not active_slots:
            return turns[-1].text
        ordered_keys = (
            "commodity_name",
            "usage_purpose",
            "material",
            "electrical_spec",
            "trade_mode",
            "port_district",
            "hs_hint",
        )
        slot_fragments = [active_slots[k] for k in ordered_keys if k in active_slots]
        latest = turns[-1].text
        if not slot_fragments:
            return latest
        prefix = " ".join(slot_fragments)
        return f"{prefix} | {latest}"
