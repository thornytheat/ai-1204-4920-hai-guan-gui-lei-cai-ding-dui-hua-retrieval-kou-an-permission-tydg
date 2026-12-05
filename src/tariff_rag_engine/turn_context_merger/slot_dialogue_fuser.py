"""多轮归类追问槽位抽取、指代消解与属性继承融合引擎。"""

from __future__ import annotations

import re
import unicodedata
from typing import Sequence

from tariff_rag_engine.turn_context_merger.contracts import (
    DialogueTurn,
    SlotProvenance,
    SlotUpdateKind,
)

ANAPHORA_CUE_RE = re.compile(
    r"(?:那|如果|要是|假如|改为|改成|换成|替换为|补充一下|另外|这个|这款|该批|上述|它|旧版|现在|还能用吗)"
)
OVERRIDE_CUE_RE = re.compile(r"(?:改为|改成|换成|替换为|变更为|调整为)")
HS_MENTION_RE = re.compile(r"(?<!\d)(\d{4})[\.\s]?(\d{4}(?:\d{2})?)(?!\d)")
RULING_ID_RE = re.compile(r"\b(?:GACC|SH2200|SZ5300|NB3100|TJ0200)-\d{4}-[A-Z0-9]{3,10}\b")

COMMODITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("IGBT功率模块", re.compile(r"igbt\s*功率模块|绝缘栅双极型晶体管|igbt模块", re.I)),
    ("伺服驱动器", re.compile(r"伺服驱动(?:器|控制柜)|servo\s*drive", re.I)),
    ("激光雷达光学模组", re.compile(r"激光雷达(?:发射接收|光学)?(?:模组|组件)|lidar", re.I)),
    ("锂电池微孔隔膜", re.compile(r"(?:聚乙烯)?微孔隔膜|锂电池隔膜|电池隔膜", re.I)),
    ("气动隔膜阀", re.compile(r"气动隔膜阀|隔膜阀", re.I)),
)

MATERIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("316L不锈钢", re.compile(r"316l\s*不锈钢", re.I)),
    ("不锈钢防尘壳体", re.compile(r"不锈钢(?:防尘)?壳体|不锈钢外壳")),
    ("不锈钢", re.compile(r"不锈钢")),
    ("铝壳封装", re.compile(r"铝壳(?:封装)?|铝合金壳")),
    ("铜基板", re.compile(r"(?:散热)?铜基板")),
    ("氧化铝陶瓷涂覆聚乙烯", re.compile(r"(?:氧化铝)?陶瓷涂[层覆].*聚乙烯|聚乙烯.*(?:氧化铝)?陶瓷涂[层覆]|pe\+al2o3", re.I)),
    ("聚乙烯PE", re.compile(r"聚乙烯|(?<![a-z])pe(?![a-z])", re.I)),
    ("非球面玻璃透镜", re.compile(r"(?:非球面)?玻璃透镜")),
    ("PTFE膜片", re.compile(r"ptfe\s*膜片", re.I)),
)

ELECTRICAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("额定电压1200V", re.compile(r"(?:额定电压)?\s*1200\s*v", re.I)),
    ("三相380V", re.compile(r"三相\s*380\s*v", re.I)),
    ("直流24V", re.compile(r"(?:直流|dc)\s*24\s*v", re.I)),
    ("波长905nm", re.compile(r"(?:波长)?\s*905\s*nm", re.I)),
    ("PWM逆变与CANopen总线", re.compile(r"pwm.*canopen|canopen.*pwm", re.I)),
    ("DC-Link接口", re.compile(r"dc[-\s]?link", re.I)),
)

USAGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("工业变频器", re.compile(r"工业变频(?:器)?")),
    ("新能源锂电涂布产线", re.compile(r"(?:新能源)?锂电涂布产线|涂布产线")),
    ("车载固态激光雷达", re.compile(r"车载(?:半)?固态激光雷达|车载\s*lidar", re.I)),
    ("动力锂电池电芯", re.compile(r"动力锂电池|新能源汽车电芯|动力电池")),
    ("半导体超纯化学品输送", re.compile(r"半导体超纯化学品")),
)

