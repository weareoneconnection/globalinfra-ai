"""Tools agents can actually call.

Every tool reads data the platform already holds (knowledge base, cases,
project portfolio, digital twin, country packs) and returns a JSON-safe
record that is stored in the agent trace. Tools never write business data
and never invent numbers: when the inputs are not there, the output says so
and the agent records a gap or asks a human.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..domain import PROJECT_INTELLIGENCE
from ..i18n import bi
from ..models import Case, CountryPack, KnowledgeDocument, Project, TwinObject
from ..retrieval import KnowledgeIndex, tokenize
from .cards import AgentCard

# Relevance thresholds for TF-IDF cosine scores, calibrated against the
# seeded knowledge base: below MIN nothing is cited; between MIN and
# CONFIDENT a hit is recorded as a gap; at or above CONFIDENT it is evidence.
MIN_RELEVANCE = 0.05
CONFIDENT_RELEVANCE = 0.22
TOP_K_EVIDENCE = 2

RESOLVED_STATUSES = ("CLOSED", "VERIFIED", "EXECUTED")
_ELEMENT_RE = re.compile(r"\b([PS]\d{1,3}|ST\d{2}|BRG\d{1,3}[A-Z]?|AHU\d{2})\b", re.IGNORECASE)
_EOT_RE = re.compile(
    r"extension of time(?: of)?\s*(\d+)\s*days?|(\d+)\s*days?\s*(?:of\s*)?(?:extension|eot)|工期延长\s*(\d+)\s*天|延长工期\s*(\d+)\s*天",
    re.IGNORECASE,
)
_AMOUNT_RE = re.compile(r"\b(RM|MYR|USD|US\$|IDR|SAR|AED)\s?([\d,]+(?:\.\d+)?)", re.IGNORECASE)
_QUANTITY_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(nos|no\.|bolts|units|pcs|m3|m²|m2|tonnes|tons|t)\b", re.IGNORECASE)


@dataclass
class ToolContext:
    db: Session
    case: Case
    project: Project | None
    country: str | None
    stage: str
    base_query: str
    answers: list[str] = field(default_factory=list)
    full_text: str = ""
    index: KnowledgeIndex | None = None

    @property
    def text(self) -> str:
        """Full source text (the case description is truncated) for pattern tools."""
        return self.full_text or self.base_query

    def knowledge_index(self) -> KnowledgeIndex:
        if self.index is None:
            # Shared knowledge must be explicitly public. Project material is
            # visible only to the project being analysed, never to a different
            # tenant merely because it exists in the same database.
            scope = KnowledgeDocument.project_id.is_(None)
            if self.project is not None:
                scope = or_(scope, KnowledgeDocument.project_id == self.project.id)
            self.index = KnowledgeIndex(list(self.db.scalars(
                select(KnowledgeDocument).where(
                    scope,
                    or_(
                        KnowledgeDocument.project_id.is_not(None),
                        KnowledgeDocument.confidentiality == "PUBLIC",
                    ),
                )
            )))
        return self.index

    def in_jurisdiction(self, doc) -> bool:
        return not self.country or not doc.country_code or doc.country_code == self.country


@dataclass
class ToolResult:
    tool: str
    ok: bool
    output: dict
    summary: dict
    hits: list = field(default_factory=list)  # (score, KnowledgeDocument) for knowledge.search only

    def record(self) -> dict:
        return {"tool": self.tool, "ok": self.ok, "output": self.output, "summary": self.summary}


def _text(value) -> str:
    if isinstance(value, dict):
        return value.get("en") or next(iter(value.values()), "")
    return value or ""


def knowledge_search(ctx: ToolContext, card: AgentCard, extra_query: str = "") -> ToolResult:
    query = " ".join(part for part in (
        ctx.base_query, card.focus_terms, card.country_terms.get(ctx.country or "", ""),
        " ".join(ctx.answers), extra_query,
    ) if part)
    ranked = ctx.knowledge_index().search(query, top_k=TOP_K_EVIDENCE + 8)
    hits = [(score, doc) for score, doc in ranked if score >= MIN_RELEVANCE and ctx.in_jurisdiction(doc)][:TOP_K_EVIDENCE]
    output = {"hits": [
        {"source_ref": doc.source_ref, "title": doc.title, "score": round(score, 4), "country": doc.country_code}
        for score, doc in hits
    ], "country_scope": ctx.country}
    refs = ", ".join(doc.source_ref for _, doc in hits) or "none"
    return ToolResult("knowledge.search", bool(hits), output,
                      bi(f"Retrieved {len(hits)} source(s): {refs}.", f"检索到 {len(hits)} 条来源：{refs}。"), hits)


def knowledge_research(ctx: ToolContext, card: AgentCard, entity_terms: str, seen: set[str]) -> ToolResult:
    """Second search for an agent that abstained, with different terms.

    The letter body is left out: the query is the agent's discipline terms,
    its country variant, the entities the case cites and any answers from the
    project team. Sources the first search already returned are skipped, so
    the agent sees genuinely different material. The result is recorded as
    ``knowledge.search`` so a model finding can cite it under the same
    validation rules; without a model it is only a list of candidate sources.
    """
    query = " ".join(part for part in (
        card.focus_terms, card.country_terms.get(ctx.country or "", ""), entity_terms, " ".join(ctx.answers),
    ) if part)
    ranked = ctx.knowledge_index().search(query, top_k=TOP_K_EVIDENCE + 12) if query else []
    hits = [(score, doc) for score, doc in ranked
            if score >= MIN_RELEVANCE and ctx.in_jurisdiction(doc) and doc.source_ref not in seen][:TOP_K_EVIDENCE]
    output = {"hits": [
        {"source_ref": doc.source_ref, "title": doc.title, "score": round(score, 4), "country": doc.country_code}
        for score, doc in hits
    ], "country_scope": ctx.country, "second_search": True, "query_terms": query[:300]}
    refs = ", ".join(doc.source_ref for _, doc in hits) or "none"
    return ToolResult("knowledge.search", bool(hits), output,
                      bi(f"Second search with different terms retrieved {len(hits)} new source(s): {refs}.",
                         f"换检索词二次检索到 {len(hits)} 条新来源：{refs}。"), hits)


def case_precedents(ctx: ToolContext, card: AgentCard) -> ToolResult:
    case_type = _text(ctx.case.type)
    own = set(tokenize(ctx.base_query))
    candidates = []
    for other in ctx.db.scalars(select(Case).where(
        Case.id != ctx.case.id,
        Case.organization_id == ctx.case.organization_id,
        Case.status.in_(RESOLVED_STATUSES),
    )):
        if _text(other.type) != case_type:
            continue
        theirs = set(tokenize(" ".join([_text(other.title), _text(other.description)])))
        if not own or not theirs:
            continue
        similarity = len(own & theirs) / len(own | theirs)
        if similarity >= 0.08:
            candidates.append((similarity, other))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    rows = [{"case_id": c.id, "title": c.title, "status": c.status, "similarity": round(s, 3)} for s, c in candidates[:2]]
    ids = ", ".join(row["case_id"] for row in rows) or "none"
    return ToolResult("case.precedents", bool(rows), {"precedents": rows},
                      bi(f"Found {len(rows)} resolved similar case(s): {ids}.", f"找到 {len(rows)} 个已办结的相似案例：{ids}。"))


def project_status(ctx: ToolContext, card: AgentCard) -> ToolResult:
    if ctx.project is None:
        return ToolResult("project.status", False, {"reason": "case not routed to a project"},
                          bi("No project is confirmed for this case.", "该案例尚未确认项目。"))
    intel = PROJECT_INTELLIGENCE.get(ctx.project.id, {})
    output = {
        "project": ctx.project.code, "phase": intel.get("phase"), "progress": intel.get("progress"),
        "schedule_variance_days": intel.get("schedule_variance"), "next_gate": intel.get("next_gate"),
        "gate_date": intel.get("gate_date"), "budget_m": intel.get("budget"), "forecast_m": intel.get("forecast"),
    }
    variance = intel.get("schedule_variance")
    return ToolResult("project.status", True, output, bi(
        f"{ctx.project.code}: {intel.get('progress')}% complete, schedule variance {variance} days, next gate {_text(intel.get('next_gate'))} on {intel.get('gate_date')}.",
        f"{ctx.project.code}：完成 {intel.get('progress')}%，工期偏差 {variance} 天，下一关口 {(intel.get('next_gate') or {}).get('zh', '')}（{intel.get('gate_date')}）。",
    ))


def twin_locate(ctx: ToolContext, card: AgentCard) -> ToolResult:
    tokens = sorted({match.upper() for match in _ELEMENT_RE.findall(ctx.text)})
    if ctx.project is None or not tokens:
        return ToolResult("twin.locate", False, {"elements": tokens},
                          bi("No twin element reference found in the case.", "案例中未找到可定位的孪生构件编号。"))
    found = []
    for obj in ctx.db.scalars(select(TwinObject).where(TwinObject.project_id == ctx.project.id)):
        if any(obj.id.upper().endswith(f"-{token}") for token in tokens):
            found.append({"twin_id": obj.id, "name": obj.name, "status": obj.status,
                          "health_score": obj.health_score, "progress": obj.progress})
    ids = ", ".join(item["twin_id"] for item in found) or "none"
    return ToolResult("twin.locate", bool(found), {"elements": tokens, "objects": found},
                      bi(f"Located twin object(s): {ids}.", f"定位到孪生对象：{ids}。"))


def permit_gates(ctx: ToolContext, card: AgentCard) -> ToolResult:
    pack = ctx.db.get(CountryPack, ctx.country) if ctx.country else None
    if pack is None:
        return ToolResult("permit.gates", False, {"country": ctx.country},
                          bi("No country pack applies to this case.", "该案例没有适用的国家包。"))
    gates = [
        {"code": p["code"], "name": p["name"], "authority": p["authority"], "gate": p["gate"], "evidence": p["evidence"]}
        for p in pack.permit_catalog or [] if ctx.stage in (p.get("stages") or [])
    ]
    codes = ", ".join(g["code"] for g in gates) or "none"
    return ToolResult("permit.gates", bool(gates), {"country": ctx.country, "stage": ctx.stage, "gates": gates},
                      bi(f"{len(gates)} permit gate(s) apply at the {ctx.stage} stage: {codes}.", f"{ctx.stage} 阶段适用 {len(gates)} 个许可关卡：{codes}。"))


def schedule_impact(ctx: ToolContext, card: AgentCard) -> ToolResult:
    match = _EOT_RE.search(ctx.text)
    eot = next((int(group) for group in match.groups() if group), None) if match else None
    intel = PROJECT_INTELLIGENCE.get(ctx.project.id, {}) if ctx.project else {}
    variance = intel.get("schedule_variance")
    output = {"eot_requested_days": eot, "response_deadline": ctx.case.deadline,
              "project_schedule_variance_days": variance, "next_gate": intel.get("next_gate"), "gate_date": intel.get("gate_date")}
    if eot is not None and variance is not None and variance < 0:
        summary = bi(
            f"{eot} days of extension requested while the project is already {abs(variance)} days behind; the next gate ({_text(intel.get('next_gate'))}, {intel.get('gate_date')}) is exposed.",
            f"对方申请工期延长 {eot} 天，而项目已落后 {abs(variance)} 天，下一关口（{(intel.get('next_gate') or {}).get('zh', '')}，{intel.get('gate_date')}）受影响。",
        )
    elif eot is not None:
        summary = bi(f"{eot} days of extension requested.", f"对方申请工期延长 {eot} 天。")
    else:
        summary = bi(f"No extension of time requested; response due {_text(ctx.case.deadline)}.", f"未申请工期延长；响应时限 {ctx.case.deadline.get('zh', '') if isinstance(ctx.case.deadline, dict) else ''}。")
    return ToolResult("schedule.impact", True, output, summary)


def cost_estimate(ctx: ToolContext, card: AgentCard) -> ToolResult:
    amounts = [{"currency": c.upper(), "amount": float(a.replace(",", ""))} for c, a in _AMOUNT_RE.findall(ctx.text)]
    quantities = [{"quantity": float(q), "unit": u.lower()} for q, u in _QUANTITY_RE.findall(ctx.text)]
    intel = PROJECT_INTELLIGENCE.get(ctx.project.id, {}) if ctx.project else {}
    headroom = round(intel["budget"] - intel["forecast"], 1) if intel.get("budget") is not None and intel.get("forecast") is not None else None
    output = {"claimed_amounts": amounts, "quantities": quantities, "budget_headroom_m": headroom}
    if not amounts and not quantities:
        output["status"] = "INSUFFICIENT_DATA"
        return ToolResult("cost.estimate", False, output, bi(
            "No amounts or quantities are stated, so the change cannot be valued yet.",
            "来函未写明金额或工程量，暂无法计价。",
        ))
    stated = ", ".join(f"{a['currency']} {a['amount']:,.0f}" for a in amounts) or ", ".join(f"{q['quantity']:g} {q['unit']}" for q in quantities)
    if headroom is None:
        budget_en, budget_zh = "project budget not available", "暂无项目预算数据"
    elif headroom < 0:
        budget_en, budget_zh = f"project forecast already {abs(headroom)} M over budget", f"项目预测已超预算 {abs(headroom)} 百万"
    else:
        budget_en, budget_zh = f"project budget headroom {headroom} M", f"项目预算余量 {headroom} 百万"
    return ToolResult("cost.estimate", True, output, bi(f"Stated: {stated}; {budget_en}.", f"来函写明：{stated}；{budget_zh}。"))


# --- expert tools (drawing review / takeoff, corrective-action gaps) ------------
# These reuse the platform's own engines. Nothing here recomputes a check or a
# quantity: drawing_review.review / drawing_takeoff.compute_takeoff run through
# drawing_review_api.build_review / build_takeoff, and the rectification gap
# hints come from rectification.compute_gaps. The tools only select the record
# and summarise the engine output for the agent.

_DRAWING_NO = re.compile(r"\bPD(?:[/_][A-Z0-9-]{1,24}){5,10}\b", re.IGNORECASE)


def _norm_drawing_no(value: str | None) -> str:
    return re.sub(r"\s+", "", (value or "")).replace("_", "/").upper()


def _referenced_drawing(ctx: ToolContext):
    """The uploaded drawing (same tenant and project) whose number the case cites, if any."""
    from ..models import DrawingDocument

    if ctx.project is None:
        return None, []
    documents = list(ctx.db.scalars(select(DrawingDocument).where(
        DrawingDocument.organization_id == ctx.case.organization_id,
        DrawingDocument.project_id == ctx.project.id,
    )))
    cited = {_norm_drawing_no(match) for match in _DRAWING_NO.findall(ctx.text)}
    cited |= {_norm_drawing_no(m) for m in re.findall(r"\b\d{3,}[A-Z]?-[A-Z0-9-]+\b", ctx.text, re.IGNORECASE)}
    matched = [d for d in documents if d.drawing_number and _norm_drawing_no(d.drawing_number) in cited]
    return (matched[0] if matched else None), [d.drawing_number for d in documents if d.drawing_number]


def drawing_review_check(ctx: ToolContext, card: AgentCard) -> ToolResult:
    from ..drawing_review_api import build_review

    document, known = _referenced_drawing(ctx)
    if document is None:
        return ToolResult("drawing.review", False, {"reason": "no_uploaded_drawing", "project_drawing_numbers": known[:20]},
                          bi("No uploaded drawing in this project matches a drawing number cited in the case; the review is a gap until the drawing is uploaded.",
                             "案例引用的图号在本项目中没有已上传的图纸，在图纸上传前记为证据缺口。"))
    review = build_review(ctx.db, document, None, include_rfi_drafts=False)  # principal is used only for revision comparison
    issues = [{"id": i["id"], "category": i["category"], "severity": i["severity"], "title": i["title"],
               "title_zh": i["title_zh"], "finding": i["finding"], "finding_zh": i["finding_zh"],
               "evidence_count": len(i.get("evidence") or [])} for i in review["issues"][:8]]
    checks = {c["check"]: c["status"] for c in review["checks"]}
    output = {"drawing_id": review["drawing_id"], "drawing_number": review["drawing_number"], "revision": review["revision"],
              "source_sha256": review["source_sha256"], "review_version": review["review_version"],
              "checks": checks, "issue_count": review["summary"]["issue_count"], "issues": issues, "state": review["state"]}
    refs = review["drawing_number"] or review["drawing_id"]
    return ToolResult("drawing.review", True, output, bi(
        f"Automated review of {refs} rev {review['revision'] or '-'}: {review['summary']['issue_count']} issue(s) flagged for engineer review; "
        f"draft only, not a conformance result.",
        f"对 {refs} 版次 {review['revision'] or '-'} 的自动会审：标记 {review['summary']['issue_count']} 项供工程师复核；仅为草稿，不是符合性结论。",
    ))


def drawing_takeoff_check(ctx: ToolContext, card: AgentCard) -> ToolResult:
    from ..drawing_review_api import build_takeoff

    document, known = _referenced_drawing(ctx)
    if document is None:
        return ToolResult("drawing.takeoff", False, {"reason": "no_uploaded_drawing", "project_drawing_numbers": known[:20]},
                          bi("No uploaded drawing matches the case, so no takeoff can be shown.",
                             "案例中没有对应已上传的图纸，无法展示工程量计算。"))
    takeoff = build_takeoff(ctx.db, document)
    blocked = [{"item": line["item"], "description": line["description"], "unit": line["unit"], "blocked_reason": line["blocked_reason"]}
               for line in takeoff["lines"] if line["status"] == "BLOCKED"][:10]
    output = {"drawing_id": takeoff["drawing_id"], "drawing_number": takeoff["drawing_number"], "revision": takeoff["revision"],
              "takeoff_version": takeoff["takeoff_version"], "summary": takeoff["summary"],
              "confirmed_inputs": takeoff["confirmed_inputs"], "blocked": blocked}
    return ToolResult("drawing.takeoff", takeoff["summary"]["computed"] > 0, output, bi(
        f"Draft takeoff for {takeoff['drawing_number'] or takeoff['drawing_id']}: {takeoff['summary']['computed']} line(s) computed, "
        f"{takeoff['summary']['blocked']} blocked by unconfirmed inputs; not for tender without QS check.",
        f"{takeoff['drawing_number'] or takeoff['drawing_id']} 工程量草稿：{takeoff['summary']['computed']} 行已计算，"
        f"{takeoff['summary']['blocked']} 行因输入未经确认而阻塞；未经造价复核不得用于招标。",
    ))


def rectification_gaps(ctx: ToolContext, card: AgentCard) -> ToolResult:
    from ..models import RectificationTask, utc_now
    from ..rectification import RECURRENCE_WINDOW, compute_gaps, days_overdue, escalation_for, evidence_rows

    tasks = list(ctx.db.scalars(select(RectificationTask).where(
        RectificationTask.case_id == ctx.case.id,
        RectificationTask.organization_id == ctx.case.organization_id,
    ).order_by(RectificationTask.created_at)))
    if not tasks:
        return ToolResult("rectification.gaps", False, {"tasks": []}, bi(
            "No corrective-action task is linked to this case, so the requirements cannot be checked against evidence.",
            "本案例未关联整改任务，无法将整改要求与证据比对。"))
    now = utc_now()
    rows_out = []
    for task in tasks:
        result, gaps, items = compute_gaps(task, evidence_rows(ctx.db, task.id))
        overdue = days_overdue(task, now)
        escalation = escalation_for(overdue)
        window_start = task.created_at - RECURRENCE_WINDOW
        siblings = []
        if task.issue_key:
            siblings = [t.id for t in ctx.db.scalars(select(RectificationTask).where(
                RectificationTask.organization_id == task.organization_id,
                RectificationTask.issue_key == task.issue_key,
                RectificationTask.id != task.id,
                RectificationTask.created_at >= window_start,
            ))]
        recurrence = sorted({*(siblings), *([task.recurrence_of] if task.recurrence_of else [])})
        rows_out.append({
            "task_id": task.id, "source_kind": task.source_kind, "source_ref": task.source_ref, "status": task.status,
            "requirement_count": len(task.requirement_items or []),
            "requirements_addressed_in_descriptions": sum(1 for item in items if item["addressed_in_descriptions"]),
            "gap_codes": sorted({g["code"] for g in gaps}), "gap_check_result": result,
            "days_overdue": overdue, "escalation_role": escalation[1] if escalation else None,
            "recurrence_task_ids": recurrence,
        })
    gaps_total = sum(len(r["gap_codes"]) for r in rows_out)
    overdue_total = sum(1 for r in rows_out if r["days_overdue"] > 0)
    recurring = sum(1 for r in rows_out if r["recurrence_task_ids"])
    return ToolResult("rectification.gaps", True, {"tasks": rows_out}, bi(
        f"{len(rows_out)} corrective-action task(s): {gaps_total} evidence-gap hint(s), {overdue_total} overdue, {recurring} with a recurrence link. Hints only, not a pass or fail.",
        f"{len(rows_out)} 个整改任务：{gaps_total} 条证据缺口提示，{overdue_total} 个超期，{recurring} 个存在复发关联。仅为提示，不是合格或不合格结论。",
    ))


_LOCATION_RE = re.compile(r"\bCH\s?\d+\+\d+|\b(?:station|pier|chainage|plot|zone|level)\s*[A-Z]?\d*\b|\b[SP]\d{1,3}\b", re.IGNORECASE)
_REFERENCE_RE = re.compile(r"\b[A-Za-z]{2,}[-/][A-Za-z0-9/_-]*\d[A-Za-z0-9/_-]*")
_APPROVAL_RE = re.compile(r"(?:permit|approval|licen[cs]e|amdal|ukl|eia|sppl)[^\n]{0,40}\d", re.IGNORECASE)
_MONITORING_RE = re.compile(r"monitor|reading|measurement|test record|log sheet", re.IGNORECASE)


def environment_facts(ctx: ToolContext, card: AgentCard) -> ToolResult:
    """Presence check of the facts an environmental reply needs, read from the case text.

    This is a presence check, not verification: it shows which facts the case text
    does not state, so the agent can ask for them. It never judges compliance.
    """
    text = ctx.text
    checks = {
        "location": bool(_LOCATION_RE.search(text)),
        "reference_number": bool(_REFERENCE_RE.search(text)),
        "approval_reference": bool(_APPROVAL_RE.search(text)),
        "monitoring_record": bool(_MONITORING_RE.search(text)),
    }
    labels = {
        "location": ("site location or chainage", "现场位置或里程"),
        "reference_number": ("letter or complaint reference number", "函件或投诉编号"),
        "approval_reference": ("permit or approval document number", "许可或批文编号"),
        "monitoring_record": ("monitoring record", "监测记录"),
    }
    missing = [key for key, present in checks.items() if not present]
    output = {"present": [k for k, v in checks.items() if v], "missing": missing}
    if not missing:
        return ToolResult("environment.facts", True, output, bi("The case text states the location, reference, approval and monitoring facts.",
                                                              "案例文本已写明位置、编号、批文及监测信息。"))
    en = ", ".join(labels[k][0] for k in missing)
    zh = "、".join(labels[k][1] for k in missing)
    return ToolResult("environment.facts", False, output, bi(f"The case text does not state: {en}.", f"案例文本未写明：{zh}。"))


TOOLS = {
    "knowledge.search": knowledge_search,
    "case.precedents": case_precedents,
    "project.status": project_status,
    "twin.locate": twin_locate,
    "permit.gates": permit_gates,
    "schedule.impact": schedule_impact,
    "cost.estimate": cost_estimate,
    "drawing.review": drawing_review_check,
    "drawing.takeoff": drawing_takeoff_check,
    "rectification.gaps": rectification_gaps,
    "environment.facts": environment_facts,
}
