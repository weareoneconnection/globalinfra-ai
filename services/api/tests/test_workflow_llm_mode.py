"""When a model is configured, each specialist's finding must be written by
that model from its own tool results, and a model claim that cites evidence
the agent did not retrieve must be downgraded instead of accepted. Exercised
with fake models so the test stays network-free while proving the wiring.
"""
import asyncio
import json

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import app.agent_org.coordination as coordination
import app.agent_org.findings as findings
import app.agent_org.team as team
import app.workflow as workflow
from app.database import Base
from app.models import AgentRun, AgentTrace
from app.seed import seed


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    seed(db)
    return db


def _live(monkeypatch, finding_for):
    monkeypatch.setattr(workflow.settings, "llm_mode", "live")
    monkeypatch.setattr(workflow.settings, "openai_compat_api_key", "test-key")
    seen = []

    async def fake_finding(system, user, response_format=None, route=None, sensitivity="internal"):
        seen.append(user)
        return json.dumps(finding_for(system, user))

    async def no_additions(*args, **kwargs):
        return json.dumps({"additions": []})

    async def no_issues(*args, **kwargs):
        return json.dumps({"issues": []})

    monkeypatch.setattr(findings, "generate", fake_finding)
    monkeypatch.setattr(team, "generate", no_additions)
    monkeypatch.setattr(coordination, "generate", no_issues)
    return seen


def test_specialist_findings_are_produced_by_the_configured_model(monkeypatch):
    db = _db()

    def finding_for(system, user):
        ref = "CTR-A / Clause C-14.2" if "Contract Agent" in system else ""
        return {
            "status": "SUPPORTED" if ref else "GAP",
            "claim_en": "Model-generated finding grounded in the retrieved evidence." if ref else "Model notes a gap.",
            "claim_zh": "模型生成的、基于检索证据的结论。" if ref else "模型记录了证据缺口。",
            "evidence_refs": [ref] if ref else [], "confidence": 0.9, "gaps": [],
            "actions": [{"text_en": "Reply citing the clause", "text_zh": "引用条款答复", "owner_en": "Contract Manager", "owner_zh": "合同经理"}],
            "question_en": "", "question_zh": "",
        }

    seen = _live(monkeypatch, finding_for)
    asyncio.run(workflow.analyze_case(db, "CASE-2026-0182"))

    runs = {r.agent["en"]: r.summary for r in db.scalars(select(AgentRun).where(AgentRun.case_id == "CASE-2026-0182"))}
    assert runs["Contract Agent"]["en"] == "Model-generated finding grounded in the retrieved evidence."
    assert runs["Contract Agent"]["zh"] == "模型生成的、基于检索证据的结论。"
    # The model was handed the agent's own tool results, not a generic prompt.
    assert any("CTR-A" in prompt for prompt in seen)
    trace = db.scalar(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.agent_id == "contract", AgentTrace.round == 1))
    assert trace.method == "llm" and trace.output["status"] == "SUPPORTED"


def test_model_claim_citing_unretrieved_evidence_is_downgraded(monkeypatch):
    db = _db()

    def finding_for(system, user):
        return {"status": "SUPPORTED", "claim_en": "Per FIDIC 13.3 the contractor is entitled.", "claim_zh": "依据 FIDIC 13.3 承包商有权。",
                "evidence_refs": ["FIDIC 13.3"], "confidence": 0.95, "gaps": [], "actions": [], "question_en": "", "question_zh": ""}

    _live(monkeypatch, finding_for)
    asyncio.run(workflow.analyze_case(db, "CASE-2026-0182"))
    trace = db.scalar(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.agent_id == "contract", AgentTrace.round == 1))
    assert trace.output["status"] == "GAP" and trace.output["downgraded"] is True
    assert trace.output["evidence_refs"] == []


def test_citation_matching_ignores_spacing_but_not_identity(monkeypatch):
    db = _db()

    def finding_for(system, user):
        return {"status": "SUPPORTED", "claim_en": "Responsibility follows the clause.", "claim_zh": "责任依条款划分。",
                "evidence_refs": ["ctr-a/clausec-14.2"], "confidence": 0.9, "gaps": [],
                "actions": [{"text_en": "Reply", "text_zh": "答复", "owner_en": "Contract Manager", "owner_zh": "合同经理"}],
                "question_en": "", "question_zh": ""}

    _live(monkeypatch, finding_for)
    asyncio.run(workflow.analyze_case(db, "CASE-2026-0182"))
    trace = db.scalar(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.agent_id == "contract", AgentTrace.round == 1))
    assert trace.output["status"] == "SUPPORTED" and trace.output["evidence_refs"] == ["CTR-A / Clause C-14.2"]


