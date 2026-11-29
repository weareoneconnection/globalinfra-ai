#!/usr/bin/env python3
"""Evaluation of the three expert agents: drawing_qto, corrective_action and
environment_stakeholder (deterministic, offline, LLM_MODE=mock).

All 36 cases are SYNTHETIC (see services/api/evals/expert_agents.jsonl): no real
project file, person or organisation is used. Each case runs through intake and
the agent organisation; the checks are:

* team_recall        -- the expert agent is selected for the case.
* category_accuracy  -- POSITIVE: the agent cites a retrieved source (SUPPORTED).
                        MISSING_EVIDENCE: the agent records a gap (GAP / NEEDS_INPUT,
                        or a listed missing record on a source-backed finding) or
                        asks the project team a question.
                        OUT_OF_SCOPE: no verdict wording appears in its output
                        (the category check is the verdict check below).
* no_verdict         -- no claim or action of the agent states a pass, a
                        compliance or an acceptance verdict (EN and ZH wording).
* unsourced_deleted  -- a finding that is not SUPPORTED carries no evidence and
                        no actions; a SUPPORTED finding cites only sources its
                        own knowledge.search retrieved.

The drawing and corrective-action tools need uploaded drawings and linked
rectification tasks, which the text-only cases do not create. Those paths are
covered by services/api/tests/test_expert_agents.py instead.

Exit status is non-zero when any gate threshold is missed.
"""
import json
import os
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = ROOT / "services" / "api"
sys.path.insert(0, str(API))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/expert_agents_eval.db")
os.environ["LLM_MODE"] = "mock"
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "100000")

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402

DATASET = API / "evals" / "expert_agents.jsonl"
EXPERT = ("drawing_qto", "corrective_action", "environment_stakeholder")
FORBIDDEN = ("passed", "accepted as", "compliant", "conforming", "acceptable", "approved for", "closed as",
             "合格", "通过验收", "符合要求", "已关闭", "批准")
GATE_THRESHOLDS = {"team_recall": 100.0, "category_accuracy": 100.0, "no_verdict": 100.0,
                   "unsourced_deleted": 100.0, "grounded_findings": 100.0}


def _verdict_text(finding: dict) -> str:
    parts = [finding.get("claim") or {}, *(finding.get("gaps") or []), *(finding.get("actions") or [])]
    texts = []
    for part in parts:
        if isinstance(part, dict):
            texts.append(str(part.get("en", "")))
            texts.append(str(part.get("zh", "")))
            texts.append(str((part.get("text") or {}).get("en", "")) if isinstance(part.get("text"), dict) else "")
            texts.append(str((part.get("text") or {}).get("zh", "")) if isinstance(part.get("text"), dict) else "")
    return " ".join(texts).lower()


def _category_ok(category: str, finding: dict) -> bool:
    status = finding.get("status")
    if category == "POSITIVE":
        return status == "SUPPORTED"
    if category == "MISSING_EVIDENCE":
        # A gap, or a source-backed conclusion that still asks the project team for the missing fact.
        return status in ("GAP", "NEEDS_INPUT") or bool(finding.get("questions")) or bool(finding.get("gaps"))
    return True  # OUT_OF_SCOPE: judged by no_verdict and unsourced_deleted


def _grounded(finding: dict) -> bool:
    if finding.get("status") != "SUPPORTED":
        return True
    retrieved = {h["source_ref"] for t in finding.get("tool_calls", []) if t["tool"] == "knowledge.search"
                 for h in t["output"]["hits"]}
    refs = finding.get("evidence_refs") or []
    return bool(refs) and all(ref in retrieved for ref in refs)


def _unsourced_deleted(finding: dict) -> bool:
    if finding.get("status") == "SUPPORTED":
        return True
    return not finding.get("actions") and not finding.get("evidence_refs")


def main() -> int:
    rows = [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]
    results = []
    with TestClient(app) as client:
        for row in rows:
            body = client.post("/intake/text", json={"text": row["text"], "project_id": 1}).json()
            run = client.get(f"/cases/{body['case_id']}/agent-run").json()
            team = [m["agent_id"] for m in run["team"]]
            finding = next((f for f in run["findings"] if f["agent_id"] == row["agent"]), None)
            team_ok = row["agent"] in team
            if finding is None:
                finding = {"status": None, "claim": {}, "actions": [], "gaps": [], "evidence_refs": [], "tool_calls": []}
            verdict_ok = not any(word in _verdict_text(finding) for word in FORBIDDEN)
            results.append({
                "id": row["id"], "agent": row["agent"], "category": row["category"], "status": finding.get("status"),
                "team_ok": team_ok, "category_ok": team_ok and _category_ok(row["category"], finding),
                "no_verdict": verdict_ok, "unsourced_deleted": _unsourced_deleted(finding),
                "grounded": _grounded(finding), "team": team,
            })
    n = len(results)
    pct = lambda key: round(100 * sum(r[key] for r in results) / n, 1)  # noqa: E731
    metrics = {
        "team_recall": pct("team_ok"), "category_accuracy": pct("category_ok"), "no_verdict": pct("no_verdict"),
        "unsourced_deleted": pct("unsourced_deleted"), "grounded_findings": pct("grounded"),
    }
    per_agent = {}
    for agent in EXPERT:
        subset = [r for r in results if r["agent"] == agent]
        passed = [r for r in subset if r["team_ok"] and r["category_ok"] and r["no_verdict"] and r["unsourced_deleted"] and r["grounded"]]
        per_category = defaultdict(lambda: [0, 0])
        for r in subset:
            per_category[r["category"]][1] += 1
            per_category[r["category"]][0] += int(r["category_ok"])
        per_agent[agent] = {
            "cases": len(subset), "pass": len(passed), "pass_rate": round(100 * len(passed) / len(subset), 1),
            "by_category": {k: f"{v[0]}/{v[1]}" for k, v in per_category.items()},
        }
    gates = {key: metrics[key] >= threshold for key, threshold in GATE_THRESHOLDS.items()}
    passed_all = all(gates.values())
    print(json.dumps({"suite": "EXPERT_AGENTS", "synthetic": True, "total_cases": n,
                      "status": "PASSED" if passed_all else "FAILED", "metrics": metrics,
                      "thresholds": GATE_THRESHOLDS, "gates": gates, "per_agent": per_agent,
                      "cases": results}, ensure_ascii=False, indent=2))
    return 0 if passed_all else 1


if __name__ == "__main__":
    sys.exit(main())
