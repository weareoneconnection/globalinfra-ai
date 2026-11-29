"""Multilingual reading, drawing review (图纸会审) and quantity takeoff (工程量计算).

Every PDF here is SYNTHETIC, generated in the test with PyMuPDF. No client or
tender drawing is used or committed; the drawing numbers below are invented.
"""
from __future__ import annotations

import csv
import io
import json
import math
import zipfile
from xml.etree import ElementTree

import fitz
import pytest

from app.drawing_lexicon import LEXICON_FILE, read_text
from app.drawing_review import SourceLine, _stated_clearances, check_dimension_chains
from app.country_knowledge import KNOWLEDGE_DATA_DIR

POINT_M_AT_1_100 = 0.0254 / 72 * 100


def _pdf(texts=(), rects=(), lines=(), size=(842, 595)) -> bytes:
    """SYNTHETIC drawing: ``texts`` are (x, y, text[, fontsize]) in PDF points."""
    document = fitz.open()
    page = document.new_page(width=size[0], height=size[1])
    for item in texts:
        x, y, text = item[:3]
        page.insert_text((x, y), text, fontsize=item[3] if len(item) > 3 else 8)
    for rect in rects:
        page.draw_rect(fitz.Rect(*rect), width=1)
    for start, end in lines:
        page.draw_line(fitz.Point(*start), fitz.Point(*end), width=1)
    payload = document.tobytes(garbage=4, deflate=True)
    document.close()
    return payload


