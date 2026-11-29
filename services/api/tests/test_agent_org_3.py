"""Agent organization 3.0: entity-signal teams, the second search for agents
that abstain, three-state verification, conflicts shown side by side and
human review of findings. Deterministic (no model configured).

The case texts are synthetic, written by the team for testing.
"""
from app.agent_org.cards import CARDS, CARD_VERSION
from app.agent_org.coordination import PASS_RATIO, build_plan, conflict_sides, pending_materials, verify
from app.agent_org.team import entities, rule_team
from app.agents import AGENTS
from app.i18n import bi
from app.workflow import DEFAULT_SPECIALISTS, SPECIALISTS_BY_CASE_TYPE

VO = ("Subcontractor letter, Malaysia: Request for Variation Order for additional anchor bolts at roof trusses T4 to T9 "
      "of Station S12, and an extension of time of 10 days. Please register this variation request and respond within 14 days.")
NCR = "Site memo, Malaysia: NCR-0123 rebar cover at Pier P12 measured 28 mm against 50 mm design; close out within 7 days."
RFI = "Designer query, Malaysia: RFI-045 asks to confirm the slab thickness at grid C-4 on drawing DRW-A-101 Rev B."
CTI = "Contract / Technical Interface"


def _intake(client, text, project_id=1):
    return client.post("/intake/text", json={"text": text, "project_id": project_id}).json()["case_id"]


def _run(client, case_id):
    return client.get(f"/cases/{case_id}/agent-run").json()


def _finding(status, refs=(), claim="x"):
    return {"status": status, "claim": bi(claim, claim), "evidence_refs": list(refs), "retrieved_refs": list(refs),
            "gaps": [] if status == "SUPPORTED" else [bi("no source", "无依据")], "questions": [], "actions": []}


# --- cards ---------------------------------------------------------------------------

def test_every_directory_agent_has_a_version_3_card():
    assert CARD_VERSION == "3.0"
    assert {a["id"] for a in AGENTS} == set(CARDS)          # design-review now has a card too
    assert all(card.version == "3.0" for card in CARDS.values())
    assert "drawing.review" in CARDS["design-review"].tools and CARDS["design-review"].gap_question


# --- team assembly by entity ----------------------------------------------------------

def test_cited_entities_call_their_specialist_with_the_entity_as_reason():
    assert [hit["agent_id"] for hit in entities(RFI)] == ["design-review", "drawing_qto"]
    team = rule_team(NCR, CTI, "MEDIUM", SPECIALISTS_BY_CASE_TYPE, DEFAULT_SPECIALISTS)
    member = next(m for m in team if m.agent_id == "corrective_action")
    assert member.source == "entity" and "NCR-0123" in member.rationale["en"] and "实体" in member.rationale["zh"]


def test_entity_members_join_before_keyword_members():
    team = rule_team(VO, CTI, "MEDIUM", SPECIALISTS_BY_CASE_TYPE, DEFAULT_SPECIALISTS)
    sources = [m.source for m in team]
    assert sources.index("entity") < sources.index("signal")
    claims = next(m for m in team if m.agent_id == "claims")
    assert claims.source == "entity" and "10 days" in claims.rationale["en"]


def test_chinese_clause_and_extension_are_entities():
    hits = {hit["agent_id"]: hit["entity"] for hit in entities("根据合同第8.3条，申请工期顺延 12 天。")}
    assert hits == {"contract": "第8.3条", "claims": "工期顺延 12 天"}


# --- three-state verification -----------------------------------------------------------

def _plan(team, findings, unresolved=()):
    return build_plan(team, findings, [], bi("7 days", "7 天"), "MEDIUM", list(unresolved))


def test_everyone_abstaining_no_longer_passes():
    findings = {"contract": _finding("GAP"), "cost": _finding("NEEDS_INPUT")}
    result = verify(list(findings), findings, _plan(list(findings), findings), [])
    assert result["status"] == "FAILED" and result["passed"] is False


def test_abstentions_below_the_ratio_are_partial():
    findings = {"contract": _finding("SUPPORTED", ["A"]), "cost": _finding("GAP"), "claims": _finding("GAP")}
    result = verify(list(findings), findings, _plan(list(findings), findings), [])
    assert result["evidence_ratio"] < PASS_RATIO and result["status"] == "PARTIAL"


def test_all_supported_without_conflict_passes():
    findings = {"contract": _finding("SUPPORTED", ["A"]), "cost": _finding("SUPPORTED", ["B"])}
    result = verify(list(findings), findings, _plan(list(findings), findings), [])
    assert result["status"] == "PASSED" and result["passed"] is True


