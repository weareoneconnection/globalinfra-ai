"""Corrective-action closure (整改闭环) domain rules.

Lifecycle of one ``RectificationTask``::

    PENDING_DISPATCH --approve--> DISPATCHED --AFTER photo--> EVIDENCE_SUBMITTED
    EVIDENCE_SUBMITTED --request re-inspection--> REINSPECTION_PENDING
    REINSPECTION_PENDING --engineer PASS--> REINSPECTION_PASSED --owner/supervisor accept--> CLOSED
    REINSPECTION_PENDING --engineer FAIL--> REWORK_REQUIRED --new AFTER photo--> EVIDENCE_SUBMITTED
    PENDING_DISPATCH --reject--> CANCELLED

Hard rules enforced here, not in the UI:

* Only a qualified person can move a task past re-inspection. Nothing in this
  module produces a PASS; the AI gap check is advisory and returns only
  ``GAPS_OPEN`` or ``NO_GAP_HINTS``, never a conformance verdict.
* A PASS with open gaps needs an explicit, recorded override reason.
* A PASS must reference a gap check computed over the *current* evidence set.
* The responsible engineer cannot re-inspect their own work; the inspector
  cannot accept it; the dispatch approver cannot be the task's creator.
* Overdue tasks escalate monotonically (never back down) and each escalation
  is written to the audit log.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .field_media import media_url
from .governed_execution import _audit_signature, _digest
from .models import (
    AuditEvent, RectificationEvidence, RectificationGapCheck,
    RectificationInspection, RectificationTask, utc_now,
)

STATUS_PENDING = "PENDING_DISPATCH"
STATUS_DISPATCHED = "DISPATCHED"
STATUS_EVIDENCE = "EVIDENCE_SUBMITTED"
STATUS_REINSPECTION = "REINSPECTION_PENDING"
STATUS_REWORK = "REWORK_REQUIRED"
STATUS_PASSED = "REINSPECTION_PASSED"
STATUS_CLOSED = "CLOSED"
STATUS_CANCELLED = "CANCELLED"
OPEN_STATUSES = {STATUS_PENDING, STATUS_DISPATCHED, STATUS_EVIDENCE, STATUS_REINSPECTION, STATUS_REWORK, STATUS_PASSED}

SOURCE_KINDS = {"NCR", "SIR", "SAFETY_NCR", "OTHER"}
DISPATCH_ROLES = {"project_manager", "hse_manager"}
ACCEPT_ROLES = ("project_manager", "hse_manager")
INSPECTOR_ROLES = {"engineer", "hse_manager"}
GAP_CHECK_ROLES = {"engineer", "project_manager", "hse_manager", "verifier"}

# (days overdue reached, escalation level, role notified)
ESCALATION_TIERS = ((0, 1, "project_manager"), (7, 2, "hse_manager"), (14, 3, "organization_admin"))
RECURRENCE_WINDOW = timedelta(days=365)
COVERAGE_THRESHOLD = 0.5
MAX_EVIDENCE_PER_TASK = 50
MAX_REQUIREMENTS = 10

AI_HINT_DISCLAIMER = {
    "zh": "AI 缺口提示，不是合格结论。复检与签字必须由具备资质的工程师完成。",
    "en": "AI gap hint, not a pass/fail conclusion. Re-inspection and sign-off must be done by a qualified engineer.",
}


class RectificationError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _fail(code: str, message: str, status_code: int = 409) -> None:
    raise RectificationError(code, message, status_code)


def _require_status(task: RectificationTask, allowed: set[str], code: str) -> None:
    if task.status not in allowed:
        _fail(code, f"Task is {task.status}; this step requires one of {sorted(allowed)}.")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _chain(task: RectificationTask, kind: str, fields: dict) -> tuple[str | None, str]:
    """Append a record to the task's digest chain and return (prev, digest)."""
    prev = task.chain_head
    digest = _digest({"kind": kind, "task_id": task.id, "prev": prev, **fields})
    task.chain_head = digest
    return prev, digest


def _audit(db: Session, task: RectificationTask, actor: str, action: str, detail: dict, now: datetime) -> None:
    db.add(AuditEvent(
        id=f"AUD-{uuid4().hex}",
        organization_id=task.organization_id,
        actor_id=actor,
        request_id=uuid4().hex,
        action=action,
        resource_type="rectification_task",
        resource_id=task.id,
        outcome="SUCCEEDED",
        detail=detail,
        occurred_at=now,
    ))