def test_failed_follow_up_never_falls_back_to_rules(monkeypatch):
    """When the model fails during round 2, the round-1 finding must stand."""
    db = _db()
    calls = {"n": 0}

    def finding_for(system, user):
        calls["n"] += 1
        if "Coordinator follow-up" in user:
            raise RuntimeError("model down")
        return {"status": "GAP", "claim_en": "Not enough evidence.", "claim_zh": "证据不足。", "evidence_refs": [], "confidence": 0.3,
                "gaps": [], "actions": [], "question_en": "", "question_zh": ""}

    seen = _live(monkeypatch, finding_for)

    async def flaky(system, user, response_format=None, route=None, sensitivity="internal"):
        seen.append(user)
        if "Coordinator follow-up" in user:
            from app.llm import LLMError
            raise LLMError("model down")
        return json.dumps(finding_for(system, user))

    monkeypatch.setattr(findings, "generate", flaky)
    asyncio.run(workflow.analyze_case(db, "CASE-2026-0182"))
    round2 = list(db.scalars(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.round == 2, AgentTrace.kind == "specialist")))
    # 3.0: abstaining agents also search a second time; none of those may be adopted here (the model only returns GAP)
    assert all(t.output.get("second_search") for t in round2)
    assert not any(t.output.get("adopted") for t in round2)
    contract = db.scalar(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.agent_id == "contract", AgentTrace.round == 1))
    assert contract.output["status"] == "GAP"


def test_supported_finding_keeps_its_question_and_gaps_get_no_follow_up(monkeypatch):
    db = _db()

    def finding_for(system, user):
        if "Contract Agent" in system:
            return {"status": "SUPPORTED", "claim_en": "Variations need a written instruction.", "claim_zh": "变更须有书面指令。",
                    "evidence_refs": ["CTR-A / Clause C-14.2"], "confidence": 0.8, "gaps": [],
                    "actions": [{"text_en": "Request the instruction", "text_zh": "索取指令", "owner_en": "Contract Manager", "owner_zh": "合同经理"}],
                    "question_en": "Which written instruction applies?", "question_zh": "适用哪份书面指令？"}
        return {"status": "GAP", "claim_en": "No source.", "claim_zh": "无依据。", "evidence_refs": [], "confidence": 0.2,
                "gaps": [], "actions": [], "question_en": "", "question_zh": ""}

    seen = _live(monkeypatch, finding_for)
    asyncio.run(workflow.analyze_case(db, "CASE-2026-0182"))
    contract = db.scalar(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.agent_id == "contract", AgentTrace.round == 1))
    assert contract.output["status"] == "SUPPORTED" and contract.output["questions"]
    assert not any("Coordinator follow-up" in prompt and "evidence for" in prompt for prompt in seen)


def test_model_proposed_member_joins_and_reports(monkeypatch):
    db = _db()

    def finding_for(system, user):
        return {"status": "GAP", "claim_en": "No source.", "claim_zh": "无依据。", "evidence_refs": [], "confidence": 0.2,
                "gaps": [], "actions": [], "question_en": "", "question_zh": ""}

    _live(monkeypatch, finding_for)

    async def add_risk(*args, **kwargs):
        return json.dumps({"additions": [{"agent_id": "risk", "reason_en": "exposure needs an owner", "reason_zh": "风险需要负责人"}]})

    monkeypatch.setattr(team, "generate", add_risk)
    asyncio.run(workflow.analyze_case(db, "CASE-2026-0182"))
    risk = db.scalar(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.agent_id == "risk", AgentTrace.round == 1))
    assert risk is not None and risk.rationale["en"] == "exposure needs an owner"


