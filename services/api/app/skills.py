"""Lifecycle skills: versioned playbooks the assistant runs end to end.

An agent says *who* works on a task; a skill says *how* a recurring task is
done. Each skill fixes, in one versioned card:

* the lifecycle stage it serves and when it applies (trigger signals);
* the steps it runs, each served by an existing dispatcher sub-agent, so
  authority and governance stay exactly those of the sub-agents;
* the specialists (``agents.py``) the task draws on;
* the human gates that follow -- approving, dispatching, re-inspecting,
  accepting, sending -- which a skill lists and links but never performs;
* the deliverable it assembles from its steps' results, built
  deterministically so every line traces to a step.

A skill runs only when the user picks it (``skill_id`` on
``POST /assistant/dispatch``). Free-text messages keep the dispatcher's own
planning; when one matches a skill's signals the stream carries a
``skill_suggestion`` event, so the user can re-run it as that playbook.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from .assistant import _project_in_text
from .dispatcher import AGENTS as SUB_AGENTS
from .dispatcher import MAX_LETTER_QUERY, Dispatch, PlanContext, Step
from .agents import AGENTS as EXPERTS
from .i18n import bi, get_lang, localize
from .models import Case, RectificationTask, utc_now

SKILL_VERSION = "1.0"
WEEK = timedelta(days=7)

STAGES = {
    "tender": bi("Tender and market entry", "投标与准入"),
    "design": bi("Design", "设计"),
    "construction": bi("Construction", "施工"),
    "handover": bi("Commissioning and handover", "调试与移交"),
    "operation": bi("Operation and maintenance", "运营维护"),
    "all": bi("Whole lifecycle", "贯穿全程"),
}
STAGE_ORDER = ("tender", "design", "procurement", "construction", "handover", "operation", "all")

EXPERT_NAMES = {agent["id"]: agent["name"] for agent in EXPERTS}


@dataclass(frozen=True)
class Gate:
    name: dict
    owner: dict
    href: str = ""          # "{case}" is replaced with the work order id when there is one


@dataclass(frozen=True)
class Skill:
    id: str
    name: dict
    stage: str
    summary: dict
    example: dict
    signals: re.Pattern
    steps: tuple[str, ...]                     # dispatcher sub-agents, in order
    purposes: tuple[dict, ...]                 # what each step is for, same order
    experts: tuple[str, ...]                   # agents.py specialists the task draws on
    gates: tuple[Gate, ...]
    deliverable: dict
    boundary: dict
    plan: Callable[[str, PlanContext], list[Step]]
    compose: Callable[["Skill", list[Step], list[dict], Dispatch, object], list[dict]]
    needs_text: bool = True                    # the playbook works on a pasted document or description
    version: str = SKILL_VERSION

    def view(self, lang: str) -> dict:
        return localize({
            "id": self.id, "version": self.version, "name": self.name, "stage": self.stage, "stage_label": STAGES[self.stage],
            "summary": self.summary, "example": self.example, "deliverable": self.deliverable, "boundary": self.boundary,
            "needs_text": self.needs_text,
            "steps": [{"agent": a, "name": SUB_AGENTS[a]["name"], "authority": SUB_AGENTS[a]["authority"], "purpose": p}
                      for a, p in zip(self.steps, self.purposes)],
            "experts": [{"id": e, "name": EXPERT_NAMES[e]} for e in self.experts],
            "gates": [{"name": g.name, "owner": g.owner, "href": g.href} for g in self.gates],
        }, lang)


# --- shared composition helpers --------------------------------------------------

def _t(lang: str, en: str, zh: str) -> str:
    return zh if lang == "zh" else en


def _ok(results: list[dict], steps: list[Step], agent: str) -> list[dict]:
    return [r for s, r in zip(steps, results) if s.agent == agent and r.get("status") == "ok"]


def _first(results: list[dict], steps: list[Step], agent: str) -> dict:
    rows = _ok(results, steps, agent)
    return rows[0] if rows else {}


def _section(title: str, items: list[str], step: int | None = None) -> dict:
    return {"title": title, "items": [i for i in items if i], "step": step}


def _step_no(steps: list[Step], agent: str) -> int | None:
    return next((i + 1 for i, s in enumerate(steps) if s.agent == agent), None)


def _case_items(intake: dict, lang: str) -> list[str]:
    data = intake.get("data") or {}
    if not data.get("case_id"):
        return [_t(lang, "No work order was created.", "未能建立工单。")]
    return [
        _t(lang, f"Work order {data['case_id']} · {data.get('case_type_label') or ''}",
           f"工单 {data['case_id']} · {data.get('case_type_label') or ''}"),
        _t(lang, f"Risk: {data.get('risk_label') or data.get('risk')}", f"风险等级：{data.get('risk_label') or data.get('risk')}"),
        _t(lang, f"Deadline: {data.get('deadline')}", f"处置时限：{data.get('deadline')}") if data.get("deadline") else "",
        *[_t(lang, f"Issue: {i}", f"问题：{i}") for i in (data.get("issues") or [])[:4]],
        _t(lang, f"Specialists: {', '.join(data.get('team') or [])}", f"参与专家：{'、'.join(data.get('team') or [])}")
        if data.get("team") else "",
    ]


def _clause_items(knowledge: dict, lang: str, limit: int = 5) -> list[str]:
    hits = (knowledge.get("data") or {}).get("hits") or []
    if not hits:
        return [_t(lang, "No clause matched; the work order lists this as a knowledge gap.", "未检索到匹配条款，按知识缺口处理。")]
    return [f"[{h['source_ref']}] {h.get('title') or ''}" for h in hits[:limit]]


def _precedent_items(precedents: dict, lang: str) -> list[str]:
    rows = (precedents.get("data") or {}).get("precedents") or []
    if not rows:
        return [precedents.get("summary") or _t(lang, "No similar closed work order.", "没有相似的已关闭工单。")]
    return [f"{p['case_id']} · {p.get('title') or ''}（{p.get('status')}）" if lang == "zh"
            else f"{p['case_id']} · {p.get('title') or ''} ({p.get('status')})" for p in rows[:3]]


def _case_id(steps: list[Step], results: list[dict]) -> str | None:
    return (_first(results, steps, "intake").get("data") or {}).get("case_id")


# --- 1. NCR rectification closure -------------------------------------------------

def _plan_ncr(message: str, ctx: PlanContext) -> list[Step]:
    project = _project_in_text(message, ctx.project_codes)
    text = message.strip()
    return [
        Step("intake", query=text, project_id=project),
        Step("knowledge", query=text[:MAX_LETTER_QUERY], project_id=project),
        Step("precedents", query=text[:200], depends_on=[0]),
    ]


def _compose_ncr(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    return [
        _section(_t(lang, "Non-conformance work order", "不合格项工单"), _case_items(_first(results, steps, "intake"), lang), _step_no(steps, "intake")),
        _section(_t(lang, "Specification and code basis", "规范与条款依据"), _clause_items(_first(results, steps, "knowledge"), lang),
                 _step_no(steps, "knowledge")),
        _section(_t(lang, "Similar past cases", "类似历史案例"), _precedent_items(_first(results, steps, "precedents"), lang),
                 _step_no(steps, "precedents")),
        _section(_t(lang, "Closure route", "闭环路径"), [
            _t(lang, "Rectification task: requirements, responsible person and due date are set by the project manager.",
               "整改任务：整改要求、责任人和期限由项目经理确定。"),
            _t(lang, "Evidence: site photos and records are uploaded against each requirement; AI only flags evidence gaps.",
               "整改证据：按要求逐项上传现场照片与记录；AI 只提示证据缺口。"),
            _t(lang, "Closure: the inspector signs the re-inspection and the owner's acceptance closes the task.",
               "关闭：复检人签字，业主接受后关闭。"),
        ]),
    ]


# --- 2. Owner letter reply ----------------------------------------------------------

def _plan_letter(message: str, ctx: PlanContext) -> list[Step]:
    project = _project_in_text(message, ctx.project_codes)
    text = message.strip()
    return [
        Step("intake", query=text, project_id=project),
        Step("knowledge", query=text[:MAX_LETTER_QUERY], project_id=project),
        Step("draft", depends_on=[0, 1]),
    ]


def _compose_letter(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    draft = _first(results, steps, "draft")
    points = (draft.get("data") or {}).get("points") or []
    return [
        _section(_t(lang, "What the letter asks", "来函要求"), _case_items(_first(results, steps, "intake"), lang), _step_no(steps, "intake")),
        _section(_t(lang, "Contract and regulatory basis", "合同与法规依据"), _clause_items(_first(results, steps, "knowledge"), lang),
                 _step_no(steps, "knowledge")),
        _section(_t(lang, "Reply points (draft, not sent)", "回函要点（草稿，未发送）"),
                 [p["text"] + "".join(f" [{r}]" for r in p.get("refs") or []) for p in points]
                 or [draft.get("summary") or _t(lang, "No draft was produced.", "未生成草稿。")], _step_no(steps, "draft")),
    ]


def _compose_rfi(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    draft = _first(results, steps, "draft")
    points = (draft.get("data") or {}).get("points") or []
    return [
        _section(_t(lang, "RFI work order", "RFI 工单"), _case_items(_first(results, steps, "intake"), lang), 1),
        _section(_t(lang, "Specification basis", "规范与标准依据"), _clause_items(_first(results, steps, "knowledge"), lang), 2),
        _section(_t(lang, "Answer points (draft for the designer)", "答复要点（草稿，供设计方审定）"),
                 [p["text"] + "".join(f" [{r}]" for r in p.get("refs") or []) for p in points]
                 or [draft.get("summary") or _t(lang, "No draft was produced.", "未生成草稿。")], 3),
    ]


# --- 3. Foreign-language drawing review and take-off -----------------------------------

REVIEW_QUESTION = bi(
    "Drawing review: list the main issues, missing information and items that need clarification from the designer.",
    "图纸会审：列出图纸的主要问题、缺失信息和需要向设计澄清的事项。")
TAKEOFF_QUESTION = bi(
    "Quantity take-off: list the measurable quantities on this drawing with units and the dimensions they come from.",
    "工程量：列出这张图纸上可计量的工程量、单位及其依据的尺寸。")


def _plan_drawing(message: str, ctx: PlanContext) -> list[Step]:
    # Both questions carry the user's message so the drawing number in it is found.
    # The drawing agent routes a question by its words (review is checked before
    # take-off), so each step drops the other step's trigger words: a message such
    # as "会审…并列出工程量" must not turn the take-off step into a second review.
    from .drawings import _REVIEW_QUESTION, _TAKEOFF_QUESTION

    text = message.strip()[:300]
    for_review = " ".join(_TAKEOFF_QUESTION.sub(" ", text).split())
    for_takeoff = " ".join(_REVIEW_QUESTION.sub(" ", text).split())
    return [
        Step("drawing", query=f"{REVIEW_QUESTION['zh']} {for_review}".strip()),
        Step("drawing", query=f"{TAKEOFF_QUESTION['zh']} {for_takeoff}".strip()),
    ]


def _drawing_items(result: dict, lang: str) -> list[str]:
    if not result:
        return [_t(lang, "The step did not complete.", "该步骤未完成。")]
    data = result.get("data") or {}
    if data.get("needs_choice"):
        return [result.get("summary") or ""]
    lines = [line.strip() for line in re.split(r"\n+", result.get("summary") or "") if line.strip()]
    refs = [c.get("ref") or c.get("source_ref") or c.get("id") for c in data.get("citations") or [] if isinstance(c, dict)]
    if refs:
        lines.append(_t(lang, f"Drawing evidence: {', '.join(r for r in refs[:6] if r)}", f"图纸证据：{'、'.join(r for r in refs[:6] if r)}"))
    if data.get("grounded") is False:
        lines.append(_t(lang, "Not fully grounded in the drawing: confirm on the sheet.", "部分内容未在图纸中找到依据，请对照原图确认。"))
    return lines[:8]


def _compose_drawing(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    done = _ok(results, steps, "drawing")
    review, takeoff = (done + [{}, {}])[:2]
    drawing_id = (review.get("data") or {}).get("drawing_id") or (takeoff.get("data") or {}).get("drawing_id")
    sections = [
        _section(_t(lang, "Review issues", "会审问题"), _drawing_items(review, lang), 1),
        _section(_t(lang, "Quantity take-off (draft)", "工程量（草稿）"), _drawing_items(takeoff, lang), 2),
    ]
    if drawing_id:
        sections.append(_section(_t(lang, "Next", "下一步"), [
            _t(lang, f"Open drawing {drawing_id} to confirm scale, storey height and wall thickness before the 3D model and take-off.",
               f"打开图纸 {drawing_id}，先确认比例、层高和墙厚，再生成三维模型和算量。"),
        ]))
    return sections


# --- 4. Safety incident response --------------------------------------------------------

SAFETY_QUERY = bi("incident reporting time limit notification requirement", "事故报告 时限 通报 要求")


def _plan_safety(message: str, ctx: PlanContext) -> list[Step]:
    project = _project_in_text(message, ctx.project_codes)
    text = message.strip()
    return [
        Step("intake", query=text, project_id=project),
        Step("knowledge", query=f"{text[:MAX_LETTER_QUERY - 40]} {SAFETY_QUERY['zh']}", project_id=project),
        Step("precedents", query=text[:200], depends_on=[0]),
    ]


def _compose_safety(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    return [
        _section(_t(lang, "Incident work order", "安全事件工单"), _case_items(_first(results, steps, "intake"), lang), _step_no(steps, "intake")),
        _section(_t(lang, "Reporting and HSE requirements", "报告与安全法规要求"), _clause_items(_first(results, steps, "knowledge"), lang),
                 _step_no(steps, "knowledge")),
        _section(_t(lang, "Similar past incidents", "类似历史事件"), _precedent_items(_first(results, steps, "precedents"), lang),
                 _step_no(steps, "precedents")),
        _section(_t(lang, "Response route", "处置路径"), [
            _t(lang, "Immediate site measures and statutory notification are made by the HSE manager, not by the system.",
               "现场先期处置和法定报告由安全经理完成，系统不代为报告。"),
            _t(lang, "Corrective actions follow the rectification closure: evidence, re-inspection, sign-off.",
               "纠正措施进入整改闭环：留证、复检、签字关闭。"),
        ]),
    ]


# --- 5. Weekly report ---------------------------------------------------------------------

def _plan_weekly(message: str, ctx: PlanContext) -> list[Step]:
    project = _project_in_text(message, ctx.project_codes)
    return [Step("briefing", query=message.strip()[:200] or "周报", project_id=project), Step("approvals")]


def _scoped(run: Dispatch, stmt, model):
    principal = run.principal
    if "platform_admin" not in principal.roles:
        stmt = stmt.where(model.organization_id == principal.organization_id)
    if not principal.has_org_wide_project_access():
        stmt = stmt.where(model.project_id.in_(principal.project_ids))
    return stmt


def weekly_numbers(run: Dispatch, db, project_ids: list[int] | None) -> dict:
    """Counts for the last seven days, within what the user may see."""
    now = utc_now().replace(tzinfo=None)
    since = now - WEEK
    cases = list(db.scalars(_scoped(run, select(Case), Case)))
    tasks = list(db.scalars(_scoped(run, select(RectificationTask), RectificationTask)))
    if project_ids:
        cases = [c for c in cases if c.project_id in project_ids]
        tasks = [t for t in tasks if t.project_id in project_ids]
    naive = lambda d: d.replace(tzinfo=None) if d else None  # noqa: E731
    new_cases = [c for c in cases if naive(c.created_at) and naive(c.created_at) >= since]
    risks: dict[str, int] = {}
    for case in new_cases:
        risks[case.risk] = risks.get(case.risk, 0) + 1
    open_tasks = [t for t in tasks if t.status not in {"CLOSED", "CANCELLED"}]
    return {
        "since": since.date().isoformat(), "until": now.date().isoformat(),
        "new_cases": len(new_cases), "new_by_risk": risks,
        "rectification_opened": sum(1 for t in tasks if naive(t.created_at) and naive(t.created_at) >= since),
        "rectification_closed": sum(1 for t in tasks if naive(t.closed_at) and naive(t.closed_at) >= since),
        "rectification_open": len(open_tasks),
        "rectification_overdue": sum(1 for t in open_tasks if naive(t.due_at) and naive(t.due_at) < now),
    }


def _compose_weekly(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    briefing = _first(results, steps, "briefing")
    data = briefing.get("data") or {}
    week = weekly_numbers(run, db, data.get("project_ids"))
    risk = "、".join(f"{k} {v}" for k, v in sorted(week["new_by_risk"].items())) if lang == "zh" else \
        ", ".join(f"{k} {v}" for k, v in sorted(week["new_by_risk"].items()))
    counts = data.get("counts") or {}
    approvals = _first(results, steps, "approvals")
    return [
        _section(_t(lang, f"This week ({week['since']} – {week['until']})", f"本周（{week['since']} 至 {week['until']}）"), [
            _t(lang, f"New work orders: {week['new_cases']}" + (f" ({risk})" if risk else ""),
               f"新增工单 {week['new_cases']} 个" + (f"（{risk}）" if risk else "")),
            _t(lang, f"Rectification tasks opened {week['rectification_opened']}, closed {week['rectification_closed']}",
               f"整改任务新增 {week['rectification_opened']} 项，关闭 {week['rectification_closed']} 项"),
            _t(lang, f"Rectification still open: {week['rectification_open']} (overdue {week['rectification_overdue']})",
               f"整改在办 {week['rectification_open']} 项（其中逾期 {week['rectification_overdue']} 项）"),
        ]),
        _section(_t(lang, "Current position", "当前状态"), [briefing.get("summary") or ""] if briefing else
                 [_t(lang, "The briefing step did not complete.", "简报步骤未完成。")], _step_no(steps, "briefing")),
        _section(_t(lang, "Needs attention next week", "下周重点关注"),
                 [item["text"] for item in (data.get("items") or [])[:6]] or
                 [_t(lang, "Nothing flagged.", "暂无需要特别关注的事项。")], _step_no(steps, "briefing")),
        _section(_t(lang, "Decisions waiting", "待决策事项"),
                 [approvals.get("summary") or _t(lang, f"{counts.get('approvals', 0)} approvals waiting",
                                                 f"待审批 {counts.get('approvals', 0)} 项")], _step_no(steps, "approvals")),
    ]



# --- 6. Contract risk scan (tender) ----------------------------------------------------------

def _plan_contract(message: str, ctx: PlanContext) -> list[Step]:
    return [Step("contract_review")]


RISK_ZH = {"high": "高", "medium": "中", "low": "低"}


def _compose_contract(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    review = _first(results, steps, "contract_review")
    data = review.get("data") or {}
    order = {"high": 0, "medium": 1, "low": 2}
    findings = sorted(data.get("findings") or [], key=lambda f: order.get(f.get("risk"), 9))
    items = [(f"[{RISK_ZH.get(f['risk'], f['risk'])}] {f['name']}：{f['finding']}" if lang == "zh"
              else f"[{f['risk']}] {f['name']}: {f['finding']}")
             + (f"（{'、'.join(f['basis'])}）" if lang == "zh" and f.get("basis") else f" ({', '.join(f['basis'])})" if f.get("basis") else "")
             for f in findings]
    high = sum(1 for f in findings if f.get("risk") == "high")
    return [
        _section(_t(lang, "Risk findings", "风险发现"), items or [review.get("summary") or _t(lang, "The review did not complete.", "审查未完成。")], 1),
        _section(_t(lang, "Position for the bid", "投标建议"), [
            _t(lang, f"{high} high-risk term(s) to negotiate or price before submission.", f"高风险条款 {high} 项，投标前须谈判修改或计入报价。"),
            _t(lang, "Governing-law findings cite only the law of the contract's country.", "法律依据只引用合同适用国的法律。"),
        ]),
    ]


# --- 7. Market entry permit check (tender) ----------------------------------------------------

def _plan_entry(message: str, ctx: PlanContext) -> list[Step]:
    project = _project_in_text(message, ctx.project_codes)
    text = message.strip()
    return [Step("gates", query=text[:200], project_id=project), Step("knowledge", query=text[:MAX_LETTER_QUERY], project_id=project)]


def _compose_entry(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    gates = _first(results, steps, "gates")
    rows = (gates.get("data") or {}).get("gates") or []
    items = [f"{row['country']} · {g['code']} {g['name']}（{g['authority']}）" if lang == "zh" else f"{row['country']} · {g['code']} {g['name']} ({g['authority']})"
             for row in rows for g in row.get("gates") or []]
    return [
        _section(_t(lang, "Permit gates for this stage", "本阶段许可关口"), items or [gates.get("summary") or
                 _t(lang, "Name the country or project: permit gates differ by country.", "请说明国家或项目：不同国家的许可关口不同。")], 1),
        _section(_t(lang, "Regulatory basis", "法规依据"), _clause_items(_first(results, steps, "knowledge"), lang), 2),
    ]


# --- 8. Tender clarification (tender) ---------------------------------------------------------

def _plan_clarification(message: str, ctx: PlanContext) -> list[Step]:
    text = message.strip()
    return [Step("knowledge", query=text[:MAX_LETTER_QUERY]), Step("glossary", query=text[:200]), Step("draft", depends_on=[0])]


def _compose_clarification(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    terms = (_first(results, steps, "glossary").get("data") or {}).get("terms") or []
    draft = _first(results, steps, "draft")
    points = (draft.get("data") or {}).get("points") or []
    term_items = [" / ".join(str(v) for v in (t.get("zh"), t.get("en"), t.get("local")) if v) for t in terms[:6] if isinstance(t, dict)]
    return [
        _section(_t(lang, "Tender clauses to clarify", "需澄清的招标条款依据"), _clause_items(_first(results, steps, "knowledge"), lang), 1),
        _section(_t(lang, "Local-language terms", "当地语言术语"), term_items or [_t(lang, "No glossary term matched.", "术语库中没有匹配词条。")], 2),
        _section(_t(lang, "Clarification points (draft, not sent)", "澄清问题要点（草稿，未发送）"),
                 [p["text"] + "".join(f" [{r}]" for r in p.get("refs") or []) for p in points]
                 or [draft.get("summary") or _t(lang, "No draft was produced.", "未生成草稿。")], 3),
    ]


# --- 9. Variation valuation and 10. extension of time (construction) ---------------------------

def _plan_variation(message: str, ctx: PlanContext) -> list[Step]:
    project = _project_in_text(message, ctx.project_codes)
    text = message.strip()
    return [Step("intake", query=text, project_id=project), Step("knowledge", query=text[:MAX_LETTER_QUERY], project_id=project),
            Step("progress", query=text[:200], project_id=project)]


def _project_items(progress: dict, lang: str) -> list[str]:
    lines = [line.strip() for line in re.split(r"[;；]\s*", progress.get("summary") or "") if line.strip()]
    return lines[:5] or [_t(lang, "No project in scope.", "没有可查看的项目。")]


def _compose_variation(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    return [
        _section(_t(lang, "Variation work order", "变更工单"), _case_items(_first(results, steps, "intake"), lang), 1),
        _section(_t(lang, "Contract basis for valuation", "计价合同依据"), _clause_items(_first(results, steps, "knowledge"), lang), 2),
        _section(_t(lang, "Budget and schedule position", "预算与进度现状"), _project_items(_first(results, steps, "progress"), lang), 3),
        _section(_t(lang, "Valuation route", "计价路径"), [
            _t(lang, "Record the instruction and quantities before the work is covered.", "隐蔽前记录指令与工程量。"),
            _t(lang, "Price with contract rates where they apply; agree new rates in writing.", "有合同单价的按合同单价，没有的书面商定新单价。"),
        ]),
    ]


def _plan_eot(message: str, ctx: PlanContext) -> list[Step]:
    return [*_plan_variation(message, ctx), Step("precedents", query=message.strip()[:200], depends_on=[0])]


def _compose_eot(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    progress = _first(results, steps, "progress")
    days = (progress.get("data") or {}).get("eot_requested_days")
    return [
        _section(_t(lang, "Delay event work order", "延误事件工单"), _case_items(_first(results, steps, "intake"), lang), 1),
        _section(_t(lang, "Entitlement and notice clauses", "权利与通知条款"), _clause_items(_first(results, steps, "knowledge"), lang), 2),
        _section(_t(lang, "Schedule effect", "工期影响"), _project_items(progress, lang) +
                 ([] if days is not None else [_t(lang, "State the days claimed to see their effect on the variance.", "写明申请顺延天数即可计算对进度偏差的影响。")]), 3),
        _section(_t(lang, "Similar past claims", "类似历史索赔"), _precedent_items(_first(results, steps, "precedents"), lang), 4),
    ]


# --- 11. Handover readiness (handover) -----------------------------------------------------------

def _plan_handover(message: str, ctx: PlanContext) -> list[Step]:
    project = _project_in_text(message, ctx.project_codes)
    return [Step("commissioning", query=message.strip()[:200] or "移交", project_id=project), Step("approvals")]


def _compose_handover(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    commissioning = _first(results, steps, "commissioning")
    items = (commissioning.get("data") or {}).get("items") or []
    blocked = [i for i in items if not i.get("ready")]
    docs = [i for i in items if (i.get("documents") or 0) < 100]
    return [
        _section(_t(lang, "Systems not ready for handover", "尚不具备移交条件的系统"),
                 [_t(lang, f"{i['system']} ({i['asset']}): readiness {i['readiness']:.0f}%, {i['punch_open']} punch item(s) open",
                     f"{i['system']}（{i['asset']}）：就绪度 {i['readiness']:.0f}%，未关闭整改项 {i['punch_open']} 项") for i in blocked[:8]]
                 or [commissioning.get("summary") or _t(lang, "Every system is ready.", "所有系统均已具备移交条件。")], 1),
        _section(_t(lang, "Handover documents incomplete", "移交资料未齐全"),
                 [_t(lang, f"{i['system']}: documents {i['documents']:.0f}%", f"{i['system']}：资料完整度 {i['documents']:.0f}%") for i in docs[:8]]
                 or [_t(lang, "All recorded documents are complete.", "登记的移交资料均已齐全。")], 1),
        _section(_t(lang, "Decisions waiting", "待决策事项"), [_first(results, steps, "approvals").get("summary") or ""], 2),
    ]


# --- 12. Asset maintenance (operation) ------------------------------------------------------------

def _plan_maintenance(message: str, ctx: PlanContext) -> list[Step]:
    project = _project_in_text(message, ctx.project_codes)
    text = message.strip()[:160]
    return [Step("twin", query=f"维护 维保 {text}".strip(), project_id=project),
            Step("twin", query=f"传感器告警 {text}".strip(), project_id=project)]


def _compose_maintenance(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    done = _ok(results, steps, "twin")
    data = {}
    for r in done:
        for key, value in (r.get("data") or {}).items():
            data.setdefault(key, value)
    assets = data.get("assets") or []
    alerts = {a["id"]: a for r in done for a in (r.get("data") or {}).get("alerts") or []}
    work = [m for a in assets for m in a.get("maintenance") or []]
    return [
        _section(_t(lang, "Maintenance due or open", "到期与未完成维护"),
                 [f"{m['id']} {m['description']}（{m['due_at']}）" if lang == "zh" else f"{m['id']} {m['description']} ({m['due_at']})" for m in work[:8]]
                 or [_t(lang, "No open maintenance on the twin.", "数字孪生中没有未完成的维护。")], 1),
        _section(_t(lang, "Sensor alerts", "传感器告警"),
                 [_t(lang, f"{a['id']} {a['type']} {a['value']}{a['unit']} (warning {a['warning']}, critical {a['critical']})",
                     f"{a['id']} {a['type']} {a['value']}{a['unit']}（预警 {a['warning']}，危险 {a['critical']}）") for a in alerts.values()]
                 or [_t(lang, "No sensor alert.", "没有传感器告警。")], 2),
        _section(_t(lang, "Asset condition", "资产状况"),
                 [_t(lang, f"{a['name']}: {a['status']}, health {a['health']:.0f}", f"{a['name']}：{a['status']}，健康度 {a['health']:.0f}") for a in assets[:8]]
                 or [_t(lang, "These projects have no digital twin yet.", "这些项目还没有数字孪生数据。")], 1),
    ]


# --- 13. Environmental and community complaint (whole lifecycle) ---------------------------------

def _plan_complaint(message: str, ctx: PlanContext) -> list[Step]:
    project = _project_in_text(message, ctx.project_codes)
    text = message.strip()
    return [
        Step("intake", query=text, project_id=project),
        Step("knowledge", query=f"{text[:MAX_LETTER_QUERY - 30]} 环境 噪声 限值 许可", project_id=project),
        Step("precedents", query=text[:200], depends_on=[0]),
    ]


def _compose_environment(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> list[dict]:
    lang = run.lang
    return [
        _section(_t(lang, "Complaint work order", "投诉工单"), _case_items(_first(results, steps, "intake"), lang), 1),
        _section(_t(lang, "Environmental permit and limits", "环保许可与限值依据"), _clause_items(_first(results, steps, "knowledge"), lang), 2),
        _section(_t(lang, "Similar past complaints", "类似历史投诉"), _precedent_items(_first(results, steps, "precedents"), lang), 3),
        _section(_t(lang, "Response route", "处置路径"), [
            _t(lang, "Measure on site (noise, dust, water) before replying; record the readings as evidence.",
               "答复前先现场监测噪声、粉尘或水质，读数作为证据留存。"),
            _t(lang, "Community replies are issued by the stakeholder manager, not by the system.", "对社区的答复由公共关系负责人发出，系统不对外发送。"),
        ]),
    ]

# --- registry ----------------------------------------------------------------------------

_APPROVE = Gate(bi("Approve the response plan", "审批处置方案"), bi("Project manager", "项目经理"), "/cases/{case}")

SKILLS: dict[str, Skill] = {s.id: s for s in (
    Skill(
        id="ncr_closure", name=bi("NCR rectification closure", "NCR 整改闭环"), stage="construction",
        summary=bi("Turns a non-conformance report into a work order with its specification basis and similar cases, "
                   "then routes it through rectification, evidence, re-inspection and sign-off.",
                   "把不合格项报告转成工单，给出规范依据和类似案例，再走整改、留证、复检、签字关闭。"),
        example=bi("NCR-0123 on MY-RAIL-A: concrete cover to pier P12 reinforcement measured 28 mm against 50 mm specified. Rectify within 7 days.",
                   "NCR-0123：MY-RAIL-A P12 墩钢筋保护层实测 28 mm，设计要求 50 mm，要求 7 天内整改。"),
        signals=re.compile(r"\bNCR\b|不合格|非符合|non-?conformance|整改通知|质量缺陷|defect notice", re.IGNORECASE),
        steps=("intake", "knowledge", "precedents"),
        purposes=(bi("Create the NCR work order", "建立不合格项工单"), bi("Find the specification basis", "查规范依据"),
                  bi("Find similar closed cases", "找类似案例")),
        experts=("quality", "engineering", "construction", "corrective_action"),
        gates=(_APPROVE,
               Gate(bi("Dispatch the rectification task", "派发整改任务"), bi("Project manager", "项目经理"), "/rectification"),
               Gate(bi("Upload rectification evidence", "上传整改证据"), bi("Responsible engineer", "责任工程师"), "/rectification"),
               Gate(bi("Sign the re-inspection", "复检签字"), bi("Inspector", "复检人"), "/rectification"),
               Gate(bi("Owner acceptance and closure", "业主接受并关闭"), bi("Project manager", "项目经理"), "/rectification")),
        deliverable=bi("Work order, specification basis, similar cases and the closure route", "工单、规范依据、类似案例与闭环路径"),
        boundary=bi("AI flags evidence gaps only; physical rectification, re-inspection and closure are signed by people.",
                    "AI 只提示证据缺口；现场整改、复检和关闭由人签字完成。"),
        plan=_plan_ncr, compose=_compose_ncr,
    ),
    Skill(
        id="owner_letter_reply", name=bi("Owner letter reply", "业主函件回复"), stage="construction",
        summary=bi("Reads an owner's or engineer's letter in any language, finds the contract and regulatory basis, "
                   "and drafts cited reply points for the contracts team.",
                   "读懂任意语言的业主或监理来函，查合同与法规依据，起草带引用的回函要点供合同团队审定。"),
        example=bi("Engineer's letter on MY-RAIL-A: the contractor shall submit a revised programme within 14 days and explain the delay at Section 3.",
                   "MY-RAIL-A 监理来函：承包商须在 14 天内提交修订进度计划，并说明第 3 标段延误原因。"),
        signals=re.compile(r"来函|业主函|监理函|回函|\bletter\b|notice to|通知函", re.IGNORECASE),
        steps=("intake", "knowledge", "draft"),
        purposes=(bi("Read the letter into a work order", "读懂来函并建单"), bi("Find the contract basis", "查合同与法规依据"),
                  bi("Draft cited reply points", "起草带引用的回函要点")),
        experts=("contract", "claims", "localization", "engineering"),
        gates=(_APPROVE,
               Gate(bi("Generate the reply draft", "生成正式回复草稿"), bi("Contracts engineer", "合同工程师"), "/cases/{case}"),
               Gate(bi("Independent verification", "独立核验"), bi("Verifier", "核验人"), "/cases/{case}"),
               Gate(bi("Send the reply (outside the system)", "发送回函（系统外完成）"), bi("Project manager", "项目经理"))),
        deliverable=bi("Letter summary, contract basis and cited reply points", "来函要点、合同依据与带引用的回函要点"),
        boundary=bi("Reply points are a draft and are never sent by the system; they admit no liability, cost or time.",
                    "回函要点仅为草稿，系统不发送，不承认责任、费用或工期。"),
        plan=_plan_letter, compose=_compose_letter,
    ),
    Skill(
        id="drawing_review_qto", name=bi("Drawing review and take-off", "外文图纸会审与算量"), stage="design",
        summary=bi("Reviews an uploaded foreign-language drawing for issues and missing information and drafts "
                   "the measurable quantities, each traced to the sheet.",
                   "对已上传的外文图纸做会审，找出问题和缺失信息，并起草可计量的工程量，每项可追溯到原图。"),
        example=bi("Review MY-RAIL-A drawing STA-A-101 and list its quantities.", "会审 MY-RAIL-A 图纸 STA-A-101 并列出工程量。"),
        signals=re.compile(r"会审|算量|工程量|take-?off|bill of quantities|drawing review", re.IGNORECASE),
        steps=("drawing", "drawing"),
        purposes=(bi("Review: issues and missing information", "会审：问题与缺失信息"), bi("Take-off: measurable quantities", "算量：可计量工程量")),
        experts=("design-review", "drawing_qto", "engineering", "localization"),
        gates=(Gate(bi("Confirm scale, storey height and wall thickness", "确认比例、层高、墙厚"), bi("Engineer", "工程师"), "/drawings"),
               Gate(bi("Review the issue list with the designer", "与设计方澄清会审问题"), bi("Design manager", "设计经理"), "/drawings"),
               Gate(bi("Check the take-off before use", "算量结果使用前复核"), bi("Quantity surveyor", "造价工程师"), "/drawings")),
        deliverable=bi("Review issue list and draft quantities with drawing evidence", "会审问题清单与带图纸依据的工程量草稿"),
        boundary=bi("The take-off and model are drafts: not for construction or valuation until checked by a quantity surveyor.",
                    "算量和模型均为草稿，经造价工程师复核前不得用于施工或结算。"),
        plan=_plan_drawing, compose=_compose_drawing,
    ),
    Skill(
        id="safety_incident", name=bi("Safety incident response", "安全事件处置"), stage="construction",
        summary=bi("Turns a site safety event into an HSE work order, finds the reporting obligations and similar "
                   "incidents, and routes corrective actions into the closure loop.",
                   "把现场安全事件转成 HSE 工单，查出报告义务和类似事件，并把纠正措施纳入整改闭环。"),
        example=bi("This morning on MY-RAIL-A a worker fell from the scaffold at pier P47 and was taken to hospital; the edge guardrail was missing.",
                   "今天上午 MY-RAIL-A P47 墩一名工人从脚手架坠落送医，临边防护栏缺失。"),
        signals=re.compile(r"安全事件|事故|受伤|坠落|险情|未遂|\bSIR\b|incident|injur|near miss|fatal", re.IGNORECASE),
        steps=("intake", "knowledge", "precedents"),
        purposes=(bi("Create the HSE work order", "建立 HSE 工单"), bi("Find reporting obligations", "查报告义务"),
                  bi("Find similar incidents", "找类似事件")),
        experts=("hse", "compliance", "workforce", "corrective_action"),
        gates=(Gate(bi("Immediate site measures and statutory report", "现场先期处置与法定报告"), bi("HSE manager", "安全经理")),
               _APPROVE,
               Gate(bi("Corrective action rectification and re-inspection", "纠正措施整改与复检"), bi("HSE manager", "安全经理"), "/rectification")),
        deliverable=bi("HSE work order, reporting requirements, similar incidents and the response route",
                       "HSE 工单、报告要求、类似事件与处置路径"),
        boundary=bi("The system does not report to authorities or stop work; those are HSE manager decisions.",
                    "系统不向主管部门报告，也不下达停工指令，这些由安全经理决定。"),
        plan=_plan_safety, compose=_compose_safety,
    ),
    Skill(
        id="weekly_report", name=bi("Weekly report", "周报生成"), stage="all",
        summary=bi("Assembles the week's new work orders, rectification progress, open risks and decisions waiting "
                   "from live project data.",
                   "从项目实时数据汇总本周新增工单、整改进展、在办风险和待决策事项。"),
        example=bi("Generate this week's report for MY-RAIL-A.", "生成 MY-RAIL-A 本周周报。"),
        signals=re.compile(r"周报|weekly report|week(?:ly)? summary|本周(?:汇总|总结|情况)", re.IGNORECASE),
        steps=("briefing", "approvals"),
        purposes=(bi("Collect the project position", "汇总项目状态"), bi("List decisions waiting", "列出待决策事项")),
        experts=("planning", "risk", "quality", "hse"),
        gates=(Gate(bi("Review and issue the report", "审阅后发布周报"), bi("Project manager", "项目经理")),),
        deliverable=bi("Week counts, current position, next-week focus and decisions waiting", "本周数据、当前状态、下周重点与待决策事项"),
        boundary=bi("Every figure is counted from the platform's records for the last seven days; nothing is estimated.",
                    "所有数字均按平台近 7 天记录统计，不做估算。"),
        plan=_plan_weekly, compose=_compose_weekly, needs_text=False,
    ),
    Skill(
        id="contract_risk_scan", name=bi("Contract risk scan", "合同风险审查"), stage="tender",
        summary=bi("Reviews pasted tender or subcontract clauses term by term and flags payment, delay-damages, claims, "
                   "liability and dispute risks against the governing country's law.",
                   "逐条审查招标或分包合同条款，按适用国法律标出付款、误期违约金、索赔、责任与争议风险。"),
        example=bi("Please review this contract for risk. Clause 4: The Employer shall pay within 45 days of the invoice. "
                   "Clause 9: The Contractor shall not be liable for any structural defect after taking-over. "
                   "Clause 11: Delay damages of AED 20,000 per day. This Contract is governed by the laws of the United Arab Emirates.",
                   "请审查以下分包合同条款的风险：第5条 付款：总包方在收到业主付款后30天内向分包方支付进度款。"
                   "第8条 误期违约金：分包方每延误一天按合同价0.5%支付违约金。第12条 索赔：分包方应在事件发生后7天内提出索赔通知，"
                   "否则视为放弃。本合同适用马来西亚法律。"),
        signals=re.compile(r"合同(?:审查|风险)|分包合同|招标文件|contract review|review (?:this|the) contract|tender documents?", re.IGNORECASE),
        steps=("contract_review",), purposes=(bi("Review clause by clause", "逐条审查条款"),),
        experts=("contract", "claims", "compliance", "cost"),
        gates=(Gate(bi("Review by the contracts manager", "合同经理复核"), bi("Contracts manager", "合同经理")),
               Gate(bi("Bid / no-bid and pricing decision", "投标决策与风险报价"), bi("Bid director", "投标负责人"))),
        deliverable=bi("Risk findings ranked by severity with legal basis", "按严重程度排序、带法律依据的风险清单"),
        boundary=bi("A risk screen, not legal advice; the legal team signs off the contract position.", "这是风险筛查，不是法律意见；合同立场由法务签认。"),
        plan=_plan_contract, compose=_compose_contract,
    ),
    Skill(
        id="market_entry_check", name=bi("Market entry permit check", "当地准入与许可核查"), stage="tender",
        summary=bi("Lists the permit gates a project must pass in the target country at its lifecycle stage, with the regulatory basis.",
                   "列出目标国家在当前阶段必须取得的许可关口及其法规依据。"),
        example=bi("Which permits does SA-METRO-C need at the design stage in Saudi Arabia?", "沙特 SA-METRO-C 设计阶段需要哪些许可？"),
        signals=re.compile(r"准入|许可关口|需要(?:哪些|什么)(?:许可|证照)|which permits|market entry|licen[cs]e to operate", re.IGNORECASE),
        steps=("gates", "knowledge"), purposes=(bi("List permit gates for the stage", "列出本阶段许可关口"), bi("Find the regulatory basis", "查法规依据")),
        experts=("compliance", "localization", "knowledge"),
        gates=(Gate(bi("Confirm with local counsel", "当地律师或顾问确认"), bi("Legal / compliance", "法务合规")),),
        deliverable=bi("Permit gate list and regulatory basis", "许可关口清单与法规依据"),
        boundary=bi("Permit lists come from the country packs; authorities' current requirements must be confirmed locally.",
                    "许可清单来自国别知识包，主管部门的最新要求须在当地确认。"),
        plan=_plan_entry, compose=_compose_entry,
    ),
    Skill(
        id="tender_clarification", name=bi("Tender clarification", "招标澄清问题"), stage="tender",
        summary=bi("Finds the clauses behind an unclear tender requirement, gives the local-language terms and drafts "
                   "clarification points for the tender team.",
                   "找出招标要求不清的条款依据，给出当地语言术语，起草澄清问题要点供投标团队审定。"),
        example=bi("The Malaysian tender says the main contractor pays subcontractors only after the owner pays it, and gives no cap on "
                   "delay damages. Does this conflict with CIPAA? Draft clarification points.",
                   "马来西亚招标文件规定总包收到业主付款后才向分包付款，且未写明误期违约金上限，是否与 CIPAA 冲突？请起草澄清问题要点。"),
        signals=re.compile(r"澄清|clarification|tender quer|招标疑问", re.IGNORECASE),
        steps=("knowledge", "glossary", "draft"),
        purposes=(bi("Find the clauses behind the question", "查条款依据"), bi("Give local-language terms", "给出当地语言术语"),
                  bi("Draft clarification points", "起草澄清要点")),
        experts=("contract", "localization", "compliance"),
        gates=(Gate(bi("Tender team approves the questions", "投标团队审定问题"), bi("Bid director", "投标负责人")),
               Gate(bi("Submit through the tender portal (outside the system)", "通过招标平台提交（系统外完成）"), bi("Bid director", "投标负责人"))),
        deliverable=bi("Clause basis, terms and draft clarification points", "条款依据、术语与澄清要点草稿"),
        boundary=bi("Points are a draft and are never submitted by the system.", "要点仅为草稿，系统不提交。"),
        plan=_plan_clarification, compose=_compose_clarification,
    ),
    Skill(
        id="rfi_response", name=bi("Design RFI", "设计 RFI 处理"), stage="design",
        summary=bi("Turns a request for information into a tracked work order, finds the specification basis and drafts "
                   "cited answer points for the design manager.",
                   "把设计 RFI 转成可跟踪的工单，查规范依据，起草带引用的答复要点供设计经理审定。"),
        example=bi("RFI-045 on MY-RAIL-A: the drawing shows 200 mm slab at grid C-4 but the schedule says 250 mm; please confirm.",
                   "RFI-045（MY-RAIL-A）：C-4 轴线楼板图纸为 200 mm，构件表为 250 mm，请确认。"),
        signals=re.compile(r"\bRFI\b|request for information|设计澄清|技术核定", re.IGNORECASE),
        steps=("intake", "knowledge", "draft"),
        purposes=(bi("Track the RFI as a work order", "建单跟踪 RFI"), bi("Find the specification basis", "查规范依据"),
                  bi("Draft answer points", "起草答复要点")),
        experts=("design-review", "engineering", "interface"),
        gates=(_APPROVE, Gate(bi("Designer's formal answer", "设计方正式答复"), bi("Design manager", "设计经理"), "/cases/{case}")),
        deliverable=bi("RFI work order, specification basis and draft answer points", "RFI 工单、规范依据与答复要点草稿"),
        boundary=bi("The designer of record answers the RFI; AI points are a draft.", "RFI 由设计责任方正式答复，AI 要点仅为草稿。"),
        plan=_plan_letter, compose=_compose_rfi,
    ),
    Skill(
        id="variation_valuation", name=bi("Variation valuation", "变更与签证计价"), stage="construction",
        summary=bi("Records an instructed change as a work order, finds the valuation clauses and shows the project's "
                   "budget and schedule position before it is priced.",
                   "把变更指令记录为工单，查计价条款，给出计价前的项目预算与进度现状。"),
        example=bi("Engineer's instruction VO-12: add a 60 m drainage culvert at CH 12+300 on MY-RAIL-A.",
                   "监理指令 VO-12：MY-RAIL-A 在 CH 12+300 增加 60 m 排水涵洞，请评估变更计价。"),
        signals=re.compile(r"变更|签证|计价|variation|change order|\bVO-?\d", re.IGNORECASE),
        steps=("intake", "knowledge", "progress"),
        purposes=(bi("Record the change instruction", "记录变更指令"), bi("Find valuation clauses", "查计价条款"),
                  bi("Show budget and schedule position", "给出预算与进度现状")),
        experts=("cost", "contract", "planning", "engineering"),
        gates=(_APPROVE, Gate(bi("Quantity surveyor prices the change", "造价工程师计价"), bi("Quantity surveyor", "造价工程师"), "/cases/{case}"),
               Gate(bi("Engineer / owner agrees the valuation", "监理或业主确认计价"), bi("Contracts manager", "合同经理"))),
        deliverable=bi("Variation work order, valuation basis and budget position", "变更工单、计价依据与预算现状"),
        boundary=bi("The system does not price the change; rates and amounts are set by the quantity surveyor.", "系统不给出变更金额，单价与金额由造价工程师确定。"),
        plan=_plan_variation, compose=_compose_variation,
    ),
    Skill(
        id="eot_claim", name=bi("Extension of time claim", "工期延长索赔"), stage="construction",
        summary=bi("Records a delay event, finds the entitlement and notice clauses, computes the effect of the days "
                   "claimed on the schedule variance and lists similar past claims.",
                   "记录延误事件，查权利与通知条款，计算申请顺延天数对进度偏差的影响，并列出类似历史索赔。"),
        example=bi("Heavy rain stopped earthworks on MY-RAIL-A for 12 days; we intend to claim an extension of 12 days.",
                   "MY-RAIL-A 连续暴雨导致土方停工 12 天，拟申请工期顺延 12 天。"),
        signals=re.compile(r"工期延长|顺延|延期索赔|extension of time|\bEOT\b", re.IGNORECASE),
        steps=("intake", "knowledge", "progress", "precedents"),
        purposes=(bi("Record the delay event", "记录延误事件"), bi("Find entitlement and notice clauses", "查权利与通知条款"),
                  bi("Compute the schedule effect", "计算工期影响"), bi("Find similar claims", "找类似索赔")),
        experts=("claims", "contract", "planning", "risk"),
        gates=(Gate(bi("Serve the notice within the contract period", "在合同时限内发出索赔通知"), bi("Contracts manager", "合同经理")),
               _APPROVE, Gate(bi("Prepare the delay analysis", "编制延误分析"), bi("Planning engineer", "计划工程师"), "/cases/{case}")),
        deliverable=bi("Delay work order, entitlement clauses, schedule effect and precedents", "延误工单、权利条款、工期影响与类案"),
        boundary=bi("The schedule effect is arithmetic on the recorded variance, not a delay analysis.", "工期影响只是在已记录偏差上的计算，不是延误分析。"),
        plan=_plan_eot, compose=_compose_eot,
    ),
    Skill(
        id="handover_readiness", name=bi("Handover readiness", "调试遗留项与移交资料"), stage="handover",
        summary=bi("Lists the systems not ready for handover, their open punch items and incomplete documents, and the decisions waiting.",
                   "列出尚不具备移交条件的系统、未关闭的遗留项和不齐全的移交资料，以及待决策事项。"),
        example=bi("Which systems on SA-METRO-C are not ready for handover?", "SA-METRO-C 哪些系统还不能移交？"),
        signals=re.compile(r"移交|遗留项|尾项|punch|handover|调试", re.IGNORECASE),
        steps=("commissioning", "approvals"),
        purposes=(bi("Check readiness, punch items and documents", "核对就绪度、遗留项与资料"), bi("List decisions waiting", "列出待决策事项")),
        experts=("commissioning", "asset", "quality"),
        gates=(Gate(bi("Close punch items and re-test", "关闭遗留项并复测"), bi("Commissioning engineer", "调试工程师")),
               Gate(bi("Joint handover inspection with the owner", "与业主联合移交验收"), bi("Project manager", "项目经理"))),
        deliverable=bi("Blocked systems, open punch items, incomplete documents", "受阻系统、未关闭遗留项、不齐全资料"),
        boundary=bi("Readiness figures come from the commissioning register; handover is signed by the owner.", "就绪度来自调试登记，移交由业主签认。"),
        plan=_plan_handover, compose=_compose_handover, needs_text=False,
    ),
    Skill(
        id="asset_maintenance", name=bi("Asset maintenance plan", "资产维保计划"), stage="operation",
        summary=bi("Collects maintenance due, sensor alerts and asset condition from the digital twin into one maintenance list.",
                   "从数字孪生汇总到期维护、传感器告警和资产状况，形成维保清单。"),
        example=bi("Maintenance plan for MY-RAIL-A this week.", "MY-RAIL-A 本周维保计划。"),
        signals=re.compile(r"维保|维护计划|保养|maintenance plan|preventive maintenance", re.IGNORECASE),
        steps=("twin", "twin"),
        purposes=(bi("Collect maintenance due", "汇总到期维护"), bi("Collect sensor alerts", "汇总传感器告警")),
        experts=("asset", "plant", "risk"),
        gates=(Gate(bi("Maintenance supervisor schedules the work", "维保主管排定作业"), bi("Maintenance supervisor", "维保主管")),),
        deliverable=bi("Maintenance due, sensor alerts and asset condition", "到期维护、传感器告警与资产状况"),
        boundary=bi("Values come from the twin's sensors and records; no failure is predicted.", "数值来自孪生传感器与记录，不做故障预测。"),
        plan=_plan_maintenance, compose=_compose_maintenance, needs_text=False,
    ),
    Skill(
        id="community_complaint", name=bi("Environmental and community complaint", "环境与社区投诉处理"), stage="all",
        summary=bi("Turns a noise, dust, water or access complaint into a work order with the permit limits and similar "
                   "complaints, and keeps the reply with the stakeholder manager.",
                   "把噪声、粉尘、水质或通行投诉转成工单，给出许可限值和类似投诉，对外答复由公共关系负责人完成。"),
        example=bi("Residents near CH 8+200 on MY-RAIL-A complain about night-time piling noise and dust on the access road.",
                   "MY-RAIL-A CH 8+200 附近居民投诉夜间打桩噪声和便道扬尘。"),
        signals=re.compile(r"投诉|居民|社区|噪声|噪音|扬尘|粉尘|complain|residents?|community|noise|dust", re.IGNORECASE),
        steps=("intake", "knowledge", "precedents"),
        purposes=(bi("Record the complaint", "记录投诉"), bi("Find permit limits", "查许可与限值"), bi("Find similar complaints", "找类似投诉")),
        experts=("environment_stakeholder", "compliance", "hse"),
        gates=(_APPROVE, Gate(bi("Reply to the community", "答复社区"), bi("Stakeholder manager", "公共关系负责人"))),
        deliverable=bi("Complaint work order, limits and response route", "投诉工单、限值依据与处置路径"),
        boundary=bi("The system sends nothing to residents or authorities.", "系统不向居民或主管部门发送任何内容。"),
        plan=_plan_complaint, compose=_compose_environment,
    ),
)}


def suggest(message: str) -> Skill | None:
    """The skill whose signals a free-text message matches, if exactly one does."""
    hits = [s for s in SKILLS.values() if s.signals.search(message)]
    return hits[0] if len(hits) == 1 else None


def deliverable(skill: Skill, steps: list[Step], results: list[dict], run: Dispatch, db) -> dict:
    lang = run.lang
    case_id = _case_id(steps, results)
    failed = [i + 1 for i, r in enumerate(results) if r.get("status") != "ok"]
    gates = []
    for gate in skill.gates:
        href = gate.href.replace("{case}", case_id) if case_id and "{case}" in gate.href else ("" if "{case}" in gate.href else gate.href)
        gates.append({"name": localize(gate.name, lang), "owner": localize(gate.owner, lang), "href": href})
    return {
        "skill_id": skill.id, "version": skill.version, "name": localize(skill.name, lang),
        "status": "PARTIAL" if failed else "COMPLETE", "failed_steps": failed, "case_id": case_id,
        "sections": skill.compose(skill, steps, results, run, db), "gates": gates,
        "boundary": localize(skill.boundary, lang),
    }


# --- API ---------------------------------------------------------------------------------

router = APIRouter(prefix="/assistant", tags=["assistant"])


@router.get("/skills")
def list_skills(lang: str = Depends(get_lang)):
    """The lifecycle skill library, in lifecycle order."""
    ordered = sorted(SKILLS.values(), key=lambda s: STAGE_ORDER.index(s.stage))
    return [s.view(lang) for s in ordered]


@router.get("/skills/{skill_id}")
def get_skill(skill_id: str, lang: str = Depends(get_lang)):
    skill = SKILLS.get(skill_id)
    if skill is None:
        raise HTTPException(404, "Skill not found")
    return skill.view(lang)


__all__ = ["SKILLS", "Skill", "suggest", "deliverable", "router"]
