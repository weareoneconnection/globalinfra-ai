"""Lifecycle skills (``app.skills``): versioned playbooks run by the dispatcher.

The NCR, letter and incident texts below are synthetic, written by the team
for testing; they are not taken from any project's records.
"""
import json

import pytest

from app.dispatcher import AGENTS as SUB_AGENTS
from app.agents import AGENTS as EXPERTS
from app.skills import SKILLS, suggest

NCR = "NCR-0123：MY-RAIL-A P12 墩钢筋保护层实测 28 mm，设计要求 50 mm，要求 7 天内整改并提交整改证据。"
LETTER = ("监理来函：根据合同第8.3条，承包商须在14天内提交 MY-RAIL-A 第3标段修订进度计划，"
          "并书面说明延误原因及赶工措施。请起草回函要点。")
INCIDENT = "今天上午 MY-RAIL-A P47 墩一名工人从脚手架坠落送医，临边防护栏缺失。"
EXPECTED = ["ncr_closure", "owner_letter_reply", "drawing_review_qto", "safety_incident", "weekly_report",
            "contract_risk_scan", "market_entry_check", "tender_clarification", "rfi_response", "variation_valuation",
            "eot_claim", "handover_readiness", "asset_maintenance", "community_complaint"]
LIFECYCLE = ["tender", "design", "construction", "handover", "operation", "all"]


def _run(client, skill_id, message):
    response = client.post("/assistant/dispatch?lang=zh", json={"message": message, "skill_id": skill_id})
    assert response.status_code == 200
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def _one(events, kind):
    rows = [e for e in events if e["type"] == kind]
    assert len(rows) == 1, kind
    return rows[0]


# --- registry ------------------------------------------------------------------------

def test_registry_has_the_five_skills_and_only_known_agents():
    assert sorted(SKILLS) == sorted(EXPECTED)
    experts = {a["id"] for a in EXPERTS}
    for skill in SKILLS.values():
        assert skill.version == "1.0"
        assert set(skill.steps) <= set(SUB_AGENTS), skill.id
        assert len(skill.purposes) == len(skill.steps), skill.id
        assert set(skill.experts) <= experts, skill.id
        assert skill.gates, skill.id   # every skill ends in a human decision
        assert skill.boundary["zh"] and skill.boundary["en"]


def test_skills_never_run_agents_that_approve_execute_or_send():
    authorities = {SUB_AGENTS[a]["authority"] for s in SKILLS.values() for a in s.steps}
    assert authorities <= {"creates_case", "read_only", "drafts_only"}


def test_planned_steps_match_the_card():
    from app.dispatcher import PlanContext
    ctx = PlanContext(project_codes={"MY-RAIL-A": 1}, known_case_ids=set())
    for skill in SKILLS.values():
        steps = skill.plan(skill.example["zh"], ctx)
        assert tuple(s.agent for s in steps) == skill.steps, skill.id


def test_library_endpoint_lists_skills_with_gates(client):
    body = client.get("/assistant/skills?lang=zh").json()
    stages = [s["stage"] for s in body]
    assert stages == sorted(stages, key=LIFECYCLE.index)              # listed in lifecycle order
    assert set(stages) == set(LIFECYCLE)                               # every stage has at least one skill
    ncr = next(s for s in body if s["id"] == "ncr_closure")
    assert ncr["stage_label"] == "施工" and [g["name"] for g in ncr["gates"]][-1] == "业主接受并关闭"
    assert all(step["name"] for step in ncr["steps"]) and all(e["name"] for e in ncr["experts"])
    assert client.get("/assistant/skills/nope").status_code == 404


def test_unknown_skill_is_refused(client):
    response = client.post("/assistant/dispatch?lang=zh", json={"message": "x", "skill_id": "nope"})
    assert response.status_code == 404


@pytest.mark.parametrize("message, skill", [
    (NCR, "ncr_closure"),
    ("会审 DRW-A-101 并算工程量", "drawing_review_qto"),
    ("生成本周周报", "weekly_report"),
    ("马来西亚高处作业有什么要求？", None),
    (INCIDENT, "safety_incident"),
    ("项目进展怎么样", None),
    ("RFI-045：C-4 轴线楼板厚度请确认", "rfi_response"),
    ("MY-RAIL-A 连续暴雨停工 12 天，拟申请工期顺延 12 天", "eot_claim"),
    ("监理指令 VO-12 增加排水涵洞", "variation_valuation"),
    ("居民投诉夜间打桩噪声", "community_complaint"),
    ("SA-METRO-C 哪些系统还不能移交？", "handover_readiness"),
])
def test_suggestion_signals(message, skill):
    found = suggest(message)
    assert (found.id if found else None) == skill


# --- runs ------------------------------------------------------------------------------

def test_ncr_skill_builds_work_order_basis_and_closure_route(client):
    events = _run(client, "ncr_closure", NCR)
    assert _one(events, "skill")["id"] == "ncr_closure"
    assert _one(events, "plan")["method"] == "skill"
    assert [s["agent"] for s in _one(events, "plan")["steps"]] == ["intake", "knowledge", "precedents"]
    out = _one(events, "deliverable")
    assert out["status"] == "COMPLETE" and out["case_id"].startswith("CASE-")
    assert [s["title"] for s in out["sections"]] == ["不合格项工单", "规范与条款依据", "类似历史案例", "闭环路径"]
    assert out["gates"][0]["href"] == f"/cases/{out['case_id']}"
    assert not any(e["type"] == "skill_suggestion" for e in events)
    trace = _one(events, "trace")["skill"]
    assert trace == {"id": "ncr_closure", "version": "1.0", "status": "COMPLETE", "failed_steps": [], "case_id": out["case_id"]}


