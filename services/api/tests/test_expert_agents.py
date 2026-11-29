"""Expert agents: drawing_qto, corrective_action, environment_stakeholder.

Covers registration, team selection, the record tools, the governance rules
(an output without a source is deleted; no pass or acceptance verdict is ever
produced) and the shape of the synthetic evaluation set.
"""
import json
from datetime import timedelta
from pathlib import Path

import pytest

from app.agent_org.cards import CARDS
from app.agent_org.findings import deterministic_finding, validate_finding
from app.agent_org.team import rule_team
from app.agent_org.tools import TOOLS, ToolContext, ToolResult, drawing_review_check, environment_facts, rectification_gaps
from app.agents import AGENTS
from app.database import SessionLocal
from app.models import Case, DrawingDocument, Project, RectificationTask, utc_now
from app.workflow import DEFAULT_SPECIALISTS, SPECIALISTS_BY_CASE_TYPE

EXPERT = ("drawing_qto", "corrective_action", "environment_stakeholder")
DATASET = Path(__file__).resolve().parents[1] / "evals" / "expert_agents.jsonl"
FORBIDDEN = ("passed", "accepted as", "compliant", "conforming", "acceptable", "approved for", "closed as",
             "合格", "通过验收", "符合要求", "已关闭", "批准")


def _intake(client, text, project_id=1):
    return client.post("/intake/text", json={"text": text, "project_id": project_id}).json()["case_id"]


# --- registration -----------------------------------------------------------------

def test_expert_agents_are_registered_with_bilingual_directory_entries():
    ids = {a["id"] for a in AGENTS}
    for agent_id in EXPERT:
        assert agent_id in ids and agent_id in CARDS
        entry = next(a for a in AGENTS if a["id"] == agent_id)
        assert entry["name"]["en"] and entry["name"]["zh"] and entry["role"]["en"] and entry["role"]["zh"]
        assert entry["tools"], agent_id


def test_expert_cards_are_advisory_and_only_name_implemented_tools():
    for agent_id in EXPERT:
        card = CARDS[agent_id]
        assert card.authority == "advise_only"
        assert set(card.tools) <= set(TOOLS), agent_id
        assert card.actions, f"{agent_id} must state the human action it recommends"
        assert all(a["owner_role"]["en"] and a["owner_role"]["zh"] for a in card.actions)
    assert set(CARDS["drawing_qto"].tools) >= {"drawing.review", "drawing.takeoff"}
    assert "rectification.gaps" in CARDS["corrective_action"].tools


# --- team selection ---------------------------------------------------------------

@pytest.mark.parametrize("text, agent_id", [
    ("Synthetic RFI: the FFL on the Level 2 plan does not match the level schedule. Check drawing revision C.", "drawing_qto"),
    ("Synthetic request: quantities for the roof works are needed; quantity takeoff is blocked by missing wall thickness.", "drawing_qto"),
    ("NCR-2026-101: concrete cover below specification. Corrective action within 7 days; reinspection required.", "corrective_action"),
    ("Community complaint: dust and night-time noise from the site; discharge of muddy runoff to the drainage canal.", "environment_stakeholder"),
    ("Government letter: the EIA approval reference and drainage monitoring records are requested.", "environment_stakeholder"),
    ("AMDAL document number for the batching plant is requested by the authority.", "environment_stakeholder"),
])
def test_expert_agent_is_selected_for_its_discipline(text, agent_id):
    team = rule_team(text, "Contract / Technical Interface", "MEDIUM", SPECIALISTS_BY_CASE_TYPE, DEFAULT_SPECIALISTS)
    assert agent_id in [m.agent_id for m in team]
    member = next(m for m in team if m.agent_id == agent_id)
    # 3.0: a cited record (e.g. "NCR-2026-101") calls the agent as an entity, ahead of keywords
    assert {"signal": "触发词", "entity": "实体"}[member.source] in member.rationale["zh"]


def test_unrelated_case_does_not_pull_in_expert_agents():
    text = "Owner letter: the contractor's insurance certificate is expired; provide renewal within 14 days."
    team = rule_team(text, "Contract / Technical Interface", "MEDIUM", SPECIALISTS_BY_CASE_TYPE, DEFAULT_SPECIALISTS)
    assert not set(EXPERT) & {m.agent_id for m in team}


# --- governance: no source, no output --------------------------------------------------

def _hit(ref: str, score: float):
    from app.models import KnowledgeDocument

    doc = KnowledgeDocument(title={"en": ref, "zh": ref}, category={"en": "c", "zh": "c"}, jurisdiction={"en": "x", "zh": "x"},
                            language={"en": "x", "zh": "x"}, source_ref=ref, content={"en": "c", "zh": "c"},
                            summary={"en": f"summary {ref}", "zh": f"摘要 {ref}"}, confidentiality="PUBLIC")
    return score, doc


