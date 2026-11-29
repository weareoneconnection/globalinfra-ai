"""HTTP surface of the agent organization."""
from __future__ import annotations

from collections import defaultdict
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..i18n import get_lang, localize
from ..llm import LLMError
from ..models import AgentTrace, Approval, Case, CaseInput, ExecutionReceipt, utc_now
from ..security import Principal, get_principal, require_project, require_roles
from .cards import CARDS, GOVERNANCE_AGENTS

router = APIRouter(tags=["agent-organization"])


def _case_scope(principal: Principal) -> list:
    scope = []
    if "platform_admin" not in principal.roles:
        scope.append(Case.organization_id == principal.organization_id)
    if not principal.has_org_wide_project_access():
        scope.append(Case.project_id.in_(principal.project_ids))
    return scope


def _require_case_scope(db: Session, principal: Principal, case_id: str) -> Case:
    case = db.get(Case, case_id)
    if case is None:
        raise HTTPException(404, "Case not found")
    if "platform_admin" not in principal.roles and case.organization_id != principal.organization_id:
        raise HTTPException(404, "Case not found")
    if case.project_id is not None:
        require_project(principal, case.project_id, db)
    elif not principal.has_org_wide_project_access():
        raise HTTPException(404, "Case not found")
    return case


@router.get("/agents/cards")
def agent_cards(lang: str = Depends(get_lang)):
    return localize([card.payload() for card in CARDS.values()], lang)


def _final_findings(traces: list[AgentTrace]) -> dict[str, AgentTrace]:
    best: dict[str, AgentTrace] = {}
    for trace in traces:
        if trace.kind != "specialist":
            continue
        if trace.round == 1 or (trace.output or {}).get("adopted"):
            best[trace.agent_id] = trace
    return best


def _run_status(verification: dict | None) -> str | None:
    """Three-state verification; runs recorded before 3.0 only carry ``passed``."""
    if not verification:
        return None
    return verification.get("status") or ("PASSED" if verification.get("passed") else "FAILED")


def _latest_reviews(db: Session, run_ids: list[str]) -> dict[tuple[str, str], AgentTrace]:
    latest: dict[tuple[str, str], AgentTrace] = {}
    for trace in db.scalars(select(AgentTrace).where(AgentTrace.kind == "review", AgentTrace.run_id.in_(run_ids or [""])).order_by(AgentTrace.id)):
        latest[(trace.run_id, trace.agent_id)] = trace
    return latest


@router.get("/cases/{case_id}/agent-run")
def case_agent_run(case_id: str, principal: Principal = Depends(get_principal), db: Session = Depends(get_db), lang: str = Depends(get_lang)):
    _require_case_scope(db, principal, case_id)
    latest = db.scalar(select(AgentTrace.run_id).where(AgentTrace.case_id == case_id, AgentTrace.kind == "team").order_by(AgentTrace.id.desc()))
    traces = list(db.scalars(select(AgentTrace).where(AgentTrace.case_id == case_id, AgentTrace.run_id == latest).order_by(AgentTrace.id))) if latest else []
    by_kind = {t.kind: t for t in traces if t.kind != "specialist"}
    team = (by_kind.get("team").output or {}).get("team", []) if by_kind.get("team") else []
    final = _final_findings(traces)
    reviews = _latest_reviews(db, [latest] if latest else [])
    second = {t.agent_id: t.output or {} for t in traces if t.kind == "specialist" and (t.output or {}).get("second_search")}
    findings = []
    for member in team:
        trace = final.get(member["agent_id"])
        if trace is None:
            continue
        out = trace.output or {}
        findings.append({
            "agent_id": member["agent_id"], "name": member["name"], "round": trace.round, "status": out.get("status"),
            "claim": out.get("claim"), "evidence_refs": out.get("evidence_refs", []), "confidence": out.get("confidence"),
            "gaps": out.get("gaps", []), "actions": out.get("actions", []), "questions": out.get("questions", []),
            "context": out.get("context", []), "method": out.get("method"), "tool_calls": trace.tool_calls,
            "duration_ms": trace.duration_ms,
            "second_search": ({"adopted": second[member["agent_id"]].get("adopted", False),
                               "candidate_sources": second[member["agent_id"]].get("candidate_sources", [])}
                              if member["agent_id"] in second else None),
            "review": ({"verdict": review.status, "note": (review.output or {}).get("note", ""),
                        "reviewer": (review.output or {}).get("reviewer")}
                       if (review := reviews.get((latest, member["agent_id"]))) else None),
        })
    coordinator = by_kind.get("coordinator")
    inputs = list(db.scalars(select(CaseInput).where(CaseInput.case_id == case_id).order_by(CaseInput.id)))
    payload = {
        "case_id": case_id, "run_id": traces[0].run_id if traces else None, "team": team, "findings": findings,
        "issues": (coordinator.output or {}).get("issues", []) if coordinator else [],
        "unresolved": (coordinator.output or {}).get("unresolved", []) if coordinator else [],
        "pending": (coordinator.output or {}).get("pending", []) if coordinator else [],
        "verification_status": _run_status(by_kind["verifier"].output if "verifier" in by_kind else None),
        "plan": (by_kind["planner"].output or {}).get("steps", []) if "planner" in by_kind else [],
        "verification": by_kind["verifier"].output if "verifier" in by_kind else None,
        "questions": [{"id": row.id, "agent_id": row.agent_id, "agent": CARDS[row.agent_id].name if row.agent_id in CARDS else row.agent_id,
                       "question": row.question, "status": row.status, "answer": row.answer} for row in inputs],
    }
    return localize(payload, lang)