def test_letter_skill_drafts_reply_points_that_are_not_sent(client):
    events = _run(client, "owner_letter_reply", LETTER)
    draft = next(e for e in events if e["type"] == "step_done" and e["index"] == 2)
    assert draft["status"] == "ok" and draft["data"]["status"] == "DRAFT_NOT_SENT"
    out = _one(events, "deliverable")
    assert out["sections"][2]["title"] == "回函要点（草稿，未发送）" and out["sections"][2]["items"]
    assert out["gates"][-1]["name"] == "发送回函（系统外完成）" and out["gates"][-1]["href"] == ""


def test_safety_skill_keeps_reporting_with_people(client):
    events = _run(client, "safety_incident", INCIDENT)
    out = _one(events, "deliverable")
    assert out["case_id"] and out["status"] == "COMPLETE"
    assert out["gates"][0]["name"] == "现场先期处置与法定报告"
    assert "不向主管部门报告" in out["boundary"]


def test_drawing_skill_asks_for_a_drawing_it_cannot_find(client):
    events = _run(client, "drawing_review_qto", "会审图纸 DRW-NOPE-999 并列出工程量")
    plan = _one(events, "plan")["steps"]
    assert [s["agent"] for s in plan] == ["drawing", "drawing"] and plan[0]["query"] != plan[1]["query"]
    out = _one(events, "deliverable")
    assert out["case_id"] is None
    assert [s["title"] for s in out["sections"]] == ["会审问题", "工程量（草稿）"]
    assert "不得用于施工或结算" in out["boundary"]


def test_weekly_skill_counts_the_last_seven_days(client):
    _run(client, "ncr_closure", NCR)        # at least one new work order this week
    events = _run(client, "weekly_report", "生成 MY-RAIL-A 本周周报")
    out = _one(events, "deliverable")
    week = out["sections"][0]
    assert week["title"].startswith("本周（")
    new_orders = int(week["items"][0].split("新增工单 ")[1].split(" 个")[0])
    assert new_orders >= 1
    assert [s["title"] for s in out["sections"]][1:] == ["当前状态", "下周重点关注", "待决策事项"]


def test_free_text_keeps_its_own_plan_and_gets_a_suggestion(client):
    response = client.post("/assistant/dispatch?lang=zh", json={"message": "生成本周周报"})
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert [s["agent"] for s in _one(events, "plan")["steps"]] == ["briefing"]
    assert _one(events, "skill_suggestion")["id"] == "weekly_report"
    assert not any(e["type"] == "deliverable" for e in events)


@pytest.mark.parametrize("skill_id", EXPECTED)
def test_every_skill_runs_on_its_own_example(client, skill_id):
    """The example on each card is a real, runnable request (deterministic mode, seeded demo data)."""
    skill = SKILLS[skill_id]
    events = _run(client, skill_id, skill.example["zh"])
    plan = _one(events, "plan")
    assert plan["method"] == "skill" and [s["agent"] for s in plan["steps"]] == list(skill.steps)
    out = _one(events, "deliverable")
    assert out["skill_id"] == skill_id and out["sections"]
    assert all(section["items"] for section in out["sections"]), [s["title"] for s in out["sections"] if not s["items"]]
    assert len(out["gates"]) == len(skill.gates)
    # Skills that work on seeded project data must complete; drawing review has no drawing in the test database.
    if skill_id != "drawing_review_qto":
        assert out["status"] == "COMPLETE", (skill_id, [e.get("summary") for e in events if e["type"] == "step_done"])


def test_drawing_takeoff_step_is_not_routed_to_review():
    """'会审…并列出工程量' must give one review question and one take-off question."""
    from app.dispatcher import PlanContext
    from app.drawings import _REVIEW_QUESTION, _TAKEOFF_QUESTION
    ctx = PlanContext(project_codes={"MY-RAIL-A": 1}, known_case_ids=set())
    for message in ("会审 MY-RAIL-A 图纸 PD/ECRL/C/DS/AR/RFD/ARD001/00507 并列出工程量",
                    "Review drawing STA-A-101 and give the quantity take-off"):
        review, takeoff = SKILLS["drawing_review_qto"].plan(message, ctx)
        assert _REVIEW_QUESTION.search(review.query)
        assert _TAKEOFF_QUESTION.search(takeoff.query) and not _REVIEW_QUESTION.search(takeoff.query)
        assert ("00507" in takeoff.query) or ("STA-A-101" in takeoff.query)   # the drawing number is kept


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_examples_name_their_jurisdiction(lang):
    """An example without a project or country lets knowledge search cite another country's law."""
    markers = ("MY-RAIL-A", "ID-HWY-B", "SA-METRO-C", "马来西亚", "沙特", "Malaysia", "United Arab Emirates", "Saudi")
    for skill in SKILLS.values():
        assert any(m in skill.example[lang] for m in markers), (skill.id, skill.example[lang])