def _knowledge(*hits) -> ToolResult:
    return ToolResult("knowledge.search", bool(hits), {"hits": []}, {"en": "", "zh": ""}, list(hits))


@pytest.mark.parametrize("agent_id", EXPERT)
def test_output_without_any_source_is_deleted(agent_id):
    finding = deterministic_finding(CARDS[agent_id], [_knowledge()], [])
    assert finding["status"] in ("GAP", "NEEDS_INPUT")
    assert finding["evidence_refs"] == [] and finding["actions"] == []


@pytest.mark.parametrize("agent_id", EXPERT)
def test_weak_source_below_confidence_is_not_a_conclusion(agent_id):
    finding = deterministic_finding(CARDS[agent_id], [_knowledge(_hit("WEAK-1", 0.08))], [])
    assert finding["status"] != "SUPPORTED"
    assert finding["evidence_refs"] == [] and finding["actions"] == []


@pytest.mark.parametrize("agent_id", EXPERT)
def test_model_citation_outside_retrieval_is_downgraded_and_deleted(agent_id):
    data = {"status": "SUPPORTED", "claim_en": "The procedure applies.", "claim_zh": "程序适用。",
            "evidence_refs": ["NOT-RETRIEVED-9"], "confidence": 0.9, "gaps": [], "actions": [
                {"text_en": "Do it", "text_zh": "执行", "owner_en": "Engineer", "owner_zh": "工程师"}],
            "question_en": "", "question_zh": ""}
    finding = validate_finding(data, CARDS[agent_id], [_knowledge(_hit("PROC-XYZ", 0.5))])
    assert finding["status"] != "SUPPORTED"
    assert finding["evidence_refs"] == [] and finding["actions"] == []
    assert finding["downgraded"] is True


# --- governance: never a pass or acceptance verdict ------------------------------------

@pytest.mark.parametrize("agent_id", EXPERT)
def test_expert_output_never_states_a_pass_verdict(agent_id):
    confident = deterministic_finding(CARDS[agent_id], [_knowledge(_hit("PROC-OK-1", 0.6))], [])
    assert confident["status"] == "SUPPORTED"
    texts = [confident["claim"]["en"], confident["claim"]["zh"]]
    for action in CARDS[agent_id].actions:
        texts += [action["text"]["en"], action["text"]["zh"]]
    joined = " ".join(texts).lower()
    assert not any(word in joined for word in FORBIDDEN), joined


# --- record tools ----------------------------------------------------------------------

def _context(case_id: str, db):
    case = db.get(Case, case_id)
    project = db.get(Project, case.project_id) if case.project_id else None
    return ToolContext(db=db, case=case, project=project, country=project.country_code if project else None,
                       stage="construction", base_query=_text(case), full_text=_text(case))


def _text(case: Case) -> str:
    return (case.description or {}).get("en", "") if isinstance(case.description, dict) else ""


def test_drawing_tool_reports_a_gap_when_the_cited_drawing_is_not_uploaded(client):
    case_id = _intake(client, "Synthetic RFI, Malaysia: drawing PD/TEST/ARC/S99/PLN/777 revision C shows a level conflict.")
    with SessionLocal() as db:
        result = drawing_review_check(_context(case_id, db), CARDS["drawing_qto"])
    assert result.ok is False and result.output["reason"] == "no_uploaded_drawing"
    assert "gap" in result.summary["en"].lower()


def test_drawing_tool_passes_the_engine_output_through_without_a_verdict(client, monkeypatch):
    case_id = _intake(client, "Synthetic RFI, Malaysia: drawing PD/TEST/ARC/S98/PLN/321 revision C shows a level conflict.")
    with SessionLocal() as db:
        case = db.get(Case, case_id)
        document = DrawingDocument(id=f"DRW-TEST-{case_id}", organization_id=case.organization_id, project_id=case.project_id,
                                   filename="synthetic.pdf", file_type="pdf", content_type="application/pdf", byte_size=1,
                                   sha256="0" * 64, storage_ref="synthetic", drawing_number="PD/TEST/ARC/S98/PLN/321",
                                   original_content=b"", uploaded_by="synthetic-tester")
        db.add(document)
        db.commit()

        def fake_review(_db, _document, _principal, compare_to=None, include_rfi_drafts=True):
            return {"drawing_id": _document.id, "drawing_number": _document.drawing_number, "revision": "C",
                    "source_sha256": "0" * 64, "review_version": "test", "state": "DRAFT_REQUIRES_ENGINEER_REVIEW",
                    "summary": {"issue_count": 1, "by_severity": {}, "checks": "ISSUES"},
                    "checks": [{"check": "levels", "status": "ISSUES"}],
                    "issues": [{"id": "I-1", "category": "levels", "severity": "HIGH", "title": "FFL", "title_zh": "标高",
                                "finding": "FFL differs", "finding_zh": "标高不一致", "evidence": [{}, {}]}]}

        monkeypatch.setattr("app.drawing_review_api.build_review", fake_review)
        try:
            result = drawing_review_check(_context(case_id, db), CARDS["drawing_qto"])
        finally:
            db.delete(document)
            db.commit()
    assert result.ok is True and result.output["issue_count"] == 1
    assert "not a conformance result" in result.summary["en"]
    assert not any(word in result.summary["en"].lower() for word in FORBIDDEN)


