"""Corrective-action closure (整改闭环): state machine, AI gap hints, human gates,
separation of duties, overdue escalation and recurrence.

All people and photos here are SYNTHETIC. Subjects are ``synthetic:*`` and the
photos are generated JPEG-signature bytes, never real project material.
"""
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.database import SessionLocal
from app.governed_execution import _audit_signature
from app.main import app
from app.models import RectificationEvidence, RectificationTask, utc_now
from app.rectification import (
    AI_HINT_DISCLAIMER, compute_gaps, escalation_for, evidence_set_digest,
)
from app.security import Principal, get_principal

ORG = "globalinfra-demo"
CASE_ID = "CASE-2026-0182"  # seeded demo case on project 1 (SYNTHETIC seed data)
PM = Principal("synthetic:pm-a", ORG, frozenset({"project_manager"}), frozenset({1}))
ENGINEER = Principal("synthetic:engineer-a", ORG, frozenset({"engineer"}), frozenset({1}))
INSPECTOR = Principal("synthetic:inspector-b", ORG, frozenset({"engineer"}), frozenset({1}))
HSE = Principal("synthetic:hse-c", ORG, frozenset({"hse_manager"}), frozenset({1}))
OUTSIDER = Principal("synthetic:engineer-other-project", ORG, frozenset({"engineer"}), frozenset({2}))
REQUIREMENTS = [
    "Restore concrete cover at pier cap P47 to specification",
    "Remove defective concrete and reinstate rebar protection",
]
QUALIFICATION = "QUAL-SYNTHETIC-001"


@contextmanager
def acting_as(principal: Principal):
    app.dependency_overrides[get_principal] = lambda: principal
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_principal, None)


def _jpeg(tag: str) -> bytes:
    return b"\xff\xd8\xff\xe0" + b"\x00" * 16 + f"synthetic:{tag}:{uuid4().hex}".encode()


def _upload(client, tag: str) -> dict:
    with acting_as(ENGINEER):
        response = client.post("/field/media", data={"project_id": "1"},
                               files={"file": (f"{tag}.jpg", _jpeg(tag), "image/jpeg")})
    assert response.status_code == 201, response.text
    return response.json()


def _create_task(client, *, issue_key=None, due_days=14, requirements=None):
    due = (datetime.now(UTC) + timedelta(days=due_days)).isoformat()
    with acting_as(PM):
        response = client.post("/rectification/tasks", json={
            "case_id": CASE_ID, "source_ref": f"NCR-SYNTHETIC-{uuid4().hex[:6]}", "source_kind": "NCR",
            "issue_key": issue_key, "requirement_items": requirements or REQUIREMENTS,
            "responsible_subject": ENGINEER.subject, "responsible_name": "Synthetic Engineer A",
            "due_at": due,
        })
    assert response.status_code == 201, response.text
    return response.json()


def _approve(client, task_id, decision="APPROVED"):
    with acting_as(HSE):
        response = client.post(f"/rectification/tasks/{task_id}/dispatch-decision", json={"decision": decision})
    assert response.status_code == 200, response.text
    return response.json()


def _submit(client, task_id, phase, media, *, description, lat=1.29, lng=103.85, captured=None, principal=ENGINEER):
    captured = captured or datetime.now(UTC).isoformat()
    body = {"phase": phase, "media_sha256": media["sha256"], "storage_ref": media["storage_ref"],
            "captured_at": captured, "latitude": lat, "longitude": lng, "description": description}
    with acting_as(principal):
        return client.post(f"/rectification/tasks/{task_id}/evidence", json=body)


GOOD_AFTER = ("Restore concrete cover at pier cap P47 to specification and remove defective "
              "concrete; reinstate rebar protection. Measured cover 42 mm.")


def _drive_to_reinspection(client, task_id, *, after_description=GOOD_AFTER):
    before = _upload(client, "before")
    after = _upload(client, "after")
    assert _submit(client, task_id, "BEFORE", before, description="Defective concrete at pier cap P47.").status_code == 201
    assert _submit(client, task_id, "AFTER", after, description=after_description).status_code == 201
    with acting_as(ENGINEER):
        response = client.post(f"/rectification/tasks/{task_id}/request-reinspection")
    assert response.status_code == 201, response.text
    return response.json()["latest_gap_check"]