# ---------------------------------------------------------------- overdue / escalation

def is_overdue(task: RectificationTask, now: datetime) -> bool:
    return task.status in OPEN_STATUSES and now > task.due_at


def days_overdue(task: RectificationTask, now: datetime) -> int:
    if not is_overdue(task, now):
        return 0
    return (now - task.due_at).days


def escalation_for(days: int) -> tuple[int, str] | None:
    reached = None
    for threshold, level, role in ESCALATION_TIERS:
        if days >= threshold:
            reached = (level, role)
    return reached


def escalate_overdue(db: Session, tasks: list[RectificationTask], now: datetime) -> list[dict]:
    """Raise escalation levels for overdue tasks. Monotonic and audited."""
    changes: list[dict] = []
    for task in tasks:
        if not is_overdue(task, now):
            continue
        tier = escalation_for(days_overdue(task, now))
        if tier is None:
            continue
        level, role = tier
        if level <= task.escalation_level:
            continue
        previous = task.escalation_level
        task.escalation_level = level
        task.updated_at = now
        change = {"task_id": task.id, "from_level": previous, "to_level": level, "notify_role": role,
                  "days_overdue": days_overdue(task, now)}
        _audit(db, task, "system:escalation", "rectification.escalated", change, now)
        changes.append(change)
    return changes


# ---------------------------------------------------------------- evidence gap hints

_LATIN = re.compile(r"[a-z0-9]{3,}")
_CJK_RUN = re.compile(r"[一-鿿]+")