def test_corrective_tool_lists_gaps_overdue_and_recurrence_as_hints(client):
    case_id = _intake(client, "NCR-2026-900, Malaysia: concrete cover below specification on Pier P71. Corrective action within 7 days.")
    with SessionLocal() as db:
        case = db.get(Case, case_id)
        task_id = f"RCT-TEST-{case_id}"
        task = RectificationTask(id=task_id, organization_id=case.organization_id, project_id=case.project_id, case_id=case_id,
                                 source_ref="NCR-2026-900", source_kind="NCR", issue_key="cover-p71",
                                 requirement_items=["Reinstate 40 mm cover", "Attach before and after photos"],
                                 responsible_subject="Subcontractor", responsible_name="Synthetic Foreman",
                                 due_at=utc_now().replace(microsecond=0) - timedelta(days=10),
                                 status="DISPATCHED", created_by="synthetic-tester")
        db.add(task)
        db.commit()
        try:
            result = rectification_gaps(_context(case_id, db), CARDS["corrective_action"])
        finally:
            db.delete(task)
            db.commit()
    row = result.output["tasks"][0]
    assert result.ok is True and row["task_id"] == task_id
    assert row["gap_check_result"] == "GAPS_OPEN"
    assert {"MISSING_BEFORE_PHOTO", "MISSING_AFTER_PHOTO"} <= set(row["gap_codes"])
    assert row["days_overdue"] >= 10 and row["escalation_role"] == "hse_manager"
    assert "not a pass or fail" in result.summary["en"]


def test_environment_tool_names_the_facts_a_reply_needs():
    class _Case:
        organization_id = "org"
        id = "C"
    ctx = ToolContext(db=None, case=_Case(), project=None, country="MY", stage="construction", base_query="",
                      full_text="Community complaint: night-time noise from piling. Residents want a reply.")
    result = environment_facts(ctx, CARDS["environment_stakeholder"])
    assert result.ok is False
    assert {"location", "reference_number", "approval_reference", "monitoring_record"} <= set(result.output["missing"])
    complete = ToolContext(db=None, case=_Case(), project=None, country="MY", stage="construction", base_query="",
                           full_text="Complaint CMP-2026-011 at CH 4+200: permit EIA-2026-17 condition on dust; monitoring readings attached.")
    assert environment_facts(complete, CARDS["environment_stakeholder"]).ok is True


# --- knowledge and evaluation set ----------------------------------------------------------

def test_expert_knowledge_is_seeded_with_source_labels(client):
    from app.models import KnowledgeDocument
    from sqlalchemy import select

    with SessionLocal() as db:
        docs = {d.source_ref: d for d in db.scalars(select(KnowledgeDocument))}
    for ref in ("PROC-DRW-01", "PROC-QTO-01", "PROC-NCR-01", "PROC-ENV-01"):
        assert "SYNTHETIC" in docs[ref].tags and docs[ref].confidentiality == "PUBLIC"
    for ref in ("MY-EQA-1974", "MY-EIA-2015", "MY-DOE-NOISE", "ID-UU32-2009", "ID-PP22-2021", "AE-FED-24-1999", "SA-ENV-LAW"):
        assert docs[ref].source_url and docs[ref].document_type == "REGULATION_INDEX"
        assert "EXPERT_REVIEW_REQUIRED" in docs[ref].tags


def test_evaluation_set_has_ten_or_more_synthetic_cases_per_agent_in_three_categories():
    rows = [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert all(row["synthetic"] is True for row in rows)
    for agent_id in EXPERT:
        mine = [r for r in rows if r["agent"] == agent_id]
        assert len(mine) >= 10, agent_id
        assert {r["category"] for r in mine} == {"POSITIVE", "MISSING_EVIDENCE", "OUT_OF_SCOPE"}, agent_id