def _inspect(client, task_id, gap_check_id, outcome="PASS", *, override=None, comments="Re-checked on site."):
    with acting_as(INSPECTOR):
        return client.post(f"/rectification/tasks/{task_id}/inspections", json={
            "outcome": outcome, "qualification_ref": QUALIFICATION, "comments": comments,
            "gap_check_id": gap_check_id, "gap_override_reason": override})


def _accept(client, task_id, principal=PM):
    with acting_as(principal):
        return client.post(f"/rectification/tasks/{task_id}/accept", json={"comments": "Accepted (synthetic)."})


def _status(client, task_id):
    with acting_as(PM):
        return client.get(f"/rectification/tasks/{task_id}").json()["status"]


def test_full_loop_closes_only_after_human_reinspection_and_acceptance(client):
    task = _create_task(client)
    assert task["status"] == "PENDING_DISPATCH" and task["escalation_level"] == 0
    dispatched = _approve(client, task["id"])
    assert dispatched["status"] == "DISPATCHED"
    assert dispatched["dispatch"]["signature"] and dispatched["dispatch"]["decided_by"] == HSE.subject

    gap = _drive_to_reinspection(client, task["id"])
    assert gap["result"] == "NO_GAP_HINTS" and gap["advisory"] is True
    assert gap["disclaimer"] == AI_HINT_DISCLAIMER
    assert _status(client, task["id"]) == "REINSPECTION_PENDING"

    # Closure is impossible before a human passes re-inspection.
    early = _accept(client, task["id"])
    assert early.status_code == 409 and early.json()["detail"]["code"] == "ACCEPTANCE_REQUIRES_PASSED_REINSPECTION"

    passed = _inspect(client, task["id"], gap["id"])
    assert passed.status_code == 201, passed.text
    assert passed.json()["task"]["status"] == "REINSPECTION_PASSED"

    closed = _accept(client, task["id"])
    assert closed.status_code == 200, closed.text
    body = closed.json()
    assert body["status"] == "CLOSED" and body["closure"]["accepted_role"] == "project_manager"
    assert body["closure"]["digest"] and body["closure"]["signature"]
    assert body["closure"]["accepted_by"] == PM.subject


def test_ai_gap_hints_never_auto_pass_and_need_explicit_override(client):
    task = _create_task(client)
    _approve(client, task["id"])
    before = _upload(client, "gap-before")
    after = _upload(client, "gap-after")
    _submit(client, task["id"], "BEFORE", before, description="Defective concrete.")
    # After-photo with no location and no description: structural gaps.
    _submit(client, task["id"], "AFTER", after, description="", lat=None, lng=None)
    with acting_as(ENGINEER):
        gap = client.post(f"/rectification/tasks/{task['id']}/request-reinspection").json()["latest_gap_check"]
    codes = {item["code"] for item in gap["gaps"]}
    assert gap["result"] == "GAPS_OPEN"
    assert {"MISSING_LOCATION", "MISSING_DESCRIPTION", "REQUIREMENT_NOT_ADDRESSED"} <= codes

    blocked = _inspect(client, task["id"], gap["id"])
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "OPEN_GAPS_REQUIRE_OVERRIDE"
    assert _status(client, task["id"]) == "REINSPECTION_PENDING"

    overridden = _inspect(client, task["id"], gap["id"], override="Gaps are documentation only; verified on site.")
    assert overridden.status_code == 201
    assert overridden.json()["task"]["status"] == "REINSPECTION_PASSED"
    recorded = overridden.json()["task"]["inspections"][-1]
    assert recorded["gap_override_reason"].startswith("Gaps are documentation")


def test_pass_requires_a_gap_check_over_the_current_evidence_set(client):
    task = _create_task(client)
    _approve(client, task["id"])
    early_gap = None
    with acting_as(ENGINEER):
        early_gap = client.post(f"/rectification/tasks/{task['id']}/gap-check").json()
    assert early_gap["result"] == "GAPS_OPEN"  # no evidence yet
    gap = _drive_to_reinspection(client, task["id"])
    assert gap["id"] != early_gap["id"]
    # An evidence set changed after the earlier hint: the old gap check is stale.
    stale = _inspect(client, task["id"], early_gap["id"], override="stale attempt")
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "GAP_CHECK_STALE"


