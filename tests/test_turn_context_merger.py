"""M2 turn_context_merger 独立单元测试。"""

from __future__ import annotations

import unittest

from tariff_rag_engine.turn_context_merger import (
    DialogueTurn,
    SlotUpdateKind,
    TurnContextMergerService,
)


class TestTurnContextMerger(unittest.TestCase):
    def setUp(self) -> None:
        self.merger = TurnContextMergerService(max_history_turns=10)

    def test_multi_turn_slot_inheritance_and_anaphora_resolution(self) -> None:
        turns = [
            DialogueTurn(1, "broker", "准备在上海口岸进口工业变频器用 IGBT 功率模块，额定电压1200V，铜基板。"),
            DialogueTurn(2, "broker", "补充一下，按保税港区进口申报，旧版8541.2900现在还能用吗？"),
        ]
        merged = self.merger.merge_turns("S-001", turns)
        self.assertTrue(merged.anaphora_resolved)
        self.assertEqual(merged.active_slots["commodity_name"], "IGBT功率模块")
        self.assertEqual(merged.active_slots["trade_mode"], "保税港区进口")
        self.assertIn("commodity_name", merged.inherited_slot_names)
        self.assertIn("8541.2900", merged.mentioned_hs_codes)
        self.assertIn("IGBT功率模块", merged.rewritten_query)

    def test_explicit_override_replaces_previous_slot_value(self) -> None:
        turns = [
            DialogueTurn(1, "broker", "锂电涂布产线用伺服驱动器，铝壳封装，三相380V。"),
            DialogueTurn(2, "broker", "如果外壳换成不锈钢防尘壳体，控制回路改成直流24V，归哪个税号？"),
        ]
        merged = self.merger.merge_turns("S-002", turns)
        self.assertEqual(merged.active_slots["material"], "不锈钢防尘壳体")
        self.assertEqual(merged.active_slots["electrical_spec"], "直流24V")
        self.assertIn("material", merged.overridden_slot_names)
        self.assertIn("electrical_spec", merged.overridden_slot_names)
        override_events = [
            p for p in merged.slot_provenance if p.update_kind == SlotUpdateKind.OVERRIDDEN
        ]
        self.assertGreaterEqual(len(override_events), 2)

    def test_additive_material_appends_without_override_cue(self) -> None:
        turns = [
            DialogueTurn(1, "broker", "IGBT 功率模块，带铜基板。"),
            DialogueTurn(2, "broker", "另外外侧有铝壳封装。"),
        ]
        merged = self.merger.merge_turns("S-003", turns)
        self.assertIn("铜基板", merged.active_slots["material"])
        self.assertIn("铝壳封装", merged.active_slots["material"])

    def test_ruling_id_extraction_and_default_port_fallback(self) -> None:
        turns = [
            {"turn_index": 1, "speaker": "broker", "text": "请查一下 sz5300-2025-0412 的适用范围。"}
        ]
        merged = self.merger.merge_turns("S-004", turns, default_port_district="SH-2200")
        self.assertEqual(merged.referenced_ruling_ids, ("SZ5300-2025-0412",))
        self.assertEqual(merged.active_slots["port_district"], "SH-2200")

    def test_ood_chatter_produces_low_customs_domain_signal(self) -> None:
        turns = [
            DialogueTurn(1, "broker", "明天天气预报下雨吗？顺便推荐火锅店和股票代码。")
        ]
        merged = self.merger.merge_turns("S-OOD", turns)
        self.assertLess(merged.customs_domain_signal, 0.15)
        self.assertEqual(merged.active_slots, {})

    def test_empty_turns_or_invalid_window_raises(self) -> None:
        with self.assertRaises(ValueError):
            TurnContextMergerService(max_history_turns=0)
        with self.assertRaises(ValueError):
            self.merger.merge_turns("S-EMPTY", [])


if __name__ == "__main__":
    unittest.main()
