"""M2 报关员多轮归类咨询与属性槽位继承契约定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class SlotUpdateKind(str, Enum):
    INTRODUCED = "introduced"
    INHERITED = "inherited"
    OVERRIDDEN = "overridden"
    APPENDED = "appended"


@dataclass(frozen=True)
class DialogueTurn:
    """单轮报关员或关务顾问发言记录。"""

    turn_index: int
    speaker: str
    text: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SlotProvenance:
    """单个商品属性槽位的来源追踪与继承/改写记录。"""

    slot_name: str
    value: str
    source_turn: int
    update_kind: SlotUpdateKind
    previous_value: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["update_kind"] = self.update_kind.value
        return payload


@dataclass(frozen=True)
class MergedConsultationContext:
    """融合多轮上下文后的结构化归类检索意图与属性槽位快照。"""

    session_id: str
    turn_count: int
    latest_utterance: str
    rewritten_query: str
    active_slots: dict[str, str]
    slot_provenance: tuple[SlotProvenance, ...]
    inherited_slot_names: tuple[str, ...]
    overridden_slot_names: tuple[str, ...]
    mentioned_hs_codes: tuple[str, ...]
    referenced_ruling_ids: tuple[str, ...]
    anaphora_resolved: bool
    customs_domain_signal: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turn_count": self.turn_count,
            "latest_utterance": self.latest_utterance,
            "rewritten_query": self.rewritten_query,
            "active_slots": dict(self.active_slots),
            "slot_provenance": [item.to_dict() for item in self.slot_provenance],
            "inherited_slot_names": list(self.inherited_slot_names),
            "overridden_slot_names": list(self.overridden_slot_names),
            "mentioned_hs_codes": list(self.mentioned_hs_codes),
            "referenced_ruling_ids": list(self.referenced_ruling_ids),
            "anaphora_resolved": self.anaphora_resolved,
            "customs_domain_signal": round(self.customs_domain_signal, 4),
        }