def test_fail_sends_task_to_rework_and_a_new_after_photo_resubmits(client):
    task = _create_task(client)
    _approve(client, task["id"])
    gap = _drive_to_reinspection(client, task["id"])
    failed = _inspect(client, task["id"], gap["id"], outcome="FAIL", comments="Cover still 30 mm at P47.")
    assert failed.status_code == 201 and failed.json()["task"]["status"] == "REWORK_REQUIRED"
    assert _accept(client, task["id"]).status_code == 409
    rework = _upload(client, "rework-after")
    assert _submit(client, task["id"], "AFTER", rework, description=GOOD_AFTER).status_code == 201
    assert _status(client, task["id"]) == "EVIDENCE_SUBMITTED"


def test_separation_of_duties_on_dispatch_inspection_and_acceptance(client):
    task = _create_task(client)
    with acting_as(PM):
        self_approved = client.post(f"/rectification/tasks/{task['id']}/dispatch-decision",
                                    json={"decision": "APPROVED"})
    assert self_approved.status_code == 409
    assert self_approved.json()["detail"]["code"] == "SEPARATION_OF_DUTIES_REQUIRED"
    assert _status(client, task["id"]) == "PENDING_DISPATCH"

    _approve(client, task["id"])
    gap = _drive_to_reinspection(client, task["id"])
    with acting_as(ENGINEER):
        self_inspect = client.post(f"/rectification/tasks/{task['id']}/inspections", json={
            "outcome": "PASS", "qualification_ref": QUALIFICATION, "comments": "",
            "gap_check_id": gap["id"]})
    assert self_inspect.status_code == 403

    assert _inspect(client, task["id"], gap["id"]).status_code == 201
    inspector_accepts = _accept(client, task["id"], principal=INSPECTOR)
    assert inspector_accepts.status_code == 403
    assert _accept(client, task["id"], principal=HSE).status_code == 200


def test_rejected_dispatch_cancels_and_blocks_evidence(client):
    task = _create_task(client)
    cancelled = _approve(client, task["id"], decision="REJECTED")
    assert cancelled["status"] == "CANCELLED"
    upload = _upload(client, "cancelled")
    response = _submit(client, task["id"], "AFTER", upload, description="late")
    assert response.status_code == 409 and response.json()["detail"]["code"] == "EVIDENCE_NOT_ACCEPTED"


def test_evidence_must_reference_uploaded_media_and_stay_in_scope(client):
    task = _create_task(client)
    _approve(client, task["id"])
    fake = {"sha256": "c" * 64, "storage_ref": f"media://sha256/{'c' * 64}"}
    assert _submit(client, task["id"], "AFTER", fake, description="x").status_code == 422
    real = _upload(client, "scope")
    with acting_as(OUTSIDER):
        assert client.get(f"/rectification/tasks/{task['id']}").status_code == 404
        assert client.post(f"/rectification/tasks/{task['id']}/evidence", json={
            "phase": "AFTER", "media_sha256": real["sha256"], "storage_ref": real["storage_ref"],
            "description": "x"}).status_code == 404


def test_evidence_chain_links_each_record_to_its_predecessor(client):
    task = _create_task(client)
    _approve(client, task["id"])
    _drive_to_reinspection(client, task["id"])
    with acting_as(PM):
        detail = client.get(f"/rectification/tasks/{task['id']}").json()
    records = detail["evidence"]
    assert len(records) == 2
    assert records[0]["prev_digest"] is None
    assert records[1]["prev_digest"] == records[0]["record_digest"]
    assert all(record["media_sha256"] and record["submitted_by"] == ENGINEER.subject for record in records)
    assert detail["evidence_set_digest"]
    assert detail["ai_disclaimer"] == AI_HINT_DISCLAIMER


def test_overdue_tasks_escalate_monotonically_and_are_counted(client):
    task = _create_task(client)
    _approve(client, task["id"])
    with SessionLocal() as db:
        row = db.get(RectificationTask, task["id"])
        row.due_at = utc_now() - timedelta(days=8)
        db.commit()
    with acting_as(PM):
        listed = client.get("/rectification/tasks").json()["tasks"]
    row_view = next(item for item in listed if item["id"] == task["id"])
    assert row_view["overdue"] is True and row_view["escalation_level"] == 2
    assert row_view["days_overdue"] >= 8

    with SessionLocal() as db:
        row = db.get(RectificationTask, task["id"])
        row.due_at = utc_now() + timedelta(days=30)  # a later due date never lowers escalation
        db.commit()
    with acting_as(PM):
        again = next(item for item in client.get("/rectification/tasks").json()["tasks"] if item["id"] == task["id"])
    assert again["escalation_level"] == 2 and again["overdue"] is False

    with acting_as(PM):
        stats = client.get("/rectification/stats").json()
    assert stats["total"] >= 1 and stats["overdue_open"] >= 0 and stats["definitions"]["overdue_rate"]