TRADE_MODE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("保税港区进口", re.compile(r"保税港区(?:进口)?|保税区")),
    ("一般贸易进口", re.compile(r"一般贸易")),
    ("加工贸易", re.compile(r"加工贸易|进料加工|来料加工")),
)

PORT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SH-2200", re.compile(r"上海(?:口岸|关区|保税港区)|sh-2200", re.I)),
    ("SZ-5300", re.compile(r"深圳(?:口岸|关区|盐田)|sz-5300", re.I)),
    ("NB-3100", re.compile(r"宁波(?:口岸|关区|北仑)|nb-3100", re.I)),
    ("TJ-0200", re.compile(r"天津(?:口岸|关区|新港)|tj-0200", re.I)),
)

CUSTOMS_SIGNAL_TERMS = (
    "税号", "税则", "归类", "预裁定", "海关", "口岸", "报关", "申报", "保税", "进口",
    "出口", "品目", "注释", "废止", "生效", "igbt", "伺服", "隔膜", "激光雷达", "隔膜阀",
    "模块", "电压", "不锈钢", "聚乙烯", "编码", "裁定",
)

NON_CUSTOMS_OOD_TERMS = (
    "天气预报", "下雨", "火锅店", "美食推荐", "股票代码", "彩票", "旅游攻略", "星座运势",
    "电影票房", "足球比分", "外卖红包", "菜谱",
)


def _normalize_for_slot_scan(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text)
    return nfkc.replace("。", ".").replace("．", ".")


def extract_turn_slots(text: str) -> tuple[dict[str, str], list[str], list[str], bool]:
    """从单轮发言提取结构化槽位、提及的税号、引用的裁定编号以及是否包含覆盖语境。"""
    norm = _normalize_for_slot_scan(text)
    extracted: dict[str, str] = {}

    for label, pattern in COMMODITY_PATTERNS:
        if pattern.search(norm):
            extracted["commodity_name"] = label
            break

    materials = [label for label, pat in MATERIAL_PATTERNS if pat.search(norm)]
    if materials:
        # 优先保留更具象的材质描述并去重
        dedup_mat: list[str] = []
        for mat in materials:
            if not any(mat != existing and mat in existing for existing in materials):
                dedup_mat.append(mat)
        extracted["material"] = " / ".join(dedup_mat)

    elec_hits = [label for label, pat in ELECTRICAL_PATTERNS if pat.search(norm)]
    if elec_hits:
        extracted["electrical_spec"] = " / ".join(elec_hits)

    for label, pattern in USAGE_PATTERNS:
        if pattern.search(norm):
            extracted["usage_purpose"] = label
            break

    for label, pattern in TRADE_MODE_PATTERNS:
        if pattern.search(norm):
            extracted["trade_mode"] = label
            break

    for label, pattern in PORT_PATTERNS:
        if pattern.search(norm):
            extracted["port_district"] = label
            break

    hs_codes: list[str] = []
    for match in HS_MENTION_RE.finditer(norm):
        hs_codes.append(f"{match.group(1)}.{match.group(2)}")
    if hs_codes:
        extracted["hs_hint"] = hs_codes[-1]

    ruling_ids = RULING_ID_RE.findall(norm.upper())
    has_override = bool(OVERRIDE_CUE_RE.search(norm))
    return extracted, hs_codes, ruling_ids, has_override


def compute_customs_domain_signal(turns: Sequence[DialogueTurn], active_slots: dict[str, str]) -> float:
    """估计多轮咨询与海关税则归类领域的语义相关度信号 [0.0, 1.0]。"""
    joined = " ".join(_normalize_for_slot_scan(t.text).lower() for t in turns)
    pos_hits = sum(1 for kw in CUSTOMS_SIGNAL_TERMS if kw in joined)
    neg_hits = sum(1 for kw in NON_CUSTOMS_OOD_TERMS if kw in joined)
    slot_bonus = min(len(active_slots) * 0.16, 0.50)
    raw_score = min(1.0, pos_hits * 0.14 + slot_bonus) - neg_hits * 0.35
    return max(0.0, min(1.0, raw_score))


