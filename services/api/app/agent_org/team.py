"""Dynamic team assembly.

The team starts from the core specialists for the case type (the same
mapping intake uses for ``recommended_agents``), then adds specialists for
the entities the case names (an NCR or SIR number, an RFI, a drawing
number, a contract clause, a variation order, an extension of time, an
amount, a permit reference), then specialists whose trigger keywords appear
in the case. Entity signals come first because a cited record is stronger
evidence of the discipline involved than a keyword. When a model is configured it may
propose up to two further specialists from the card registry; proposals
outside the registry, governance agents and duplicates are ignored. Every
member carries the reason it was selected.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from ..i18n import bi
from ..llm import LLMError, generate
from .cards import CARDS, SPECIALIST_IDS

MAX_TEAM = 6

# (agent, pattern, bilingual reason). An entity is a reference the case cites,
# so the agent it calls for joins ahead of keyword triggers.
ENTITY_SIGNALS: list[tuple[str, re.Pattern, dict]] = [
    ("corrective_action", re.compile(r"\b(?:NCR|SIR)[-\s#]?\d{2,}", re.IGNORECASE),
     bi("the case cites a non-conformance or inspection report", "案例引用了不符合项或检查报告编号")),
    ("hse", re.compile(r"safety\s+ncr|安全\s*NCR", re.IGNORECASE),
     bi("the case cites a safety NCR", "案例引用了安全 NCR")),
    ("design-review", re.compile(r"\bRFI[-\s#]?\d{2,}", re.IGNORECASE),
     bi("the case cites a request for information", "案例引用了技术澄清（RFI）编号")),
    ("drawing_qto", re.compile(r"\b(?:DRW|DWG)[-/][A-Z0-9/-]*\d|\bPD(?:[/_][A-Z0-9-]{1,24}){5,10}\b", re.IGNORECASE),
     bi("the case cites a drawing number", "案例引用了图号")),
    ("contract", re.compile(r"\b(?:sub-?clause|clause|cl\.)\s*\d+(?:\.\d+)*|第\s*\d+(?:\.\d+)*\s*条", re.IGNORECASE),
     bi("the case cites a contract clause", "案例引用了合同条款")),
    ("cost", re.compile(r"\bVO[-\s#]?\d+|\b(?:RM|MYR|USD|US\$|IDR|SAR|AED)\s?[\d,]+", re.IGNORECASE),
     bi("the case cites a variation order or an amount", "案例引用了变更指令编号或金额")),
    ("claims", re.compile(r"extension of time(?: of)?\s*\d+\s*days?|\d+\s*days?\s*(?:of\s*)?(?:extension|eot)|工期(?:延长|顺延)\s*\d+\s*天|(?:延长|顺延)工期\s*\d+\s*天", re.IGNORECASE),
     bi("the case states an extension of time", "案例写明了工期延长天数")),
    ("compliance", re.compile(r"(?:permit|approval|licen[cs]e|amdal|sppl)\s*(?:no\.?|number|ref\.?)?\s*[:#]?\s*[A-Z0-9/-]*\d", re.IGNORECASE),
     bi("the case cites a permit or approval reference", "案例引用了许可或批文编号")),
]


def entities(text: str) -> list[dict]:
    """Every entity signal found in the text, in signal order (one per agent)."""
    found = []
    for agent_id, pattern, _ in ENTITY_SIGNALS:
        match = pattern.search(text or "")
        if match:
            found.append({"agent_id": agent_id, "entity": " ".join(match.group(0).split())})
    return found
MAX_MODEL_ADDITIONS = 2

# (agent, trigger keywords, bilingual reason). Keywords are matched on the
# lowercased case text; first-listed triggers are the strongest.
TRIGGERS: list[tuple[str, tuple[str, ...], dict]] = [
    ("cost", ("variation", "valuation", "bill of quantities", "cost", "price", "rate build", "变更", "计价", "费用", "签证"),
     bi("the case involves a change that must be valued", "案例涉及需要计价的变更")),
    ("claims", ("extension of time", "eot", "claim", "entitlement", "delay", "variation order", "索赔", "工期延长", "延误", "权利"),
     bi("the case raises entitlement or extension-of-time questions", "案例涉及权利主张或工期延长")),
    ("procurement", ("supplier", "procurement", "purchase order", "delivery", "lead time", "供应商", "采购", "交付"),
     bi("the case depends on supply or delivery", "案例涉及供应或交付")),
    ("plant", ("crane", "lifting", "heavy lift", "plant", "equipment", "吊装", "起重机", "设备"),
     bi("the case involves lifting or plant", "案例涉及吊装或机械设备")),
    ("workforce", ("registration", "competency", "competent person", "training", "toolbox", "注册", "资质", "培训", "交底"),
     bi("the case involves personnel competency or registration", "案例涉及人员资质或注册")),
    ("commissioning", ("commissioning", "punch list", "system readiness", "调试", "遗留项"),
     bi("the case affects commissioning readiness", "案例影响调试就绪")),
    ("asset", ("handover", "asset register", "maintenance plan", "移交", "资产台账", "维护计划"),
     bi("the case affects asset handover or maintenance", "案例影响资产移交或维护")),
    ("construction", ("work package", "crew", "sequence", "工作包", "班组", "施工顺序"),
     bi("the case changes site execution", "案例影响现场施工安排")),
    ("drawing_qto", ("drawing", "revision", "title block", "dimension", "ffl", "floor level", "takeoff", "schedule of", "quantit",
                     "图纸", "版次", "图签", "尺寸", "标高", "明细表", "工程量计算"),
     bi("the case refers to drawings or a quantity takeoff", "案例涉及图纸或工程量计算")),
    ("corrective_action", ("ncr-", "ncr ", "safety ncr", "corrective action", "rectification", "reinspection", "re-inspection",
                           "整改", "不符合项", "复检"),
     bi("the case concerns a corrective action or its closure", "案例涉及整改任务或整改闭环")),
    ("environment_stakeholder", ("environment", "dust", "noise", "drainage", "discharge", "complaint", "eia", "amdal",
                                 "wastewater", "waste water", "waste-water", "emission", "odour", "odor", "pollution",
                                 "粉尘", "噪声", "排水", "投诉", "环评", "环境", "污水", "排放"),
     bi("the case involves environmental conditions or stakeholder correspondence", "案例涉及环境条款或利益相关方函件")),
]


@dataclass(frozen=True)
class Member:
    agent_id: str
    source: str  # core | entity | signal | model
    rationale: dict

    def payload(self) -> dict:
        card = CARDS[self.agent_id]
        return {"agent_id": self.agent_id, "name": card.name, "source": self.source, "rationale": self.rationale}


def _core(case_type: str, label: dict, core_map: dict, default: list) -> list[Member]:
    return [
        Member(agent_id, "core", bi(f"core specialist for {label.get('en') or case_type} cases", f"{label.get('zh') or case_type}类案例的核心专业成员"))
        for agent_id in core_map.get(case_type, default)
    ]


def rule_team(text: str, case_type: str, risk: str, core_map: dict, default: list, label: dict | None = None) -> list[Member]:
    lowered = text.lower()
    team = _core(case_type, label or {}, core_map, default)
    chosen = {member.agent_id for member in team}
    reasons = {agent_id: reason for agent_id, _, reason in ENTITY_SIGNALS}
    for hit in entities(text):
        agent_id = hit["agent_id"]
        if len(team) >= MAX_TEAM:
            break
        if agent_id not in chosen and agent_id in CARDS:
            reason = reasons[agent_id]
            team.append(Member(agent_id, "entity", bi(f"{reason['en']} (entity: “{hit['entity']}”)", f"{reason['zh']}（实体：“{hit['entity']}”）")))
            chosen.add(agent_id)
    for agent_id, keywords, reason in TRIGGERS:
        if len(team) >= MAX_TEAM:
            break
        hit = next((k for k in keywords if k in lowered), None)
        if hit and agent_id not in chosen:
            team.append(Member(agent_id, "signal", bi(f"{reason['en']} (signal: “{hit}”)", f"{reason['zh']}（触发词：“{hit}”）")))
            chosen.add(agent_id)
    if risk == "CRITICAL" and "risk" not in chosen and len(team) < MAX_TEAM:
        team.append(Member("risk", "signal", bi("critical risk level requires a risk owner", "紧急风险等级需要指定风险负责人")))
    return team


TEAM_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "team_additions", "strict": True,
        "schema": {
            "type": "object", "additionalProperties": False, "required": ["additions"],
            "properties": {"additions": {"type": "array", "maxItems": MAX_MODEL_ADDITIONS, "items": {
                "type": "object", "additionalProperties": False, "required": ["agent_id", "reason_en", "reason_zh"],
                "properties": {"agent_id": {"type": "string", "enum": list(SPECIALIST_IDS)},
                               "reason_en": {"type": "string"}, "reason_zh": {"type": "string"}},
            }}},
        },
    },
}


def _parse_additions(raw: str, chosen: set[str]) -> list[Member]:
    match = re.search(r"\{.*\}", raw or "", re.DOTALL)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return []
    members = []
    for item in (data.get("additions") or [])[:MAX_MODEL_ADDITIONS]:
        agent_id = str(item.get("agent_id") or "")
        reason_en, reason_zh = str(item.get("reason_en") or "").strip(), str(item.get("reason_zh") or "").strip()
        if agent_id in SPECIALIST_IDS and agent_id not in chosen and reason_en:
            members.append(Member(agent_id, "model", bi(reason_en[:200], (reason_zh or reason_en)[:200])))
            chosen.add(agent_id)
    return members


async def model_additions(text: str, team: list[Member], budget, route, sensitivity) -> list[Member]:
    """Ask the model whether a missing specialist is needed. Never removes members."""
    if len(team) >= MAX_TEAM or not budget.take():
        return []
    roster = "\n".join(f"- {cid}: {CARDS[cid].focus['en']}" for cid in SPECIALIST_IDS)
    current = ", ".join(member.agent_id for member in team)
    system = (
        "You staff a specialist team for an overseas infrastructure project case. Propose at most two additional "
        "specialists from the roster ONLY if the case clearly needs their discipline and nobody in the current team "
        "covers it. Propose none when the team is sufficient. Give a one-sentence reason in English and Chinese."
    )
    user = f"Roster:\n{roster}\n\nCurrent team: {current}\n\nCase:\n{text[:3000]}"
    try:
        raw = await generate(system, user, response_format=TEAM_FORMAT, route=route, sensitivity=sensitivity)
    except LLMError:
        return []
    return _parse_additions(raw, {member.agent_id for member in team})[: MAX_TEAM - len(team)]