def test_escalation_tiers_and_gap_rules_are_pure_functions():
    assert escalation_for(-1) is None
    assert escalation_for(0) == (1, "project_manager")
    assert escalation_for(7) == (2, "hse_manager")
    assert escalation_for(14) == (3, "organization_admin")

    task = RectificationTask(requirement_items=["Restore concrete cover at pier cap"],
                             dispatch_decided_at=datetime(2026, 1, 10))
    shared = "a" * 64
    before = RectificationEvidence(id="b1", phase="BEFORE", media_sha256=shared, description="", record_digest="r1")
    after = RectificationEvidence(id="a1", phase="AFTER", media_sha256=shared, description="",
                                  latitude=None, longitude=None, captured_at=datetime(2026, 1, 5),
                                  record_digest="r2")
    result, gaps, items = compute_gaps(task, [before, after])
    codes = {gap["code"] for gap in gaps}
    assert result == "GAPS_OPEN"
    assert {"SAME_MEDIA_BEFORE_AND_AFTER", "MISSING_LOCATION", "CAPTURED_BEFORE_DISPATCH",
            "MISSING_DESCRIPTION", "REQUIREMENT_NOT_ADDRESSED"} <= codes
    assert items[0]["addressed_in_descriptions"] is False
    assert evidence_set_digest([before, after]) == evidence_set_digest([after, before])


def test_gap_result_is_never_a_pass_verdict():
    task = RectificationTask(requirement_items=["Remove defective concrete"], dispatch_decided_at=None)
    before = RectificationEvidence(id="b", phase="BEFORE", media_sha256="1" * 64, description="", record_digest="x")
    after = RectificationEvidence(id="a", phase="AFTER", media_sha256="2" * 64,
                                  description="Removed defective concrete.", latitude=1.0, longitude=2.0,
                                  captured_at=datetime(2026, 1, 5), record_digest="y")
    result, gaps, _ = compute_gaps(task, [before, after])
    assert result == "NO_GAP_HINTS" and gaps == []
    assert result not in {"PASS", "PASSED", "CLOSED"}


def test_recurrence_links_new_issue_to_a_recently_closed_one(client):
    key = f"concrete-cover|P47|{uuid4().hex[:8]}"
    first = _create_task(client, issue_key=key)
    _approve(client, first["id"])
    gap = _drive_to_reinspection(client, first["id"])
    assert _inspect(client, first["id"], gap["id"]).status_code == 201
    assert _accept(client, first["id"]).status_code == 200

    second = _create_task(client, issue_key=key)
    assert second["recurrence_of"] == first["id"]

    with acting_as(PM):
        stats = client.get("/rectification/stats").json()
    assert stats["recurrences_created"] >= 1
    assert stats["recurrence_rate"] is not None and stats["closure_rate"] is not None


def test_closed_evidence_and_records_carry_identity_and_signatures(client):
    task = _create_task(client)
    _approve(client, task["id"])
    gap = _drive_to_reinspection(client, task["id"])
    _inspect(client, task["id"], gap["id"])
    closed = _accept(client, task["id"]).json()
    assert closed["dispatch"]["key_id"] and closed["closure"]["key_id"]
    digest = closed["closure"]["digest"]
    key_signature, key_id = _audit_signature(digest)
    assert closed["closure"]["signature"] == key_signature and closed["closure"]["key_id"] == key_id
    with acting_as(PM):
        detail = client.get(f"/rectification/tasks/{task['id']}").json()
    assert detail["inspections"][0]["inspector_subject"] == INSPECTOR.subject
    assert detail["inspections"][0]["qualification_ref"] == QUALIFICATION
    assert detail["gap_checks"][0]["requested_by"] == ENGINEER.subject


def test_escalation_endpoint_requires_management_role(client):
    with acting_as(ENGINEER):
        assert client.post("/rectification/escalate").status_code == 403
    with acting_as(HSE):
        assert client.post("/rectification/escalate").status_code == 200