def fuse_dialogue_slots(
    turns: Sequence[DialogueTurn],
    default_port_district: str | None = None,
) -> tuple[
    dict[str, str],
    tuple[SlotProvenance, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
]:
    """跨轮次执行槽位继承与显式改写合并，记录每个槽位的完整溯源链。"""
    active_slots: dict[str, str] = {}
    slot_source_turn: dict[str, int] = {}
    provenance_log: list[SlotProvenance] = []
    all_hs: list[str] = []
    all_rulings: list[str] = []
    overridden_names: list[str] = []
    anaphora_resolved = False

    ordered_turns = sorted(turns, key=lambda item: item.turn_index)
    last_turn_index = ordered_turns[-1].turn_index if ordered_turns else 0

    for turn in ordered_turns:
        if turn.speaker.lower() not in {"broker", "user", "declarant"}:
            continue
        turn_slots, hs_list, ruling_list, has_override = extract_turn_slots(turn.text)
        for hs in hs_list:
            if hs not in all_hs:
                all_hs.append(hs)
        for rid in ruling_list:
            if rid not in all_rulings:
                all_rulings.append(rid)

        if turn.turn_index > ordered_turns[0].turn_index and ANAPHORA_CUE_RE.search(turn.text):
            anaphora_resolved = True

        for slot_name, new_val in turn_slots.items():
            prev_val = active_slots.get(slot_name)
            if prev_val is None:
                active_slots[slot_name] = new_val
                slot_source_turn[slot_name] = turn.turn_index
                provenance_log.append(
                    SlotProvenance(
                        slot_name=slot_name,
                        value=new_val,
                        source_turn=turn.turn_index,
                        update_kind=SlotUpdateKind.INTRODUCED,
                        previous_value=None,
                    )
                )
            elif prev_val != new_val:
                if slot_name in {"electrical_spec", "material"} and not has_override and prev_val not in new_val:
                    merged_val = f"{prev_val} / {new_val}"
                    active_slots[slot_name] = merged_val
                    slot_source_turn[slot_name] = turn.turn_index
                    provenance_log.append(
                        SlotProvenance(
                            slot_name=slot_name,
                            value=merged_val,
                            source_turn=turn.turn_index,
                            update_kind=SlotUpdateKind.APPENDED,
                            previous_value=prev_val,
                        )
                    )
                else:
                    active_slots[slot_name] = new_val
                    slot_source_turn[slot_name] = turn.turn_index
                    if slot_name not in overridden_names:
                        overridden_names.append(slot_name)
                    provenance_log.append(
                        SlotProvenance(
                            slot_name=slot_name,
                            value=new_val,
                            source_turn=turn.turn_index,
                            update_kind=SlotUpdateKind.OVERRIDDEN,
                            previous_value=prev_val,
                        )
                    )

    if default_port_district and "port_district" not in active_slots:
        active_slots["port_district"] = default_port_district
        slot_source_turn["port_district"] = 0

    inherited_names: list[str] = []
    if len(ordered_turns) >= 2:
        for slot_name, src_turn in slot_source_turn.items():
            if 0 < src_turn < last_turn_index:
                inherited_names.append(slot_name)
                provenance_log.append(
                    SlotProvenance(
                        slot_name=slot_name,
                        value=active_slots[slot_name],
                        source_turn=src_turn,
                        update_kind=SlotUpdateKind.INHERITED,
                        previous_value=active_slots[slot_name],
                    )
                )

    return (
        active_slots,
        tuple(provenance_log),
        tuple(sorted(inherited_names)),
        tuple(sorted(overridden_names)),
        tuple(all_hs),
        tuple(all_rulings),
        anaphora_resolved,
    )
