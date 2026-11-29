"""HTTP surface for the corrective-action closure loop (整改闭环).

Every mutation is authorised by role and by project scope, and returns the
persisted record with its ID and digest. The AI gap endpoints return advisory
hints only (``ai_disclaimer``); the PASS/FAIL decision and the closure signature
are human steps recorded by the inspection and acceptance endpoints.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .database import get_db
from .field_media import verify_attachment
from .models import Case, FieldMedia, RectificationTask, utc_now
from .rectification import (
    AI_HINT_DISCLAIMER, MAX_REQUIREMENTS, RectificationError, accept_closure, add_evidence,
    decide_dispatch, create_task, escalate_overdue, gap_check_payload, record_inspection,
    request_reinspection, run_gap_check, summarize, task_payload,
)
from .security import Principal, get_principal, require_roles

router = APIRouter(prefix="/rectification", tags=["rectification"])

SHA256_PATTERN = r"^[0-9a-f]{64}$"


class TaskCreate(BaseModel):
    case_id: str = Field(min_length=1, max_length=64)
    source_ref: str = Field(min_length=1, max_length=120)
    source_kind: Literal["NCR", "SIR", "SAFETY_NCR", "OTHER"] = "NCR"
    issue_key: str | None = Field(default=None, max_length=160)
    requirement_items: list[str] = Field(min_length=1, max_length=MAX_REQUIREMENTS)
    responsible_subject: str = Field(min_length=1, max_length=255)
    responsible_name: str = Field(min_length=1, max_length=160)
    due_at: datetime


class DispatchDecision(BaseModel):
    decision: Literal["APPROVED", "REJECTED"]


class EvidenceCreate(BaseModel):
    phase: Literal["BEFORE", "AFTER"]
    media_sha256: str = Field(pattern=SHA256_PATTERN)
    storage_ref: str = Field(min_length=1, max_length=255)
    captured_at: datetime | None = None
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    description: str = Field(default="", max_length=2000)


class InspectionCreate(BaseModel):
    outcome: Literal["PASS", "FAIL"]
    qualification_ref: str = Field(min_length=3, max_length=160)
    comments: str = Field(default="", max_length=2000)
    gap_check_id: str = Field(min_length=1, max_length=96)
    gap_override_reason: str | None = Field(default=None, max_length=500)


class AcceptanceCreate(BaseModel):
    comments: str = Field(default="", max_length=2000)


def _naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _error(exc: RectificationError) -> HTTPException:
    return HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message})


def _visible(principal: Principal, task: RectificationTask) -> bool:
    if task.organization_id != principal.organization_id:
        return False
    if task.project_id is None:
        return principal.has_org_wide_project_access()
    return principal.can_access_project(task.project_id)


def _task_or_404(db: Session, task_id: str, principal: Principal) -> RectificationTask:
    task = db.get(RectificationTask, task_id)
    if task is None or not _visible(principal, task):
        # Same response for missing and out-of-scope tasks: no tenant enumeration.
        raise HTTPException(404, "Rectification task not found")
    return task


def _escalate_org(db: Session, organization_id: str) -> None:
    tasks = list(db.scalars(select(RectificationTask).where(RectificationTask.organization_id == organization_id)))
    if escalate_overdue(db, tasks, utc_now()):
        db.commit()


def _is_responsible_or_pm(principal: Principal, task: RectificationTask) -> bool:
    return task.responsible_subject == principal.subject or "project_manager" in principal.roles


@router.get("/tasks")
def list_tasks(
    status: str | None = None,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
):
    now = utc_now()
    _escalate_org(db, principal.organization_id)
    tasks = [task for task in db.scalars(
        select(RectificationTask).order_by(RectificationTask.created_at.desc())) if _visible(principal, task)]
    if status:
        tasks = [task for task in tasks if task.status == status]
    return {"tasks": [task_payload(db, task, now) for task in tasks], "ai_disclaimer": AI_HINT_DISCLAIMER}


@router.get("/stats")
def stats(principal: Principal = Depends(get_principal), db: Session = Depends(get_db)):
    now = utc_now()
    _escalate_org(db, principal.organization_id)
    visible = [task for task in db.scalars(select(RectificationTask).where(
        RectificationTask.organization_id == principal.organization_id)) if _visible(principal, task)]
    return {**summarize(visible, now), "as_of": now.isoformat()}


@router.get("/tasks/{task_id}")
def get_task(task_id: str, principal: Principal = Depends(get_principal), db: Session = Depends(get_db)):
    task = _task_or_404(db, task_id, principal)
    return task_payload(db, task, utc_now(), detail=True)


@router.post("/tasks", status_code=201)
def create(
    payload: TaskCreate,
    principal: Principal = Depends(require_roles("project_manager", "engineer", "hse_manager")),
    db: Session = Depends(get_db),
):
    case = db.get(Case, payload.case_id)
    if case is None or case.organization_id != principal.organization_id:
        raise HTTPException(404, "Case not found")
    if case.project_id is not None:
        if not principal.can_access_project(case.project_id):
            raise HTTPException(404, "Case not found")
    elif not principal.has_org_wide_project_access():
        raise HTTPException(404, "Case not found")
    now = utc_now()
    try:
        task = create_task(
            db, task_id=f"RT-{uuid4().hex[:20]}", organization_id=case.organization_id,
            project_id=case.project_id, case_id=case.id, source_ref=payload.source_ref,
            source_kind=payload.source_kind, issue_key=payload.issue_key,
            requirement_items=[item.strip() for item in payload.requirement_items if item.strip()],
            responsible_subject=payload.responsible_subject, responsible_name=payload.responsible_name,
            due_at=_naive_utc(payload.due_at), created_by=principal.subject, now=now,
        )
    except RectificationError as exc:
        raise _error(exc) from exc
    db.commit()
    return task_payload(db, task, now, detail=True)


@router.post("/tasks/{task_id}/dispatch-decision")
def dispatch(
    task_id: str,
    payload: DispatchDecision,
    principal: Principal = Depends(require_roles("project_manager", "hse_manager")),
    db: Session = Depends(get_db),
):
    task = _task_or_404(db, task_id, principal)
    now = utc_now()
    try:
        decide_dispatch(db, task, subject=principal.subject, decision=payload.decision, now=now)
    except RectificationError as exc:
        raise _error(exc) from exc
    db.commit()
    return task_payload(db, task, now, detail=True)


@router.post("/tasks/{task_id}/evidence", status_code=201)
def submit_evidence(
    task_id: str,
    payload: EvidenceCreate,
    principal: Principal = Depends(require_roles("field_user", "engineer", "project_manager")),
    db: Session = Depends(get_db),
):
    task = _task_or_404(db, task_id, principal)
    if not _is_responsible_or_pm(principal, task):
        raise HTTPException(403, "Only the responsible engineer or a project manager can submit evidence")
    if task.project_id is None:
        raise HTTPException(422, "Evidence requires a project-scoped task")
    sha = payload.media_sha256.lower()
    # Binds the photo to this organisation and project, and checks the storage reference.
    verify_attachment(db, task.organization_id, task.project_id, sha, payload.storage_ref)
    media = db.get(FieldMedia, sha)
    now = utc_now()
    try:
        row = add_evidence(
            db, task, phase=payload.phase, media=media, storage_ref=payload.storage_ref,
            captured_at=_naive_utc(payload.captured_at), latitude=payload.latitude,
            longitude=payload.longitude, description=payload.description.strip(),
            submitted_by=principal.subject, now=now,
        )
    except RectificationError as exc:
        raise _error(exc) from exc
    db.commit()
    return {"evidence_id": row.id, "record_digest": row.record_digest, "task": task_payload(db, task, now, detail=True)}


@router.post("/tasks/{task_id}/gap-check", status_code=201)
def gap_check(
    task_id: str,
    principal: Principal = Depends(require_roles("engineer", "project_manager", "hse_manager", "verifier")),
    db: Session = Depends(get_db),
):
    task = _task_or_404(db, task_id, principal)
    check = run_gap_check(db, task, principal.subject, utc_now())
    db.commit()
    return gap_check_payload(check)


@router.post("/tasks/{task_id}/request-reinspection", status_code=201)
def reinspection(
    task_id: str,
    principal: Principal = Depends(require_roles("engineer", "project_manager")),
    db: Session = Depends(get_db),
):
    task = _task_or_404(db, task_id, principal)
    if not _is_responsible_or_pm(principal, task):
        raise HTTPException(403, "Only the responsible engineer or a project manager can request re-inspection")
    try:
        check = request_reinspection(db, task, subject=principal.subject, now=utc_now())
    except RectificationError as exc:
        raise _error(exc) from exc
    db.commit()
    return {"latest_gap_check": gap_check_payload(check), "task": task_payload(db, task, utc_now(), detail=True)}


@router.post("/tasks/{task_id}/inspections", status_code=201)
def inspect(
    task_id: str,
    payload: InspectionCreate,
    principal: Principal = Depends(require_roles("engineer", "hse_manager")),
    db: Session = Depends(get_db),
):
    task = _task_or_404(db, task_id, principal)
    if payload.outcome == "FAIL" and len(payload.comments.strip()) < 3:
        raise HTTPException(422, "A FAIL re-inspection needs a comment explaining what remains open")
    now = utc_now()
    try:
        inspection = record_inspection(
            db, task, subject=principal.subject, outcome=payload.outcome,
            qualification_ref=payload.qualification_ref.strip(), comments=payload.comments.strip(),
            gap_check_id=payload.gap_check_id, gap_override_reason=payload.gap_override_reason, now=now,
        )
    except RectificationError as exc:
        raise _error(exc) from exc
    db.commit()
    return {"inspection_id": inspection.id, "record_digest": inspection.record_digest,
            "task": task_payload(db, task, now, detail=True)}


@router.post("/tasks/{task_id}/accept")
def accept(
    task_id: str,
    payload: AcceptanceCreate,
    principal: Principal = Depends(require_roles("project_manager", "hse_manager")),
    db: Session = Depends(get_db),
):
    task = _task_or_404(db, task_id, principal)
    now = utc_now()
    try:
        accept_closure(db, task, subject=principal.subject, roles=set(principal.roles),
                       comments=payload.comments.strip(), now=now)
    except RectificationError as exc:
        raise _error(exc) from exc
    db.commit()
    return task_payload(db, task, now, detail=True)


@router.post("/escalate")
def escalate(
    principal: Principal = Depends(require_roles("project_manager", "hse_manager", "organization_admin")),
    db: Session = Depends(get_db),
):
    """Scheduler hook: escalate every overdue task in the caller's organisation."""
    tasks = list(db.scalars(select(RectificationTask).where(
        RectificationTask.organization_id == principal.organization_id)))
    changes = escalate_overdue(db, tasks, utc_now())
    db.commit()
    return {"escalated": changes, "count": len(changes)}