class InputAnswer(BaseModel):
    input_id: int = Field(gt=0)
    answer: str = Field(min_length=1, max_length=4000)


@router.post("/cases/{case_id}/inputs")
async def answer_case_input(
    case_id: str, payload: InputAnswer,
    principal: Principal = Depends(require_roles("engineer", "project_manager", "field_user")),
    db: Session = Depends(get_db), lang: str = Depends(get_lang),
):
    """Record a human answer to an agent question, then re-run the analysis with it."""
    _require_case_scope(db, principal, case_id)
    row = db.get(CaseInput, payload.input_id)
    if row is None or row.case_id != case_id:
        raise HTTPException(404, "Question not found for this case")
    row.answer, row.status = payload.answer.strip(), "ANSWERED"
    row.answered_by, row.answered_at = principal.subject, utc_now()
    db.commit()
    if db.scalar(select(ExecutionReceipt).where(ExecutionReceipt.case_id == case_id)):
        return {"case_id": case_id, "reanalyzed": False, "reason": "analysis is frozen after execution"}
    from ..workflow import analyze_case  # imported here: workflow depends on this package
    try:
        result = await analyze_case(db, case_id)
    except LLMError as exc:
        raise HTTPException(502, str(exc))
    return localize({**result, "reanalyzed": True}, lang)


class FindingReview(BaseModel):
    verdict: Literal["CONFIRMED", "CORRECTED"]
    note: str = Field(default="", max_length=2000)


@router.post("/cases/{case_id}/findings/{agent_id}/review")
def review_finding(
    case_id: str, agent_id: str, payload: FindingReview,
    principal: Principal = Depends(require_roles("engineer", "project_manager", "hse_manager")),
    db: Session = Depends(get_db), lang: str = Depends(get_lang),
):
    """A person confirms or corrects one agent's finding on the latest run.

    The review is a new trace row; the finding and earlier records are never
    edited. Reviews feed the human-confirmed accuracy on the scorecards.
    """
    _require_case_scope(db, principal, case_id)
    if payload.verdict == "CORRECTED" and not payload.note.strip():
        raise HTTPException(422, "A correction needs a note saying what was wrong")
    latest = db.scalar(select(AgentTrace.run_id).where(AgentTrace.case_id == case_id, AgentTrace.kind == "team").order_by(AgentTrace.id.desc()))
    traces = list(db.scalars(select(AgentTrace).where(AgentTrace.run_id == latest, AgentTrace.kind == "specialist"))) if latest else []
    finding = _final_findings(traces).get(agent_id)
    if finding is None:
        raise HTTPException(404, "No finding from this agent on the latest run")
    db.add(AgentTrace(case_id=case_id, run_id=latest, kind="review", agent_id=agent_id, round=4, status=payload.verdict,
                      output={"note": payload.note.strip(), "reviewer": principal.subject,
                              "finding_status": (finding.output or {}).get("status"), "reviewed_at": utc_now().isoformat()}))
    db.commit()
    return localize({"case_id": case_id, "agent_id": agent_id, "run_id": latest, "verdict": payload.verdict}, lang)