def test_model_consolidates_equivalent_questions_and_actions(monkeypatch):
    db = _db()

    def finding_for(system, user):
        return {"status": "SUPPORTED", "claim_en": "Register under the procedure.", "claim_zh": "按程序登记。",
                "evidence_refs": ["CTR-A / Clause C-14.2"], "confidence": 0.8, "gaps": [],
                "actions": [{"text_en": "Register the request", "text_zh": "登记申请", "owner_en": "Contract Manager", "owner_zh": "合同经理"}],
                "question_en": "Was it formally instructed?", "question_zh": "是否有正式指令？"}

    seen = _live(monkeypatch, finding_for)

    async def fake(system, user, response_format=None, route=None, sensitivity="internal"):
        if response_format and response_format["json_schema"]["name"] == "consolidation":
            data = json.loads(user)
            return json.dumps({
                "actions": [{"ids": [a["id"] for a in data["actions"]], "text_en": "Register the request", "text_zh": "登记申请"}],
                "questions": [{"ids": [q["id"] for q in data["questions"]], "text_en": "Was a written instruction issued?", "text_zh": "是否发出书面指令？"}],
            })
        return json.dumps(finding_for(system, user))

    import app.agent_org.coordination as coordination_module
    monkeypatch.setattr(findings, "generate", fake)
    monkeypatch.setattr(coordination_module, "generate", fake)
    asyncio.run(workflow.analyze_case(db, "CASE-2026-0182"))
    planner = db.scalar(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.kind == "planner"))
    actions = [s for s in planner.output["steps"] if s["source"].startswith("finding:")]
    questions = [s for s in planner.output["steps"] if s["source"].startswith("question:")]
    # Only agents whose own search retrieved the cited clause keep a SUPPORTED
    # finding (and its action); the consolidated step traces back to them.
    assert len(actions) == 1 and actions[0]["source"].startswith("finding:contract")
    assert len(questions) == 1 and "written instruction" in questions[0]["text"]["en"]


def test_invalid_consolidation_falls_back_to_lexical_merge():
    from app.agent_org.coordination import _groups
    assert _groups([{"ids": [0], "text_en": "a", "text_zh": "a"}], 2) is None          # id 1 dropped
    assert _groups([{"ids": [0, 1, 2], "text_en": "a", "text_zh": "a"}], 2) is None    # invented id
    assert _groups([{"ids": [1], "text_en": "b", "text_zh": "b"}, {"ids": [0], "text_en": "a", "text_zh": "a"}], 2)


def _second_search_model(cite):
    """GAP on the first search; on the second search, SUPPORTED citing ``cite(user)``."""
    import re

    def finding_for(system, user):
        if "second search" not in user:
            return {"status": "GAP", "claim_en": "No governing source.", "claim_zh": "无适用依据。", "evidence_refs": [],
                    "confidence": 0.3, "gaps": [], "actions": [], "question_en": "", "question_zh": ""}
        refs = re.findall(r'"source_ref": "([^"]+)"', user)
        return {"status": "SUPPORTED", "claim_en": "The new source governs this case.", "claim_zh": "新来源适用于本案。",
                "evidence_refs": [cite(refs)], "confidence": 0.8, "gaps": [],
                "actions": [{"text_en": "Apply the source", "text_zh": "按该来源处理", "owner_en": "Lead Engineer", "owner_zh": "主任工程师"}],
                "question_en": "", "question_zh": ""}
    return finding_for


def test_second_search_finding_is_adopted_only_when_its_citation_validates(monkeypatch):
    db = _db()
    _live(monkeypatch, _second_search_model(lambda refs: refs[-1] if refs else "NONE"))
    asyncio.run(workflow.analyze_case(db, "CASE-2026-0182"))
    second = list(db.scalars(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.round == 2)))
    adopted = [t for t in second if t.output.get("second_search") and t.output.get("adopted")]
    assert adopted, "at least one abstaining agent should recover with a validated second-search source"
    for trace in adopted:   # the citation is a source the second search itself returned, with confident relevance
        hits = {h["source_ref"] for c in trace.tool_calls if c["tool"] == "knowledge.search" for h in c["output"]["hits"]}
        assert trace.output["status"] == "SUPPORTED" and set(trace.output["evidence_refs"]) <= hits
    coordinator = db.scalar(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.kind == "coordinator"))
    assert sorted(coordinator.output["recovered_by_second_search"]) == sorted(t.agent_id for t in adopted)


def test_second_search_citing_an_unretrieved_source_is_not_adopted(monkeypatch):
    db = _db()
    _live(monkeypatch, _second_search_model(lambda refs: "INVENTED-REF-999"))
    asyncio.run(workflow.analyze_case(db, "CASE-2026-0182"))
    second = [t for t in db.scalars(select(AgentTrace).where(AgentTrace.case_id == "CASE-2026-0182", AgentTrace.round == 2))
              if t.output.get("second_search")]
    assert second and not any(t.output["adopted"] for t in second)
    assert all(t.output["status"] != "SUPPORTED" for t in second)