def test_an_open_conflict_needs_a_human_decision_step():
    findings = {"contract": _finding("SUPPORTED", ["A"]), "engineering": _finding("SUPPORTED", ["B"])}
    issue = {"type": "conflict", "agents": ["contract", "engineering"], "follow_up": "engineering", "topic": bi("t", "t")}
    with_step = verify(list(findings), findings, _plan(list(findings), findings, [issue]), [issue])
    assert with_step["status"] == "PARTIAL"
    without_step = verify(list(findings), findings, _plan(list(findings), findings), [issue])
    assert without_step["status"] == "FAILED"
    assert not next(c for c in without_step["checks"] if c["check"] == "issues:escalated")["passed"]


def test_unsupported_claim_fails_verification():
    findings = {"contract": {**_finding("SUPPORTED", ["A"]), "retrieved_refs": ["B"]}}
    assert verify(list(findings), findings, _plan(list(findings), findings), [])["status"] == "FAILED"


# --- conflicts and pending materials --------------------------------------------------

def test_conflict_sides_carry_each_position_and_its_evidence():
    findings = {"contract": _finding("SUPPORTED", ["CTR-13"], "Contractor responsible"), "engineering": _finding("GAP")}
    sides = conflict_sides({"agents": ["contract", "engineering"]}, findings)
    assert [s["agent_id"] for s in sides] == ["contract", "engineering"]
    assert sides[0]["evidence_refs"] == ["CTR-13"] and sides[1]["status"] == "GAP" and sides[1]["gaps"]


def test_pending_materials_list_what_is_missing_and_candidate_sources():
    findings = {"contract": _finding("SUPPORTED", ["A"]), "cost": _finding("NEEDS_INPUT")}
    rows = pending_materials(list(findings), findings, {"cost": ["PROC-QTO-01"]})
    assert [r["agent_id"] for r in rows] == ["cost"]
    assert rows[0]["items"] and rows[0]["candidate_sources"] == ["PROC-QTO-01"]


def test_abstaining_agent_searches_again_with_new_sources_only(client):
    run = _run(client, _intake(client, VO))
    cost = next(f for f in run["findings"] if f["agent_id"] == "cost")
    first = {h["source_ref"] for t in cost["tool_calls"] if t["tool"] == "knowledge.search" for h in t["output"]["hits"]}
    assert cost["status"] == "NEEDS_INPUT" and cost["second_search"]["adopted"] is False   # rules never adopt a re-search
    assert not set(cost["second_search"]["candidate_sources"]) & first
    assert [p["agent_id"] for p in run["pending"]] == ["cost"]
    assert run["verification_status"] in {"PASSED", "PARTIAL"} and run["verification"]["status"] == run["verification_status"]


def test_runs_list_three_state_status(client):
    case_id = _intake(client, NCR)
    row = next(r for r in client.get("/agents/runs?limit=50").json() if r["case_id"] == case_id)
    assert row["status"] in {"PASSED", "PARTIAL", "FAILED"}
    assert any(m["agent_id"] == "corrective_action" and m["source"] == "entity" for m in row["team"])


# --- human review -----------------------------------------------------------------------

def test_human_review_feeds_accuracy_without_editing_the_finding(client):
    case_id = _intake(client, RFI)
    before = _run(client, case_id)
    agent = before["findings"][0]["agent_id"]
    url = f"/cases/{case_id}/findings/{agent}/review"
    assert client.post(url, json={"verdict": "CORRECTED"}).status_code == 422          # a correction needs a note
    assert client.post(f"/cases/{case_id}/findings/nope/review", json={"verdict": "CONFIRMED"}).status_code == 404
    assert client.post(url, json={"verdict": "CORRECTED", "note": "Cites the wrong slab schedule"}).status_code == 200
    after = _run(client, case_id)
    reviewed = next(f for f in after["findings"] if f["agent_id"] == agent)
    original = next(f for f in before["findings"] if f["agent_id"] == agent)
    assert reviewed["review"]["verdict"] == "CORRECTED" and reviewed["claim"] == original["claim"]
    score = next(s for s in client.get("/agents/scorecards").json() if s["agent_id"] == agent)
    assert score["corrected"] >= 1 and score["human_accuracy"] is not None and score["human_accuracy"] < 1
    # the latest review counts: confirming afterwards replaces the correction for this run
    client.post(url, json={"verdict": "CONFIRMED"})
    assert _run(client, case_id)["findings"][0]["review"]["verdict"] == "CONFIRMED"