@router.get("/agents/scorecards")
def agent_scorecards(principal: Principal = Depends(get_principal), db: Session = Depends(get_db), lang: str = Depends(get_lang)):
    stats = defaultdict(lambda: {"runs": 0, "supported": 0, "gap": 0, "needs_input": 0, "llm": 0, "duration": 0, "cases": set()})
    latest_runs = {}
    team_stmt = select(AgentTrace).join(Case, AgentTrace.case_id == Case.id).where(
        AgentTrace.kind == "team", *_case_scope(principal)
    ).order_by(AgentTrace.id)
    for trace in db.scalars(team_stmt):
        latest_runs[trace.case_id] = trace.run_id  # one (the latest) run per case
    for trace in db.scalars(select(AgentTrace).where(AgentTrace.kind == "specialist", AgentTrace.round == 1,
                                                      AgentTrace.run_id.in_(list(latest_runs.values()) or [""]))):
        s = stats[trace.agent_id]
        s["runs"] += 1
        s["supported" if trace.status == "SUPPORTED" else "needs_input" if trace.status == "NEEDS_INPUT" else "gap"] += 1
        s["llm"] += trace.method == "llm"
        s["duration"] += trace.duration_ms
        s["cases"].add(trace.case_id)
    reviewed = defaultdict(lambda: {"confirmed": 0, "corrected": 0})
    for (_, agent_id), review in _latest_reviews(db, list(latest_runs.values())).items():
        reviewed[agent_id]["confirmed" if review.status == "CONFIRMED" else "corrected"] += 1
    rejected = {row.case_id for row in db.scalars(
        select(Approval).join(Case, Approval.case_id == Case.id).where(
            Approval.status == "REJECTED", *_case_scope(principal)
        )
    )}
    cards = []
    for agent_id, card in CARDS.items():
        if agent_id in GOVERNANCE_AGENTS:
            continue
        s = stats.get(agent_id)
        runs = s["runs"] if s else 0
        r = reviewed.get(agent_id, {"confirmed": 0, "corrected": 0})
        n_reviewed = r["confirmed"] + r["corrected"]
        cards.append({
            "agent_id": agent_id, "name": card.name, "group": card.group, "runs": runs,
            "supported_rate": round(s["supported"] / runs, 3) if runs else None,
            "gap_rate": round(s["gap"] / runs, 3) if runs else None,
            "needs_input_rate": round(s["needs_input"] / runs, 3) if runs else None,
            "llm_share": round(s["llm"] / runs, 3) if runs else None,
            "avg_duration_ms": round(s["duration"] / runs) if runs else None,
            "rejected_cases": len(s["cases"] & rejected) if s else 0,
            "reviewed": n_reviewed, "corrected": r["corrected"],
            "human_accuracy": round(r["confirmed"] / n_reviewed, 3) if n_reviewed else None,
        })
    cards.sort(key=lambda c: -c["runs"])
    return localize(cards, lang)


@router.get("/agents/runs")
def agent_runs(limit: int = Query(default=20, ge=1, le=100), principal: Principal = Depends(get_principal), db: Session = Depends(get_db), lang: str = Depends(get_lang)):
    teams = list(db.scalars(
        select(AgentTrace).join(Case, AgentTrace.case_id == Case.id).where(
            AgentTrace.kind == "team", *_case_scope(principal)
        ).order_by(AgentTrace.id.desc()).limit(limit)
    ))
    verifiers = {t.run_id: t for t in db.scalars(select(AgentTrace).where(AgentTrace.kind == "verifier", AgentTrace.run_id.in_([t.run_id for t in teams])))}
    rows = []
    for trace in teams:
        case = db.get(Case, trace.case_id)
        verifier = verifiers.get(trace.run_id)
        rows.append({
            "run_id": trace.run_id, "case_id": trace.case_id, "title": case.title if case else None,
            "team": (trace.output or {}).get("team", []), "created_at": trace.created_at.isoformat(),
            "passed": (verifier.output or {}).get("passed") if verifier else None,
            "status": _run_status(verifier.output if verifier else None),
            "consistency_score": (verifier.output or {}).get("consistency_score") if verifier else None,
            "model_calls": (verifier.output or {}).get("model_calls") if verifier else None,
        })
    return localize(rows, lang)