def _tokens(text: str) -> set[str]:
    lowered = (text or "").lower()
    tokens = set(_LATIN.findall(lowered))
    for run in _CJK_RUN.findall(lowered):
        tokens.update(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


def _gap(code: str, en: str, zh: str, **extra) -> dict:
    return {"code": code, "message_en": en, "message_zh": zh, **extra}


def evidence_rows(db: Session, task_id: str) -> list[RectificationEvidence]:
    return list(db.scalars(
        select(RectificationEvidence)
        .where(RectificationEvidence.task_id == task_id)
        .order_by(RectificationEvidence.submitted_at, RectificationEvidence.id)
    ))


def evidence_set_digest(rows: list[RectificationEvidence]) -> str:
    return _digest(sorted([row.id, row.phase, row.media_sha256, row.record_digest] for row in rows))


def compute_gaps(task: RectificationTask, rows: list[RectificationEvidence]) -> tuple[str, list[dict], list[dict]]:
    """Rule-based evidence comparison against the original requirement text.

    Returns (result, gaps, items). ``result`` is ``GAPS_OPEN`` or
    ``NO_GAP_HINTS``; neither value means pass or fail.
    """
    gaps: list[dict] = []
    before = [row for row in rows if row.phase == "BEFORE"]
    after = [row for row in rows if row.phase == "AFTER"]
    if not before:
        gaps.append(_gap("MISSING_BEFORE_PHOTO", "No before-photo is attached.", "未附整改前照片"))
    if not after:
        gaps.append(_gap("MISSING_AFTER_PHOTO", "No after-photo is attached.", "未附整改后照片"))
    before_hashes = {row.media_sha256 for row in before}
    for row in after:
        if row.media_sha256 in before_hashes:
            gaps.append(_gap("SAME_MEDIA_BEFORE_AND_AFTER", "The same photo is used as before and after evidence.",
                             "同一张照片同时作为整改前后证据", evidence_id=row.id))
        if row.latitude is None or row.longitude is None:
            gaps.append(_gap("MISSING_LOCATION", "After-photo has no location.", "整改后照片缺少位置", evidence_id=row.id))
        if row.captured_at is None:
            gaps.append(_gap("MISSING_CAPTURE_TIME", "After-photo has no capture time.", "整改后照片缺少拍摄时间", evidence_id=row.id))
        elif task.dispatch_decided_at and row.captured_at < task.dispatch_decided_at:
            gaps.append(_gap("CAPTURED_BEFORE_DISPATCH", "After-photo was captured before the task was dispatched.",
                             "整改后照片早于任务派发时间", evidence_id=row.id))
        if not (row.description or "").strip():
            gaps.append(_gap("MISSING_DESCRIPTION", "After-photo has no description.", "整改后照片缺少说明", evidence_id=row.id))

    after_tokens = _tokens(" ".join(row.description or "" for row in after))
    items: list[dict] = []
    for index, requirement in enumerate(task.requirement_items or []):
        needed = _tokens(requirement)
        coverage = len(needed & after_tokens) / len(needed) if needed else 0.0
        addressed = coverage >= COVERAGE_THRESHOLD
        items.append({"index": index, "requirement": requirement, "coverage": round(coverage, 2),
                      "addressed_in_descriptions": addressed})
        if after and not addressed:
            gaps.append(_gap("REQUIREMENT_NOT_ADDRESSED",
                             f"Requirement {index + 1} is not addressed in any after-photo description.",
                             f"整改要求第 {index + 1} 条未在整改后说明中体现", requirement_index=index))
    return ("GAPS_OPEN" if gaps else "NO_GAP_HINTS"), gaps, items


def run_gap_check(db: Session, task: RectificationTask, requested_by: str, now: datetime) -> RectificationGapCheck:
    db.flush()
    rows = evidence_rows(db, task.id)
    result, gaps, items = compute_gaps(task, rows)
    set_digest = evidence_set_digest(rows)
    check_id = f"RGC-{uuid4().hex[:24]}"
    prev, digest = _chain(task, "gap_check", {
        "id": check_id, "evidence_digest": set_digest, "result": result, "gaps": gaps,
        "items": items, "requested_by": requested_by,
    })
    check = RectificationGapCheck(
        id=check_id, task_id=task.id, evidence_digest=set_digest, result=result, gaps=gaps, items=items,
        requested_by=requested_by, created_at=now, prev_digest=prev, record_digest=digest,
    )
    db.add(check)
    return check


# ---------------------------------------------------------------- lifecycle transitions

def create_task(
    db: Session, *, task_id: str, organization_id: str, project_id: int | None, case_id: str,
    source_ref: str, source_kind: str, issue_key: str | None, requirement_items: list[str],
    responsible_subject: str, responsible_name: str, due_at: datetime, created_by: str, now: datetime,
) -> RectificationTask:
    if source_kind not in SOURCE_KINDS:
        _fail("UNSUPPORTED_SOURCE_KIND", "Unsupported source kind.", 422)
    if not requirement_items or len(requirement_items) > MAX_REQUIREMENTS:
        _fail("REQUIREMENTS_REQUIRED", f"Provide 1 to {MAX_REQUIREMENTS} requirement items.", 422)
    if due_at <= now:
        _fail("DUE_DATE_IN_PAST", "The due date must be after the task is created.", 422)
    recurrence_of = None
    if issue_key:
        prior = db.scalar(
            select(RectificationTask)
            .where(
                RectificationTask.organization_id == organization_id,
                RectificationTask.issue_key == issue_key,
                RectificationTask.status == STATUS_CLOSED,
                RectificationTask.closed_at >= now - RECURRENCE_WINDOW,
            )
            .order_by(RectificationTask.closed_at.desc())
            .limit(1)
        )
        recurrence_of = prior.id if prior else None
    task = RectificationTask(
        id=task_id, organization_id=organization_id, project_id=project_id, case_id=case_id,
        source_ref=source_ref, source_kind=source_kind, issue_key=issue_key,
        requirement_items=list(requirement_items), responsible_subject=responsible_subject,
        responsible_name=responsible_name, due_at=due_at, status=STATUS_PENDING, escalation_level=0,
        recurrence_of=recurrence_of, created_by=created_by, created_at=now, updated_at=now,
    )
    db.add(task)
    _audit(db, task, created_by, "rectification.created", {"source_ref": source_ref,
           "recurrence_of": recurrence_of}, now)
    return task


def decide_dispatch(db: Session, task: RectificationTask, *, subject: str, decision: str, now: datetime) -> None:
    """Human dispatch approval. Approve dispatches; reject cancels."""
    _require_status(task, {STATUS_PENDING}, "DISPATCH_NOT_PENDING")
    if subject == task.created_by:
        _fail("SEPARATION_OF_DUTIES_REQUIRED", "The task creator cannot approve its own dispatch.")
    digest = _digest({
        "task_id": task.id, "decision": decision, "decided_by": subject, "decided_at": now.isoformat(),
        "source_ref": task.source_ref, "responsible_subject": task.responsible_subject,
        "due_at": task.due_at.isoformat(), "requirement_items": task.requirement_items,
    })
    signature, key_id = _audit_signature(digest)
    task.dispatch_decided_by = subject
    task.dispatch_decided_at = now
    task.dispatch_digest = digest
    task.dispatch_signature = signature
    task.dispatch_key_id = key_id
    task.status = STATUS_DISPATCHED if decision == "APPROVED" else STATUS_CANCELLED
    task.updated_at = now
    _audit(db, task, subject, "rectification.dispatch_decided", {"decision": decision, "digest": digest}, now)


def add_evidence(
    db: Session, task: RectificationTask, *, phase: str, media, storage_ref: str,
    captured_at: datetime | None, latitude: float | None, longitude: float | None,
    description: str, submitted_by: str, now: datetime,
) -> RectificationEvidence:
    _require_status(task, {STATUS_DISPATCHED, STATUS_EVIDENCE, STATUS_REWORK}, "EVIDENCE_NOT_ACCEPTED")
    count = db.scalar(select(func.count()).select_from(RectificationEvidence).where(
        RectificationEvidence.task_id == task.id)) or 0
    if count >= MAX_EVIDENCE_PER_TASK:
        _fail("EVIDENCE_LIMIT", f"A task accepts at most {MAX_EVIDENCE_PER_TASK} evidence items.", 422)
    fields = {
        "phase": phase, "media_sha256": media.sha256, "storage_ref": storage_ref, "size": media.size,
        "captured_at": _iso(captured_at), "latitude": latitude, "longitude": longitude,
        "description": description, "submitted_by": submitted_by, "submitted_at": now.isoformat(),
    }
    prev, digest = _chain(task, "evidence", fields)
    row = RectificationEvidence(
        id=f"REV-{uuid4().hex[:24]}", task_id=task.id, phase=phase, media_sha256=media.sha256,
        storage_ref=storage_ref, media_type=media.media_type, size=media.size, captured_at=captured_at,
        latitude=latitude, longitude=longitude, description=description, submitted_by=submitted_by,
        submitted_at=now, prev_digest=prev, record_digest=digest,
    )
    db.add(row)
    if phase == "AFTER" and task.status in {STATUS_DISPATCHED, STATUS_REWORK}:
        task.status = STATUS_EVIDENCE
    task.updated_at = now
    return row


def request_reinspection(db: Session, task: RectificationTask, *, subject: str, now: datetime) -> RectificationGapCheck:
    _require_status(task, {STATUS_EVIDENCE}, "REINSPECTION_NOT_READY")
    if not any(row.phase == "AFTER" for row in evidence_rows(db, task.id)):
        _fail("AFTER_EVIDENCE_REQUIRED", "Re-inspection needs at least one after-photo.", 422)
    task.status = STATUS_REINSPECTION
    task.updated_at = now
    check = run_gap_check(db, task, subject, now)
    _audit(db, task, subject, "rectification.reinspection_requested", {"gap_check_id": check.id,
           "result": check.result}, now)
    return check


def record_inspection(
    db: Session, task: RectificationTask, *, subject: str, outcome: str, qualification_ref: str,
    comments: str, gap_check_id: str, gap_override_reason: str | None, now: datetime,
) -> RectificationInspection:
    _require_status(task, {STATUS_REINSPECTION}, "REINSPECTION_NOT_PENDING")
    if outcome not in {"PASS", "FAIL"}:
        _fail("UNSUPPORTED_OUTCOME", "Outcome must be PASS or FAIL.", 422)
    if subject == task.responsible_subject:
        _fail("SEPARATION_OF_DUTIES_REQUIRED", "The responsible engineer cannot re-inspect their own corrective action.", 403)
    check = db.get(RectificationGapCheck, gap_check_id)
    if check is None or check.task_id != task.id:
        _fail("GAP_CHECK_NOT_FOUND", "Gap check does not belong to this task.", 422)
    if check.evidence_digest != evidence_set_digest(evidence_rows(db, task.id)):
        _fail("GAP_CHECK_STALE", "Evidence changed after this gap hint was produced; run a new gap check.")
    override = (gap_override_reason or "").strip() or None
    if outcome == "PASS":
        if check.result == "GAPS_OPEN" and not override:
            _fail("OPEN_GAPS_REQUIRE_OVERRIDE",
                  "Open evidence gaps never pass automatically; the qualified engineer must record an override reason.")
        task.status = STATUS_PASSED
    else:
        task.status = STATUS_REWORK
    task.updated_at = now
    fields = {
        "id": f"RIN-{uuid4().hex[:24]}", "outcome": outcome, "inspector_subject": subject,
        "qualification_ref": qualification_ref, "comments": comments, "gap_check_id": gap_check_id,
        "gap_override_reason": override, "evidence_digest": check.evidence_digest, "created_at": now.isoformat(),
    }
    prev, digest = _chain(task, "inspection", fields)
    inspection = RectificationInspection(
        id=fields["id"], task_id=task.id, outcome=outcome, inspector_subject=subject,
        qualification_ref=qualification_ref, comments=comments, gap_check_id=gap_check_id,
        gap_override_reason=override, evidence_digest=check.evidence_digest, created_at=now,
        prev_digest=prev, record_digest=digest,
    )
    db.add(inspection)
    _audit(db, task, subject, "rectification.inspected", {"outcome": outcome, "gap_check_id": gap_check_id,
           "override": bool(override)}, now)
    return inspection


def accept_closure(
    db: Session, task: RectificationTask, *, subject: str, roles: set[str], comments: str, now: datetime,
) -> None:
    _require_status(task, {STATUS_PASSED}, "ACCEPTANCE_REQUIRES_PASSED_REINSPECTION")
    passing = db.scalar(
        select(RectificationInspection)
        .where(RectificationInspection.task_id == task.id, RectificationInspection.outcome == "PASS")
        .order_by(RectificationInspection.created_at.desc())
        .limit(1)
    )
    if passing is None:
        _fail("PASSING_INSPECTION_REQUIRED", "No passing re-inspection is recorded for this task.")
    if subject in {passing.inspector_subject, task.responsible_subject}:
        _fail("SEPARATION_OF_DUTIES_REQUIRED",
              "The inspector and the responsible engineer cannot accept their own corrective action.", 403)
    role = next((candidate for candidate in ACCEPT_ROLES if candidate in roles), None)
    if role is None:
        _fail("ACCEPTANCE_ROLE_REQUIRED", "Acceptance requires the project manager or HSE manager role.", 403)
    prev, digest = _chain(task, "closure", {
        "inspection_id": passing.id, "inspection_digest": passing.record_digest, "accepted_by": subject,
        "accepted_role": role, "comments": comments, "accepted_at": now.isoformat(),
    })
    signature, key_id = _audit_signature(digest)
    task.status = STATUS_CLOSED
    task.accepted_by = subject
    task.accepted_role = role
    task.accepted_at = now
    task.closed_at = now
    task.closure_digest = digest
    task.closure_signature = signature
    task.closure_key_id = key_id
    task.updated_at = now
    _audit(db, task, subject, "rectification.closed", {"closure_digest": digest, "inspection_id": passing.id}, now)


# ---------------------------------------------------------------- read models

def summarize(tasks: list[RectificationTask], now: datetime) -> dict:
    counted = [task for task in tasks if task.status != STATUS_CANCELLED]
    total = len(counted)
    closed = [task for task in counted if task.status == STATUS_CLOSED]
    overdue_open = [task for task in counted if is_overdue(task, now)]
    late_closed = [task for task in closed if task.closed_at and task.closed_at > task.due_at]
    recurrence_targets = {task.recurrence_of for task in counted if task.recurrence_of}
    recurrences = [task for task in counted if task.recurrence_of]
    recurred_closed = [task for task in closed if task.id in recurrence_targets]

    def rate(numerator: int, denominator: int) -> float | None:
        return round(numerator / denominator, 4) if denominator else None

    return {
        "total": total,
        "by_status": dict(Counter(task.status for task in counted)),
        "closed": len(closed),
        "closure_rate": rate(len(closed), total),
        "overdue_open": len(overdue_open),
        "late_closed": len(late_closed),
        "overdue_rate": rate(len(overdue_open) + len(late_closed), total),
        "recurrences_created": len(recurrences),
        "recurrence_rate": rate(len(recurred_closed), len(closed)),
        "definitions": {
            "closure_rate": "closed / total (cancelled excluded)",
            "overdue_rate": "(open and past due + closed after due date) / total",
            "recurrence_rate": "closed tasks later followed by a recurrence of the same issue_key within 365 days / closed",
        },
    }


def task_payload(db: Session, task: RectificationTask, now: datetime, *, detail: bool = False) -> dict:
    payload = {
        "id": task.id,
        "organization_id": task.organization_id,
        "project_id": task.project_id,
        "case_id": task.case_id,
        "source_ref": task.source_ref,
        "source_kind": task.source_kind,
        "issue_key": task.issue_key,
        "requirement_items": list(task.requirement_items or []),
        "responsible_subject": task.responsible_subject,
        "responsible_name": task.responsible_name,
        "due_at": task.due_at.isoformat(),
        "status": task.status,
        "overdue": is_overdue(task, now),
        "days_overdue": days_overdue(task, now),
        "escalation_level": task.escalation_level,
        "recurrence_of": task.recurrence_of,
        "created_by": task.created_by,
        "created_at": task.created_at.isoformat(),
        "dispatch": {"decided_by": task.dispatch_decided_by, "decided_at": _iso(task.dispatch_decided_at),
                     "digest": task.dispatch_digest, "signature": task.dispatch_signature,
                     "key_id": task.dispatch_key_id},
        "closure": {"accepted_by": task.accepted_by, "accepted_role": task.accepted_role,
                    "accepted_at": _iso(task.accepted_at), "closed_at": _iso(task.closed_at),
                    "digest": task.closure_digest, "signature": task.closure_signature,
                    "key_id": task.closure_key_id},
        "chain_head": task.chain_head,
    }
    if not detail:
        return payload
    rows = evidence_rows(db, task.id)
    inspections = list(db.scalars(
        select(RectificationInspection).where(RectificationInspection.task_id == task.id)
        .order_by(RectificationInspection.created_at)))
    checks = list(db.scalars(
        select(RectificationGapCheck).where(RectificationGapCheck.task_id == task.id)
        .order_by(RectificationGapCheck.created_at)))
    latest = checks[-1] if checks else None
    payload["evidence"] = [{
        "id": row.id, "phase": row.phase, "media_sha256": row.media_sha256, "storage_ref": row.storage_ref,
        "media_type": row.media_type, "media_url": media_url(row.storage_ref), "size": row.size,
        "captured_at": _iso(row.captured_at), "latitude": row.latitude, "longitude": row.longitude,
        "description": row.description, "submitted_by": row.submitted_by,
        "submitted_at": row.submitted_at.isoformat(), "prev_digest": row.prev_digest,
        "record_digest": row.record_digest,
    } for row in rows]
    payload["inspections"] = [{
        "id": row.id, "outcome": row.outcome, "inspector_subject": row.inspector_subject,
        "qualification_ref": row.qualification_ref, "comments": row.comments,
        "gap_check_id": row.gap_check_id, "gap_override_reason": row.gap_override_reason,
        "evidence_digest": row.evidence_digest, "created_at": row.created_at.isoformat(),
        "prev_digest": row.prev_digest, "record_digest": row.record_digest,
    } for row in inspections]
    payload["gap_checks"] = [gap_check_payload(row) for row in checks]
    payload["latest_gap_check"] = gap_check_payload(latest) if latest else None
    payload["evidence_set_digest"] = evidence_set_digest(rows)
    payload["ai_disclaimer"] = AI_HINT_DISCLAIMER
    return payload


def gap_check_payload(check: RectificationGapCheck) -> dict:
    return {
        "id": check.id, "evidence_digest": check.evidence_digest, "result": check.result,
        "gaps": check.gaps, "items": check.items, "requested_by": check.requested_by,
        "created_at": check.created_at.isoformat(), "prev_digest": check.prev_digest,
        "record_digest": check.record_digest, "advisory": True, "disclaimer": AI_HINT_DISCLAIMER,
    }