def _upload(client, payload: bytes, filename: str = "synthetic-drawing.pdf") -> dict:
    response = client.post(
        "/drawings/analyze",
        data={"project_id": "1", "discipline": "architecture", "data_classification": "internal"},
        files={"file": (filename, payload, "application/pdf")},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _confirm(client, drawing_id: str, **payload) -> dict:
    response = client.post(f"/drawings/{drawing_id}/confirm", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _confirm_parameters(client, drawing_id: str, height: float = 3.0, thickness: float = 0.2) -> dict:
    return _confirm(client, drawing_id, unit="mm", scale="1:100", storey_height_m=height, wall_thickness_m=thickness)


def _geometry(body: dict, *, kind: str, start=None, rect=None) -> dict:
    for element in body["elements"]:
        properties = element["properties"]
        if kind == "LINE" and properties.get("geometry_type") == "LINE":
            if [round(value) for value in properties["line_start_points"]] == list(start):
                return element
        if kind == "RECT" and properties.get("geometry_type") == "RECTANGLE_FOOTPRINT":
            if [round(value) for value in properties["outline_points"][0]] == list(rect[:2]):
                return element
    raise AssertionError(f"geometry {kind} {start or rect} not found")


def _review(client, drawing_id: str, **payload) -> dict:
    response = client.post(f"/drawings/{drawing_id}/review", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _issues(review: dict, category: str) -> list[dict]:
    return [issue for issue in review["issues"] if issue["category"] == category]


def _check(review: dict, name: str) -> list[dict]:
    return [check for check in review["checks"] if check["check"] == name]


# ---------------------------------------------------------------------------
# 1. Multilingual reading
# ---------------------------------------------------------------------------

def test_english_note_reads_abbreviations_and_keeps_original():
    reading = read_text("190MM THK. CEMT/SAND BRICKWALL WITH 20MM THK. CEMT. PLASTER ON BOTH SIDES")
    assert reading["source_text"].startswith("190MM THK.")
    assert reading["status"] == "GLOSSARY_MATCHED"
    assert reading["unknown_terms"] == []
    assert "厚" in reading["zh"] and "砖墙" in reading["zh"] and "抹灰" in reading["zh"]
    # Values are evidence and pass through untouched.
    assert "190MM" in reading["zh"] and "20MM" in reading["zh"]
    assert {term["ref"] for term in reading["terms"]} >= {"DL-AB-0008", "DL-AB-0013"}
    assert reading["method"] == "GLOSSARY_TERM_GLOSS"
    assert "not a translation" in reading["boundary"]


@pytest.mark.parametrize("text,expected", [
    ("RC SLAB TYP U.N.O.", ["钢筋混凝土", "典型", "除另有注明外"]),
    ("BRC MESH", ["焊接钢筋网片"]),
    ("FFL. +3.300", ["完成面标高", "+3.300"]),
])
def test_drawing_abbreviations(text, expected):
    reading = read_text(text)
    for fragment in expected:
        assert fragment in reading["zh"], (text, reading["zh"])


def test_malay_indonesian_and_arabic_are_read_in_their_language():
    malay = read_text("BILIK SUIS DAN PINTU")
    assert malay["source_language"] == "ms" and "开关柜室" in malay["zh"] and "门" in malay["zh"]
    indonesian = read_text("denah lantai")
    assert indonesian["source_language"] == "id" and indonesian["zh"] == "平面图"
    arabic = read_text("غرفة المحول")
    assert arabic["source_language"] == "ar"
    assert "房间" in arabic["zh"] and "变压器" in arabic["zh"]


def test_unknown_term_is_flagged_not_guessed():
    reading = read_text("FLANGIBLE GUSSET PLATE TO DETAIL")
    assert reading["status"] == "NATIVE_REVIEW_REQUIRED"
    assert "FLANGIBLE" in reading["unknown_terms"] and "GUSSET" in reading["unknown_terms"]
    # The unknown word is shown verbatim in brackets, never replaced by a guess.
    assert "〔FLANGIBLE〕" in reading["zh"]
    assert "详图" in reading["zh"]


def test_identifiers_and_codes_are_not_glossed():
    assert read_text("PD/TST/C/DS/AR/ARD001/00100")["status"] == "IDENTIFIER"
    tagged = read_text("FD1 TW2 W01a")
    assert tagged["unknown_terms"] == [] and tagged["status"] == "NO_TERMS"


def test_lexicon_rows_are_governed():
    with (KNOWLEDGE_DATA_DIR / LEXICON_FILE).open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    assert len(rows) > 200
    assert len({row["id"] for row in rows}) == len(rows)
    assert all(row["zh"].strip() and row["en"].strip() for row in rows)
    assert all(row["review_status"] == "NATIVE_REVIEW_REQUIRED" for row in rows)
    assert all(row["kind"] in {"ABBREVIATION", "TERM"} for row in rows)
    assert {"FFL", "THK", "RC", "BRC", "TYP", "U.N.O."} - {row["abbr"] for row in rows} == {"U.N.O."}
    assert any(row["abbr"] == "UNO" for row in rows)


def test_detail_and_ask_show_original_and_chinese_side_by_side(client):
    body = _upload(client, _pdf(texts=[
        (60, 60, "DRAWING NO: PD/TST/C/DS/AR/ARD001/00300 01"),
        (60, 90, "SCALE: 1:100"),
        (60, 120, "190MM THK. CEMT/SAND BRICKWALL"),
    ]))
    readings = [row["evidence"]["reading"] for row in body["elements"] if row["evidence"].get("reading")]
    assert any("砖墙" in reading["zh"] and reading["source_text"].startswith("190MM") for reading in readings)
    # Vector geometry carries no words, so it carries no reading.
    assert all(
        row["evidence"].get("reading") is None
        for row in body["elements"] if row["extraction_method"] == "PDF_VECTOR_GEOMETRY"
    )
    answer = client.post(f"/drawings/{body['document']['id']}/ask", json={"question": "墙体材料尺寸是什么？"}).json()
    assert answer["grounded"] is True
    assert "190MM" in answer["answer"] and "中文术语释读" in answer["answer"]
    assert all(citation["reading"] is None or "zh" in citation["reading"] for citation in answer["citations"])


# ---------------------------------------------------------------------------
# 2. Drawing review
# ---------------------------------------------------------------------------

def _revision_table(rows):
    texts = [(600, 400, "Rev", 6), (630, 400, "Date", 6), (690, 400, "Description", 6)]
    for index, (rev, date, description) in enumerate(rows, start=1):
        texts += [(600, 400 + index * 12, rev, 6), (630, 400 + index * 12, f"{date} {description}", 6)]
    return texts


def test_title_block_revision_and_number_consistency(client):
    payload = _pdf(texts=[
        (600, 560, "DRAWING NO: PD/TST/C/DS/AR/ARD001/00100 02"),
        *_revision_table([("00", "01/01/2024", "FIRST ISSUE"), ("01", "01/02/2024", "REVISED")]),
    ])
    body = _upload(client, payload, filename="PD_TST_C_DS_AR_ARD001_00199.pdf")
    assert body["document"]["revision"] == "02"
    review = _review(client, body["document"]["id"])
    issues = _issues(review, "TITLE_BLOCK")
    titles = {issue["title"]: issue for issue in issues}
    stale = titles["Title-block revision is not the latest revision-history row"]
    assert stale["severity"] == "HIGH"
    assert all(item["page"] == 1 and len(item["bbox"]) == 4 and item["source_text"] for item in stale["evidence"])
    mismatch = titles["Drawing-number references disagree"]
    assert "PD/TST/C/DS/AR/ARD001/00199" in mismatch["finding"]
    assert any(item["evidence_kind"] == "UPLOAD_FILENAME" for item in mismatch["evidence"])


def test_title_block_passes_when_revision_matches_history(client):
    body = _upload(client, _pdf(texts=[
        (600, 560, "DRAWING NO: PD/TST/C/DS/AR/ARD001/00101 01"),
        *_revision_table([("00", "01/01/2024", "FIRST ISSUE"), ("01", "01/02/2024", "REVISED")]),
    ]), filename="PD_TST_C_DS_AR_ARD001_00101.pdf")
    review = _review(client, body["document"]["id"])
    assert _issues(review, "TITLE_BLOCK") == []
    assert _check(review, "TITLE_BLOCK")[0]["status"] == "PASSED"


def test_dimension_chain_that_does_not_close_is_raised(client):
    body = _upload(client, _pdf(texts=[
        (100, 300, "3000"), (160, 300, "3000"), (220, 300, "4000"), (160, 288, "10500"),
        (100, 450, "2000"), (160, 450, "2500"), (130, 438, "4500"),
    ]))
    review = _review(client, body["document"]["id"])
    [issue] = _issues(review, "DIMENSION_CHAIN")
    assert issue["severity"] == "MEDIUM" and issue["state"] == "DRAFT_REQUIRES_ENGINEER_REVIEW"
    assert issue["measurements"] == {"segments": [3000, 3000, 4000], "segment_sum": 10000, "overall": 10500, "difference": 500}
    assert {item["source_text"] for item in issue["evidence"]} == {"3000", "4000", "10500"}
    check = _check(review, "DIMENSION_CHAIN")[0]
    assert check["checked_count"] == 2 and check["closed_count"] == 1


def test_dimension_chain_ignores_offset_overall_text():
    # An overall that is not centred on the chain may belong to another dimension line.
    lines = [SourceLine(1, value, (x, 0.5, x + 0.02, 0.51)) for x, value in ((0.1, "3000"), (0.17, "3000"), (0.24, "4000"))]
    lines.append(SourceLine(1, "10500", (0.25, 0.48, 0.28, 0.49)))
    _, issues = check_dimension_chains({"document": {"id": "SYN"}}, lines)
    assert issues == []


def test_plan_tags_against_door_schedule(client):
    body = _upload(client, _pdf(texts=[
        (600, 80, "DOOR SCHEDULE"),
        (600, 100, "D1", 6), (625, 100, "900 X 2100", 6), (680, 100, "TIMBER DOOR", 6),
        (600, 112, "D2", 6), (625, 112, "1500 X 2400", 6), (680, 112, "STEEL DOOR", 6),
        (100, 300, "D1"), (200, 300, "D1"), (300, 300, "D3"),
    ]))
    review = _review(client, body["document"]["id"])
    issues = {issue["title"]: issue for issue in _issues(review, "SCHEDULE_TAGS")}
    assert issues["Plan tag D3 has no schedule row"]["severity"] == "MEDIUM"
    assert issues["Schedule item D2 is not tagged on the plan"]["severity"] == "LOW"
    assert not any("D1" in title for title in issues)
    check = _check(review, "SCHEDULE_TAGS")[0]
    assert check["plan_tag_counts"] == {"D1": 2, "D3": 1}


def test_room_names_against_room_schedule(client):
    body = _upload(client, _pdf(texts=[
        (600, 100, "ROOM SCHEDULE"), (600, 115, "STORE ROOM"), (600, 127, "PUMP ROOM"),
        (100, 300, "STORE ROOM"), (250, 300, "CONTROL ROOM"),
    ]))
    review = _review(client, body["document"]["id"])
    issues = {issue["title"]: issue["severity"] for issue in _issues(review, "ROOM_SCHEDULE")}
    assert issues == {
        "Room 'PUMP ROOM' in the schedule is not labelled on the plan": "MEDIUM",
        "Plan room 'CONTROL ROOM' is missing from the room schedule": "LOW",
    }


def _levels_pdf() -> bytes:
    return _pdf(texts=[
        (100, 100, "FFL +0.150"), (200, 100, "FFL +0.150"), (300, 100, "FFL +0.150"), (400, 100, "FFL +0.100"),
        (500, 100, "FFL. +3.300 (H)"),
        (100, 200, "GROUND FLOOR PLAN"),
        (100, 300, "FFL +4.150"), (200, 300, "FFL +4.150"),
        (100, 400, "FIRST FLOOR PLAN"),
    ])


def test_levels_flag_small_steps_and_storey_height_mismatch(client):
    body = _upload(client, _levels_pdf())
    drawing_id = body["document"]["id"]
    review = _review(client, drawing_id)
    [step] = _issues(review, "LEVELS")
    assert step["severity"] == "LOW" and step["measurements"]["step_mm"] == -50
    check = _check(review, "LEVELS")[0]
    assert check["ffl_differences_m"] == [4.0]
    assert "+3.300" not in check["detail"]  # (H) opening notes are not floor levels
    _confirm_parameters(client, drawing_id, height=4.2)
    mismatch = [issue for issue in _issues(_review(client, drawing_id), "LEVELS") if issue["severity"] == "MEDIUM"]
    assert mismatch and mismatch[0]["measurements"] == {"ffl_difference_m": 4.0, "confirmed_storey_height_m": 4.2}
    assert any(item.get("element_id") for item in mismatch[0]["evidence"])
    _confirm_parameters(client, drawing_id, height=4.0)
    assert [issue["severity"] for issue in _issues(_review(client, drawing_id), "LEVELS")] == ["LOW"]


def test_stated_clearance_note_parsing():
    rules = _stated_clearances([
        SourceLine(1, "CLEAR DISTANCE TO TRANSFORMER = ≥600mm", (0.1, 0.1, 0.2, 0.11)),
        SourceLine(1, "MIN. 1000MM CLEARANCE TO SWITCHGEAR", (0.1, 0.2, 0.2, 0.21)),
    ])
    assert {(rule["target"], rule["required_m"]) for rule in rules} == {("TRANSFORMER", 0.6), ("SWITCHGEAR", 1.0)}


def _clearance_drawing(client, wall_x: float) -> tuple[str, dict]:
    body = _upload(client, _pdf(
        texts=[(400, 500, "CLEARANCE TO TRANSFORMER: 600MM")],
        rects=[(100, 100, 160, 140)],
        lines=[((wall_x, 80), (wall_x, 200))],
    ))
    return body["document"]["id"], body


def test_clearance_is_blocked_until_geometry_and_scale_are_confirmed(client):
    drawing_id, body = _clearance_drawing(client, 170)
    [check] = _check(_review(client, drawing_id), "STATED_CLEARANCE")
    assert check["status"] == "BLOCKED" and check["blocked_reason"] == "SCALE_NOT_CONFIRMED"
    _confirm_parameters(client, drawing_id)
    [check] = _check(_review(client, drawing_id), "STATED_CLEARANCE")
    assert check["blocked_reason"] == "TARGET_GEOMETRY_NOT_CONFIRMED"
    # A footprint named as the enclosing room is not the equipment itself.
    rect = _geometry(body, kind="RECT", rect=(100, 100))
    _confirm(client, drawing_id, field=rect["id"], value="TRANSFORMER ROOM")
    [check] = _check(_review(client, drawing_id), "STATED_CLEARANCE")
    assert check["blocked_reason"] == "TARGET_GEOMETRY_NOT_CONFIRMED"


@pytest.mark.parametrize("wall_x,expected", [(170, "ISSUES"), (180, "PASSED")])
def test_clearance_checked_against_confirmed_geometry(client, wall_x, expected):
    drawing_id, body = _clearance_drawing(client, wall_x)
    _confirm_parameters(client, drawing_id)
    _confirm(client, drawing_id, field=_geometry(body, kind="RECT", rect=(100, 100))["id"], value="TRANSFORMER T1")
    _confirm(client, drawing_id, field=_geometry(body, kind="LINE", start=(wall_x, 80))["id"], value="Wall W1")
    review = _review(client, drawing_id)
    [check] = _check(review, "STATED_CLEARANCE")
    assert check["status"] == expected
    measured = (wall_x - 160) * POINT_M_AT_1_100
    assert check["measurements"]["measured_m"] == pytest.approx(measured, abs=0.002)
    assert "checked against the stated note" in check["detail"]
    issues = _issues(review, "STATED_CLEARANCE")
    if expected == "ISSUES":
        [issue] = issues
        assert issue["severity"] == "HIGH" and issue["basis"] == "STATED_NOTE"
        kinds = {item["evidence_kind"] for item in issue["evidence"]}
        assert kinds == {"EXTRACTED_TEXT", "CONFIRMED_ELEMENT"}
        assert "needs engineer confirmation" in issue["finding"]
    else:
        assert issues == []


def test_note_wall_thickness_against_confirmed_parameter(client):
    body = _upload(client, _pdf(texts=[(60, 60, "190MM THK. CEMT/SAND BRICKWALL")]))
    drawing_id = body["document"]["id"]
    assert _check(_review(client, drawing_id), "NOTE_PARAMETERS")[0]["status"] == "BLOCKED"
    _confirm_parameters(client, drawing_id, thickness=0.2)
    [issue] = _issues(_review(client, drawing_id), "NOTE_PARAMETERS")
    assert issue["measurements"] == {"confirmed_m": 0.2, "stated_m": [0.19]}
    _confirm_parameters(client, drawing_id, thickness=0.19)
    assert _check(_review(client, drawing_id), "NOTE_PARAMETERS")[0]["status"] == "PASSED"


def _revision_pdf(revision: str, d1_size: str, span: str) -> bytes:
    return _pdf(texts=[
        (600, 560, f"DRAWING NO: PD/TST/C/DS/AR/ARD001/00200 {revision}"),
        (600, 80, "DOOR SCHEDULE"),
        (600, 100, "D1", 6), (625, 100, d1_size, 6), (680, 100, "TIMBER DOOR", 6),
        (100, 300, "D1"), (100, 400, span),
    ])


def test_revision_diff_between_two_uploads(client):
    old = _upload(client, _revision_pdf("01", "900 X 2100", "4500"))["document"]
    new = _upload(client, _revision_pdf("02", "1000 X 2100", "4800"))["document"]
    review = _review(client, new["id"], compare_to_drawing_id=old["id"])
    diff = review["revision_diff"]
    assert diff["base_revision"] == "01" and diff["revision"] == "02"
    assert "4800" in {line["source_text"] for line in diff["added_lines"]}
    assert "4500" in {line["source_text"] for line in diff["removed_lines"]}
    assert {line["drawing_id"] for line in diff["added_lines"]} == {new["id"]}
    [changed] = _issues(review, "REVISION_DIFF")
    assert changed["title"] == "Schedule row D1 changed"
    assert {item["drawing_id"] for item in changed["evidence"]} == {new["id"], old["id"]}


def test_revision_diff_flags_same_revision_with_different_content(client):
    first = _upload(client, _revision_pdf("03", "900 X 2100", "4500"))["document"]
    second = _upload(client, _revision_pdf("03", "900 X 2100", "4600"))["document"]
    review = _review(client, second["id"], compare_to_drawing_id=first["id"])
    assert any(issue["severity"] == "HIGH" and issue["title"] == "Same revision letter, different content"
               for issue in _issues(review, "REVISION_DIFF"))


def test_revision_diff_requires_same_drawing_number(client):
    first = _upload(client, _revision_pdf("01", "900 X 2100", "4500"))["document"]
    other = _upload(client, _pdf(texts=[(600, 560, "DRAWING NO: PD/TST/C/DS/AR/ARD001/00999 01")]))["document"]
    response = client.post(f"/drawings/{other['id']}/review", json={"compare_to_drawing_id": first["id"]})
    assert response.status_code == 422
    assert client.post(f"/drawings/{first['id']}/review", json={"compare_to_drawing_id": "DRW-NOPE"}).status_code == 404


def test_review_issues_are_drafts_with_unsent_rfis(client):
    body = _upload(client, _pdf(texts=[
        (100, 300, "3000"), (160, 300, "3000"), (220, 300, "4000"), (160, 288, "10500"),
    ]))
    review = _review(client, body["document"]["id"])
    assert review["state"] == "DRAFT_REQUIRES_ENGINEER_REVIEW"
    assert "NOT_FOR_CONSTRUCTION" in review["label"]
    assert "not a code-compliance assessment" in review["boundary"]
    for issue in review["issues"]:
        assert issue["state"] == "DRAFT_REQUIRES_ENGINEER_REVIEW"
        assert issue["id"].startswith("DRI-") and issue["suggested_question"] and issue["suggested_question_zh"]
        if issue["severity"] != "INFO":
            assert issue["rfi_draft"]["status"] == "DRAFT_PENDING_HUMAN_APPROVAL"
            assert issue["rfi_draft"]["send_enabled"] is False
            assert issue["rfi_draft"]["text"].startswith("RFI DRAFT - NOT SENT")
    lowered = json.dumps(review).lower()
    assert "complies with" not in lowered and "is compliant" not in lowered
    # Deterministic: same inputs, same issue ids and fingerprint.
    again = _review(client, body["document"]["id"])
    assert again["review_fingerprint"] == review["review_fingerprint"]
    assert [issue["id"] for issue in again["issues"]] == [issue["id"] for issue in review["issues"]]
    without = _review(client, body["document"]["id"], include_rfi_drafts=False)
    assert all("rfi_draft" not in issue for issue in without["issues"])


def test_review_is_tenant_scoped(client):
    from app.main import app
    from app.security import Principal, get_principal

    body = _upload(client, _pdf(texts=[(60, 60, "GRID A")]))
    app.dependency_overrides[get_principal] = lambda: Principal(
        subject="outsider", organization_id="another-org", roles=frozenset({"engineer"}), project_ids=frozenset(),
    )
    try:
        assert client.post(f"/drawings/{body['document']['id']}/review", json={}).status_code == 404
        assert client.get(f"/drawings/{body['document']['id']}/takeoff").status_code == 404
    finally:
        app.dependency_overrides.pop(get_principal, None)


# ---------------------------------------------------------------------------
# 3. Quantity takeoff
# ---------------------------------------------------------------------------

def _takeoff_pdf() -> bytes:
    return _pdf(
        texts=[
            (600, 80, "DOOR SCHEDULE"),
            (600, 100, "D1", 6), (625, 100, "900 X 2100", 6), (680, 100, "TIMBER DOOR", 6),
            (330, 380, "D1"), (450, 470, "D1"),
        ],
        rects=[(300, 350, 400, 400)],
        lines=[((300, 450), (500, 450)), ((520, 450), (560, 450))],
    )


def _lines(takeoff: dict) -> dict[str, dict]:
    return {line["item"]: line for line in takeoff["lines"]}


def test_takeoff_blocks_every_line_without_confirmations(client):
    drawing_id = _upload(client, _takeoff_pdf())["document"]["id"]
    takeoff = client.get(f"/drawings/{drawing_id}/takeoff").json()
    assert takeoff["summary"]["computed"] == 0
    lines = _lines(takeoff)
    assert lines["A"]["blocked_reason"] == "NO_CONFIRMED_ROOM_FOOTPRINT"
    assert lines["B"]["blocked_reason"] == "NO_CONFIRMED_WALL_LINE"
    assert "STOREY_HEIGHT_NOT_CONFIRMED" in lines["C"]["blocked_reason"]
    assert "WALL_THICKNESS_NOT_CONFIRMED" in lines["C"]["blocked_reason"]
    assert lines["E.1"]["blocked_reason"] == "SCHEDULE_ROW_NOT_CONFIRMED"
    assert all(line["quantity"] is None for line in takeoff["lines"])
    assert "NOT_FOR_CONSTRUCTION" in takeoff["label"]


def test_takeoff_from_confirmed_geometry_and_parameters(client):
    body = _upload(client, _takeoff_pdf())
    drawing_id = body["document"]["id"]
    _confirm_parameters(client, drawing_id, height=3.0, thickness=0.2)
    _confirm(client, drawing_id, field=_geometry(body, kind="RECT", rect=(300, 350))["id"], value="STORE ROOM")
    _confirm(client, drawing_id, field=_geometry(body, kind="LINE", start=(300, 450))["id"], value="Wall W1")
    opening = _geometry(body, kind="LINE", start=(520, 450))
    _confirm(client, drawing_id, field=opening["id"], value="D1")
    takeoff = client.get(f"/drawings/{drawing_id}/takeoff").json()
    lines = _lines(takeoff)
    f = POINT_M_AT_1_100
    assert lines["A.1"]["quantity"] == pytest.approx(100 * 50 * f * f, abs=0.002)
    assert lines["A.1"]["unit"] == "m²" and "STORE ROOM" in lines["A.1"]["description"]
    # The line confirmed as opening D1 is not a wall run.
    assert lines["B.T"]["quantity"] == pytest.approx(200 * f, abs=0.002)
    assert lines["B.T"]["inputs"]["wall_count"] == 1
    assert lines["C"]["quantity"] == pytest.approx(200 * f * 3.0 * 0.2, abs=0.002)
    assert lines["C"]["inputs"] == {"wall_length_m": round(200 * f, 3), "storey_height_m": 3.0, "wall_thickness_m": 0.2}
    assert lines["D.1"]["quantity"] == pytest.approx(2 * 200 * f * 3.0, abs=0.002)
    # Opening deduction is blocked until its schedule row is confirmed.
    assert lines["D.2"]["blocked_reason"] == "SCHEDULE_ROW_NOT_CONFIRMED"
    assert lines["D.T"]["quantity"] == lines["D.1"]["quantity"]
    assert lines["E.1"]["status"] == "BLOCKED"

    row = next(item for item in body["elements"] if item["properties"].get("row_code") == "D1")
    _confirm(client, drawing_id, field=row["id"], value=row["value"])
    lines = _lines(client.get(f"/drawings/{drawing_id}/takeoff").json())
    assert lines["D.2"]["quantity"] == pytest.approx(-2 * 0.9 * 2.1, abs=0.001)
    assert lines["D.T"]["quantity"] == pytest.approx(2 * 200 * f * 3.0 - 3.78, abs=0.002)
    assert lines["D.T"]["description"].endswith("net")
    assert lines["E.1"]["quantity"] == 2 and lines["E.1"]["basis"] == "PLAN_TAG_OCCURRENCES"
    for line in lines.values():
        if line["status"] == "COMPUTED":
            assert line["formula"] and line["inputs"] is not None
            assert line["citations"] and all(citation.get("page") == 1 for citation in line["citations"])
            assert line["description_zh"]


def test_takeoff_warns_on_parallel_faces_of_one_wall(client):
    body = _upload(client, _pdf(lines=[((100, 500), (300, 500)), ((100, 505), (300, 505))]))
    drawing_id = body["document"]["id"]
    _confirm_parameters(client, drawing_id)
    for y in (500, 505):
        _confirm(client, drawing_id, field=_geometry(body, kind="LINE", start=(100, y))["id"], value=f"Wall face {y}")
    takeoff = client.get(f"/drawings/{drawing_id}/takeoff").json()
    assert any(warning["code"] == "POSSIBLE_DOUBLE_COUNTED_WALL" for warning in takeoff["warnings"])


def test_bq_export_csv_and_xlsx(client):
    body = _upload(client, _takeoff_pdf())
    drawing_id = body["document"]["id"]
    _confirm_parameters(client, drawing_id)
    _confirm(client, drawing_id, field=_geometry(body, kind="LINE", start=(300, 450))["id"], value="Wall W1")
    response = client.get(f"/drawings/{drawing_id}/takeoff/export?format=csv")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    assert response.headers["x-globalinfra-label"] == "DRAFT_NOT_FOR_CONSTRUCTION"
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    header = rows.index(["Item", "Description", "Description (ZH)", "Unit", "Quantity", "Status", "Formula", "Source"])
    items = {row[0]: row for row in rows[header + 1:]}
    assert items["C"][5] == "COMPUTED" and float(items["C"][4]) > 0
    assert items["A"][5].startswith("BLOCKED")
    assert "NOT_FOR_CONSTRUCTION" in "".join(rows[1])

    xlsx = client.get(f"/drawings/{drawing_id}/takeoff/export?format=xlsx")
    assert xlsx.status_code == 200
    assert xlsx.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    with zipfile.ZipFile(io.BytesIO(xlsx.content)) as archive:
        assert {"[Content_Types].xml", "xl/workbook.xml", "xl/worksheets/sheet1.xml"} <= set(archive.namelist())
        sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    namespace = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    texts = [node.text for node in sheet.iterfind(".//m:t", namespace)]
    numbers = [float(node.text) for node in sheet.iterfind(".//m:v", namespace)]
    assert "Item" in texts and any("NOT_FOR_CONSTRUCTION" in (text or "") for text in texts)
    assert any(math.isclose(number, round(200 * POINT_M_AT_1_100 * 3.0 * 0.2, 3)) for number in numbers)


def test_assistant_answers_review_and_takeoff_questions(client):
    body = _upload(client, _takeoff_pdf())
    drawing_id = body["document"]["id"]
    review = client.post(f"/drawings/{drawing_id}/ask", json={"question": "请对这张图做图纸会审"}).json()
    assert review["answer"].startswith("图纸会审草稿") and "不构成规范符合性结论" in review["answer"]
    assert "review" in review
    takeoff = client.post(f"/drawings/{drawing_id}/ask", json={"question": "What is the masonry quantity?"}).json()
    assert takeoff["answer"].startswith("Quantity takeoff draft") and "not estimated" in takeoff["answer"]
    assert takeoff["grounded"] is False


# ---------------------------------------------------------------------------
# 4. Room outlines stitched from separate wall lines (SYNTHETIC drawings)
# ---------------------------------------------------------------------------

def _wall_plan_pdf(label: str | None = "STORE ROOM", second_label: str | None = None) -> bytes:
    """SYNTHETIC plan: a 200 x 150 pt room drawn CAD-style from loose double lines.

    The top wall has a door opening closed by jamb caps (x 260-300), the left
    wall is interrupted by an undrawn column (y 210-230), and thin dimension /
    leader lines sit inside the room on a different stroke layer.
    """
    walls = [
        # top wall, door opening between the caps at x=260 and x=300
        ((194, 144), (260, 144)), ((300, 144), (406, 144)),
        ((200, 150), (260, 150)), ((300, 150), (400, 150)),
        ((260, 144), (260, 150)), ((300, 144), (300, 150)),
        # left wall with a column gap
        ((194, 144), (194, 210)), ((194, 230), (194, 306)),
        ((200, 150), (200, 210)), ((200, 230), (200, 300)),
        # right and bottom walls
        ((406, 144), (406, 306)), ((400, 150), (400, 300)),
        ((194, 306), (406, 306)), ((200, 300), (400, 300)),
    ]
    document = fitz.open()
    page = document.new_page(width=842, height=595)
    for start, end in walls:
        page.draw_line(fitz.Point(*start), fitz.Point(*end), width=0.8)
    # Annotation layer: a dimension line across the room and a leader.
    page.draw_line(fitz.Point(220, 280), fitz.Point(380, 280), width=0.2)
    page.draw_line(fitz.Point(250, 250), fitz.Point(350, 200), width=0.2)
    if label:
        page.insert_text((270, 230), label, fontsize=8)
    if second_label:
        page.insert_text((330, 190), second_label, fontsize=8)
    page.insert_text((600, 560), "SYNTHETIC TEST DRAWING", fontsize=6)
    payload = document.tobytes(garbage=4, deflate=True)
    document.close()
    return payload


def _stitched(body: dict) -> list[dict]:
    return [item for item in body["elements"] if item["label"] == "stitched outline candidate"]


def test_stitched_outline_closes_room_across_opening_and_column_gap(client):
    body = _upload(client, _wall_plan_pdf())
    [outline] = _stitched(body)
    properties = outline["properties"]
    assert outline["type"] == "SPACE" and outline["state"] == "INFERRED"
    assert outline["extraction_method"] == "PDF_VECTOR_GEOMETRY"
    assert properties["semantic_boundary"] == "CANDIDATE_NOT_CONFIRMED"
    assert properties["geometry_type"] == "POLYGON_FOOTPRINT"
    # Inner faces of the walls: 200 x 150 pt, not the outer faces or a leak.
    assert properties["source_area_points2"] == pytest.approx(200 * 150, rel=0.01)
    assert sorted(map(tuple, properties["outline_points"])) == pytest.approx(
        sorted([(200, 150), (400, 150), (400, 300), (200, 300)]), abs=1
    )
    stitch = properties["stitch"]
    assert stitch["labels"] == ["STORE ROOM"]
    assert stitch["wall_layer"]["stroke_width"] == 0.8
    # The door opening and the column gap are inferred closures and say so.
    assert stitch["inferred_boundary_edges"] >= 2
    assert "OUTLINE_USES_INFERRED_CLOSURES" in stitch["warnings"]
    assert "requires human confirmation" in properties["source_text"]


def test_stitched_outline_needs_a_room_label(client):
    assert _stitched(_upload(client, _wall_plan_pdf(label=None))) == []


def test_stitched_outline_warns_when_labels_share_a_face(client):
    [outline] = _stitched(_upload(client, _wall_plan_pdf(second_label="TOILET")))
    stitch = outline["properties"]["stitch"]
    assert sorted(stitch["labels"]) == ["STORE ROOM", "TOILET"]
    assert "MULTIPLE_SPACE_LABELS_MAY_MERGE_SPACES" in stitch["warnings"]


def test_stitched_outline_counts_only_after_confirmation(client):
    body = _upload(client, _wall_plan_pdf())
    drawing_id = body["document"]["id"]
    _confirm_parameters(client, drawing_id)
    lines = _lines(client.get(f"/drawings/{drawing_id}/takeoff").json())
    assert lines["A"]["blocked_reason"] == "NO_CONFIRMED_ROOM_FOOTPRINT"
    [outline] = _stitched(body)
    _confirm(client, drawing_id, field=outline["id"], value="STORE ROOM")
    lines = _lines(client.get(f"/drawings/{drawing_id}/takeoff").json())
    f = POINT_M_AT_1_100
    assert lines["A.1"]["quantity"] == pytest.approx(200 * 150 * f * f, rel=0.01)
    assert "STORE ROOM" in lines["A.1"]["description"]
