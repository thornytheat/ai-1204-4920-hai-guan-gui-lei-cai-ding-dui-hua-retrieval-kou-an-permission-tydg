"""M2 报关员多轮归类追问上下文融合与商品属性槽位继承公开门面。"""

from tariff_rag_engine.turn_context_merger.contracts import (
    DialogueTurn,
    MergedConsultationContext,
    SlotProvenance,
    SlotUpdateKind,
)
from tariff_rag_engine.turn_context_merger.service import TurnContextMergerService

__all__ = [
    "DialogueTurn",
    "MergedConsultationContext",
    "SlotProvenance",
    "SlotUpdateKind",
    "TurnContextMergerService",
]
