"""Deterministic drawing review (图纸会审) over extracted, evidence-bound drawing text.

Every check reads only what the sheet itself states (title block, dimension
strings, schedules, level tags, written notes) plus the geometry and
parameters an engineer has confirmed.  Each issue cites page, bbox and source
text and is born ``DRAFT_REQUIRES_ENGINEER_REVIEW``.

Boundaries, enforced by construction:

* no code-compliance claim -- a clearance is "checked against the stated
  note", never "compliant with" a standard;
* no inferred geometry -- clearance needs confirmed, named footprints and a
  confirmed scale, otherwise the check is reported ``BLOCKED`` with a reason;
* RFI drafts are text only; nothing in this module can send them.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Iterable, Sequence

from .drawing_lexicon import read_text

REVIEW_STATE = "DRAFT_REQUIRES_ENGINEER_REVIEW"
REVIEW_VERSION = "globalinfra.drawing-review.v1"
REVIEW_BOUNDARY = (
    "Deterministic consistency checks against the drawing's own title block, dimensions, schedules, "
    "levels and stated notes, plus engineer-confirmed geometry. This is not a code-compliance assessment; "
    "every issue is a draft that needs engineer confirmation before it is raised."
)
REVIEW_BOUNDARY_ZH = (
    "仅对图纸自身的图签、尺寸、门窗表、标高和文字说明，以及工程师已确认的几何做确定性一致性检查；"
    "不构成规范符合性结论。每条问题均为草稿，须工程师确认后才能提出。"
)
SEVERITIES = ("HIGH", "MEDIUM", "LOW", "INFO")
MAX_EVIDENCE_PER_ISSUE = 12
MAX_DIFF_LINES = 200

_NUMERIC_ONLY = re.compile(r"^\d{3,6}$")
_TAG = re.compile(r"^([A-Z]{1,3})(\d{1,2}[a-z]?)$")
_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b")
_DRAWING_CODE = re.compile(r"\b(PD(?:[/_][A-Z0-9-]{1,24}){5,10})\b", re.I)
_FFL = re.compile(r"\bFFL\b\.?\s*([+\-−]?\s*\d+(?:\.\d+)?)\s*(\(H\))?", re.I)
_VIEW_TITLE = re.compile(r"^\s*\d{0,2}\s*[A-Z][A-Z \-]*(?:FLOOR|ROOF|BASEMENT|LEVEL|MEZZANINE)\s+PLAN\b", re.I)
_CLEARANCE = re.compile(
    r"\bCLEAR(?:ANCE|\s+DISTANCE)\s+(?:TO|FROM)\s+(?:THE\s+)?([A-Z][A-Z \-]{2,40}?)\s*"
    r"(?:=|:|SHALL\s+BE|OF|IS)?\s*(?:=|≥|>=|MIN(?:IMUM)?\.?|NOT\s+LESS\s+THAN|AT\s+LEAST)?\s*"
    r"(?:=|≥|>=)?\s*(\d+(?:\.\d+)?)\s*(MM|M)\b",
    re.I,
)
_MIN_CLEARANCE = re.compile(
    r"\bMIN(?:IMUM)?\.?\s+(\d+(?:\.\d+)?)\s*(MM|M)\s+CLEAR(?:ANCE)?\s+(?:TO|FROM|AROUND)\s+(?:THE\s+)?([A-Z][A-Z \-]{2,40})",
    re.I,
)
_WALL_THICKNESS_NOTE = re.compile(
    r"\b(\d{2,3})\s*MM\s*THK\.?\s*(?:[A-Z/.]+\s+){0,3}?(BRICK\s*WALL|BRICKWALL|BLOCK\s*WALL|BLOCKWORK|MASONRY|WALL)",
    re.I,
)
_ENCLOSURE_WORDS = re.compile(r"\b(?:ROOM|AREA|BAY|YARD|SPACE|ENCLOSURE|COMPOUND|BILIK|RUANG)\b|室|房|间", re.I)
_ROOM_SCHEDULE_TITLE = re.compile(r"\b(?:ROOM|AREA|FINISH(?:ES)?)\s+SCHEDULE\b|\bROOM\s+DATA\b|房间表", re.I)
_ROOM_WORDS = re.compile(r"\b(?:ROOM|STORE|TOILET|OFFICE|CELLAR|CORRIDOR|LOBBY|KITCHEN|PANTRY|BILIK|TANDAS)\b|房|室", re.I)
_SCHEDULE_HEADER_WORDS = frozenset({
    "ROOM", "ROOM NAME", "NAME", "NO", "NO.", "AREA", "FINISH", "FINISHES", "FLOOR", "WALL",
    "CEILING", "SKIRTING", "REMARKS", "TYPE", "SIZE", "DESCRIPTIONS", "DESCRIPTION",
})


@dataclass(frozen=True)
class SourceLine:
    """One extracted text line with normalized page coordinates."""

    page: int
    text: str
    bbox: tuple[float, float, float, float]

    @property
    def xc(self) -> float:
        return (self.bbox[0] + self.bbox[2]) / 2

    @property
    def yc(self) -> float:
        return (self.bbox[1] + self.bbox[3]) / 2

    @property
    def vertical(self) -> bool:
        return (self.bbox[3] - self.bbox[1]) > 1.5 * (self.bbox[2] - self.bbox[0])


def cite_line(line: SourceLine, drawing_id: str | None = None) -> dict:
    citation = {
        "page": line.page, "bbox": [round(value, 6) for value in line.bbox],
        "source_text": line.text, "reading": read_text(line.text[:1000]),
        "evidence_kind": "EXTRACTED_TEXT",
    }
    if drawing_id:
        citation["drawing_id"] = drawing_id
    return citation


def cite_element(item: dict) -> dict:
    evidence = item.get("evidence") or {}
    return {
        "element_id": item["id"], **evidence,
        "label": item.get("label"), "value": item.get("value"),
        "state": item.get("state"), "confidence": item.get("confidence"),
        "evidence_kind": "CONFIRMED_ELEMENT" if is_confirmed(item) else "EXTRACTED_ELEMENT",
    }


def is_confirmed(item: dict) -> bool:
    properties = item.get("properties") or {}
    return bool(
        item.get("state") == "USER_CONFIRMED"
        and properties.get("evidence_kind") == "USER_CONFIRMATION"
        and properties.get("actor")
        and properties.get("confirmed_at")
    )


def is_geometry(item: dict) -> bool:
    geometry_type = str((item.get("properties") or {}).get("geometry_type") or "").upper()
    return item.get("type") in {"WALL", "DOOR", "SPACE", "EQUIPMENT"} and geometry_type in {
        "LINE", "RECTANGLE_FOOTPRINT", "POLYGON_FOOTPRINT"
    }


def confirmed_parameter(detail: dict, label: str) -> dict | None:
    """The most recent audited confirmation of a parameter (re-confirming appends a new row)."""
    confirmed = [
        item for item in detail["elements"]
        if item["type"] in {"PARAMETER", "METADATA"} and item["label"] == label and is_confirmed(item)
    ]
    return max(confirmed, key=lambda item: str(item["properties"].get("confirmed_at")), default=None)


def metres_per_source_unit(detail: dict) -> tuple[float | None, dict | None]:
    """Paper-to-asset factor from the *confirmed* scale or raster calibration only."""
    document = detail["document"]
    if document.get("file_type") == "pdf":
        scale = confirmed_parameter(detail, "scale")
        match = re.fullmatch(r"1\s*:\s*(\d+(?:\.\d+)?)", str(scale["value"]) if scale else "")
        if not match:
            return None, None
        return (0.0254 / 72.0) * float(match.group(1)), scale
    calibration = confirmed_parameter(detail, "source_calibration")
    try:
        factor = float(calibration["value"]) if calibration else None
    except (TypeError, ValueError):
        factor = None
    return (factor if factor and factor > 0 else None), calibration


def sheet_size(detail: dict, page: int) -> tuple[float, float]:
    sheet = next((row for row in detail["sheets"] if row["page"] == page), None)
    if not sheet:
        return 1.0, 1.0
    return float(sheet["width"] or 1.0), float(sheet["height"] or 1.0)


def paper_rect(detail: dict, item: dict) -> tuple[float, float, float, float]:
    width, height = sheet_size(detail, item["page"])
    box = item["bbox"]
    return (float(box[0]) * width, float(box[1]) * height, float(box[2]) * width, float(box[3]) * height)


def paper_segment(detail: dict, item: dict) -> tuple[tuple[float, float], tuple[float, float]] | None:
    properties = item.get("properties") or {}
    start, end = properties.get("line_start_points"), properties.get("line_end_points")
    if isinstance(start, list) and isinstance(end, list) and len(start) == 2 and len(end) == 2:
        return (float(start[0]), float(start[1])), (float(end[0]), float(end[1]))
    if str(properties.get("geometry_type") or "").upper() != "LINE":
        return None
    x0, y0, x1, y1 = paper_rect(detail, item)
    return (x0, y0), (x1, y1)


def code_tag(text: str) -> tuple[str, str] | None:
    match = _TAG.fullmatch(text.strip())
    return (match.group(1), match.group(0)) if match else None


def schedule_rows(detail: dict) -> list[dict]:
    rows = [
        item for item in detail["elements"]
        if item["type"] == "SCHEDULE_ITEM" and str(item["label"]).endswith("_schedule_row")
        and (item.get("properties") or {}).get("row_code")
    ]
    rows.sort(key=lambda item: (item["page"], item["bbox"][1], item["bbox"][0]))
    return rows


def schedule_regions(detail: dict, lines: Sequence[SourceLine]) -> list[tuple[int, tuple[float, float, float, float]]]:
    """Union boxes of each schedule (title + rows) so plan tags exclude the table itself."""
    regions: list[tuple[int, tuple[float, float, float, float]]] = []
    rows = schedule_rows(detail)
    titles = [line for line in lines if re.search(r"\bSCHEDULE\b|门窗表|门表|窗表", line.text, re.I)]
    for title in titles:
        members = [
            row for row in rows
            if row["page"] == title.page and title.bbox[0] - 0.02 <= row["bbox"][0] <= title.bbox[0] + 0.15
            and title.bbox[1] <= row["bbox"][1] <= title.bbox[3] + 0.25
        ]
        x0 = min([title.bbox[0]] + [row["bbox"][0] for row in members]) - 0.005
        y0 = title.bbox[1] - 0.005
        x1 = max([title.bbox[2]] + [row["bbox"][2] for row in members]) + 0.005
        y1 = max([title.bbox[3]] + [row["bbox"][3] for row in members]) + 0.008
        regions.append((title.page, (x0, y0, x1, y1)))
    return regions


def inside(line: SourceLine, regions: Iterable[tuple[int, tuple[float, float, float, float]]]) -> bool:
    return any(
        page == line.page and box[0] <= line.xc <= box[2] and box[1] <= line.yc <= box[3]
        for page, box in regions
    )


def plan_tag_occurrences(detail: dict, lines: Sequence[SourceLine]) -> dict[str, list[SourceLine]]:
    regions = schedule_regions(detail, lines)
    found: dict[str, list[SourceLine]] = {}
    for line in lines:
        tag = code_tag(line.text)
        if tag and not inside(line, regions):
            found.setdefault(tag[1], []).append(line)
    return found


def _issue_id(category: str, evidence: list[dict], extra: str = "") -> str:
    key = json.dumps(
        [category, extra, [(item.get("element_id"), item.get("page"), item.get("bbox"), item.get("source_text")) for item in evidence]],
        sort_keys=True, ensure_ascii=False, default=str,
    )
    return "DRI-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12].upper()


def issue(
    category: str, severity: str, title: str, title_zh: str, finding: str, finding_zh: str,
    evidence: list[dict], question: str, question_zh: str, basis: str, extra_key: str = "",
    measurements: dict | None = None,
) -> dict:
    assert severity in SEVERITIES
    evidence = evidence[:MAX_EVIDENCE_PER_ISSUE]
    return {
        "id": _issue_id(category, evidence, extra_key or finding),
        "category": category, "severity": severity, "state": REVIEW_STATE,
        "title": title, "title_zh": title_zh, "finding": finding, "finding_zh": finding_zh,
        "evidence": evidence, "suggested_question": question, "suggested_question_zh": question_zh,
        "basis": basis, "measurements": measurements or {},
    }


def _check(name: str, status: str, detail_en: str, detail_zh: str, evidence: list[dict] | None = None, **extra) -> dict:
    return {"check": name, "status": status, "detail": detail_en, "detail_zh": detail_zh,
            "evidence": (evidence or [])[:MAX_EVIDENCE_PER_ISSUE], **extra}


# ---------------------------------------------------------------------------
# 1. Title block: drawing number and revision
# ---------------------------------------------------------------------------

def _normal_code(value: str) -> str:
    return re.sub(r"\.(?:DWG|DXF|PDF)$", "", value.replace("_", "/").upper().strip(), flags=re.I)


def _revision_key(value: str) -> tuple:
    value = value.strip().upper()
    return (0, int(value), "") if value.isdigit() else (1, 0, value)


def check_title_block(detail: dict, lines: Sequence[SourceLine]) -> tuple[dict, list[dict]]:
    document = detail["document"]
    drawing_id = document["id"]
    issues: list[dict] = []
    references: dict[str, list[dict]] = {}
    for line in lines:
        for match in _DRAWING_CODE.finditer(line.text):
            references.setdefault(_normal_code(match.group(1)), []).append(cite_line(line, drawing_id))
    filename_match = _DRAWING_CODE.search(str(document.get("filename") or ""))
    if filename_match:
        references.setdefault(_normal_code(filename_match.group(1)), []).append({
            "source_text": document.get("filename"), "evidence_kind": "UPLOAD_FILENAME",
            "drawing_id": drawing_id, "page": None, "bbox": None,
        })
    drawing_number = str(document.get("drawing_number") or "")
    if not drawing_number:
        issues.append(issue(
            "TITLE_BLOCK", "MEDIUM", "No drawing number found in the title block", "图签中未识别到图号",
            "No title-block drawing number was extracted from the sheet.", "未从图签中提取到图号。",
            [], "Please confirm the drawing number and revision for this sheet.",
            "请确认本图的图号与版次。", "DRAWING_INTERNAL_CONSISTENCY",
        ))
    if len(references) > 1:
        evidence = [item for refs in references.values() for item in refs]
        codes = sorted(references)
        issues.append(issue(
            "TITLE_BLOCK", "MEDIUM", "Drawing-number references disagree", "图号引用不一致",
            "The sheet, its CAD file reference or the upload filename cite different drawing numbers: " + "; ".join(codes),
            "图签、CAD 文件引用或上传文件名中的图号不一致：" + "；".join(codes),
            evidence, "Please confirm which drawing number is correct and correct the title block or file reference.",
            "请确认正确图号，并修正图签或文件引用。", "DRAWING_INTERNAL_CONSISTENCY", extra_key="|".join(codes),
        ))
    revision = str(document.get("revision") or "").strip()
    history = _revision_history(lines)
    rows_text = ", ".join(f"{row['rev']} ({row['date'] or '—'})" for row in history)
    if not revision:
        issues.append(issue(
            "TITLE_BLOCK", "MEDIUM", "No revision found in the title block", "图签中未识别到版次",
            "No title-block revision was extracted.", "未提取到图签版次。", [],
            "Please confirm the current revision of this drawing.", "请确认本图当前版次。",
            "DRAWING_INTERNAL_CONSISTENCY",
        ))
    elif history:
        latest = max(history, key=lambda row: _revision_key(row["rev"]))
        evidence = [row["citation"] for row in history]
        if _revision_key(latest["rev"]) != _revision_key(revision):
            issues.append(issue(
                "TITLE_BLOCK", "HIGH", "Title-block revision is not the latest revision-history row",
                "图签版次与修订记录最新行不一致",
                f"Title block shows revision {revision}; the revision history's latest row is {latest['rev']} ({rows_text}).",
                f"图签版次为 {revision}，修订记录最新一行为 {latest['rev']}（{rows_text}）。",
                evidence, f"Is revision {revision} or {latest['rev']} the current issue of this drawing?",
                f"本图现行版次应为 {revision} 还是 {latest['rev']}？", "DRAWING_INTERNAL_CONSISTENCY",
            ))
        dated = [row for row in history if row["date_key"]]
        ordered = sorted(dated, key=lambda row: _revision_key(row["rev"]))
        for previous, current in zip(ordered, ordered[1:]):
            if current["date_key"] < previous["date_key"]:
                issues.append(issue(
                    "TITLE_BLOCK", "LOW", "Revision dates are out of order", "修订日期顺序异常",
                    f"Revision {current['rev']} is dated {current['date']}, earlier than revision {previous['rev']} ({previous['date']}).",
                    f"版次 {current['rev']} 的日期 {current['date']} 早于版次 {previous['rev']}（{previous['date']}）。",
                    [previous["citation"], current["citation"]],
                    "Please confirm the revision dates in the revision history.", "请确认修订记录中的日期。",
                    "DRAWING_INTERNAL_CONSISTENCY",
                ))
    status = "ISSUES" if issues else "PASSED"
    detail_en = (
        f"Drawing number {drawing_number or '—'}, revision {revision or '—'}; "
        f"{len(references)} distinct number reference(s); revision history rows: {rows_text or 'none found'}."
    )
    detail_zh = (
        f"图号 {drawing_number or '—'}，版次 {revision or '—'}；共 {len(references)} 种图号引用；"
        f"修订记录：{rows_text or '未识别到'}。"
    )
    evidence = [item for refs in references.values() for item in refs][:4]
    return _check("TITLE_BLOCK", status, detail_en, detail_zh, evidence), issues


def _revision_history(lines: Sequence[SourceLine]) -> list[dict]:
    """Rows under a ``Rev | Date | Description`` header, read column-wise."""
    history: list[dict] = []
    for header in lines:
        if header.text.strip().upper() not in {"REV", "REV.", "REVISION"}:
            continue
        siblings = [
            line for line in lines
            if line.page == header.page and line is not header and abs(line.yc - header.yc) <= 0.006
            and re.search(r"\bDATE\b|\bDESCRIPTION\b", line.text, re.I)
        ]
        if not siblings:
            continue
        for row in lines:
            if (
                row.page == header.page and 0 < row.yc - header.yc <= 0.12
                and abs(row.bbox[0] - header.bbox[0]) <= 0.01
                and re.fullmatch(r"[A-Z0-9]{1,3}", row.text.strip(), re.I)
            ):
                date_line = next(
                    (
                        line for line in lines
                        if line.page == row.page and abs(line.yc - row.yc) <= 0.006 and _DATE.search(line.text)
                    ),
                    None,
                )
                date_match = _DATE.search(date_line.text) if date_line else None
                date_key = None
                if date_match:
                    day, month, year = (int(value) for value in date_match.groups())
                    date_key = (year + (2000 if year < 100 else 0), month, day)
                history.append({
                    "rev": row.text.strip(), "date": date_match.group(0) if date_match else None,
                    "date_key": date_key, "citation": cite_line(date_line or row),
                })
        if history:
            break
    return history


# ---------------------------------------------------------------------------
# 2. Dimension chains against overall dimensions
# ---------------------------------------------------------------------------

def _rows_of_numbers(lines: Sequence[SourceLine], vertical: bool) -> list[list[SourceLine]]:
    numbers = [line for line in lines if _NUMERIC_ONLY.fullmatch(line.text.strip()) and line.vertical == vertical]
    across = (lambda line: line.xc) if vertical else (lambda line: line.yc)
    along = (lambda line: line.yc) if vertical else (lambda line: line.xc)
    rows: list[list[SourceLine]] = []
    for line in sorted(numbers, key=lambda item: (item.page, across(item), along(item))):
        if rows and rows[-1][0].page == line.page and abs(across(rows[-1][0]) - across(line)) <= 0.003:
            rows[-1].append(line)
        else:
            rows.append([line])
    runs: list[list[SourceLine]] = []
    for row in rows:
        row.sort(key=along)
        run = [row[0]]
        for line in row[1:]:
            if along(line) - along(run[-1]) > 0.12:
                runs.append(run)
                run = [line]
            else:
                run.append(line)
        runs.append(run)
    return runs


def check_dimension_chains(detail: dict, lines: Sequence[SourceLine]) -> tuple[dict, list[dict]]:
    drawing_id = detail["document"]["id"]
    issues: list[dict] = []
    closed = 0
    checked = 0
    closed_evidence: list[dict] = []
    for vertical in (False, True):
        runs = _rows_of_numbers(lines, vertical)
        across = (lambda line: line.xc) if vertical else (lambda line: line.yc)
        along = (lambda line: line.yc) if vertical else (lambda line: line.xc)
        lo = 1 if vertical else 0
        hi = 3 if vertical else 2
        row_size = Counter((run[0].page, round(across(run[0]), 3)) for run in runs for _ in run)
        for chain in runs:
            if len(chain) < 2:
                continue
            values = [int(line.text) for line in chain]
            total = sum(values)
            span = (min(line.bbox[lo] for line in chain), max(line.bbox[hi] for line in chain))
            candidates = [
                other for run in runs for other in run
                if other.page == chain[0].page and other not in chain
                and 0.004 < abs(across(other) - across(chain[0])) <= 0.03
                and span[0] <= along(other) <= span[1]
                and int(other.text) > max(values)
                and row_size[(other.page, round(across(other), 3))] < len(chain)
            ]
            if not candidates:
                continue
            sub_sums = {
                sum(values[start:end]) for start in range(len(values)) for end in range(start + 2, len(values) + 1)
            }
            closing = [other for other in candidates if int(other.text) in sub_sums]
            if closing:
                checked += 1
                closed += 1
                if len(closed_evidence) < 4:
                    closed_evidence.append(cite_line(closing[0], drawing_id))
                continue
            # Only an overall whose text sits at the middle of the chain is
            # read as *the* overall of this chain; anything else may belong to
            # a different dimension line and is not checked.
            middle, length = (span[0] + span[1]) / 2, span[1] - span[0]
            near_total = [
                other for other in candidates
                if abs(int(other.text) - total) <= 0.1 * total and abs(along(other) - middle) <= 0.2 * length
            ]
            if not near_total:
                continue
            checked += 1
            overall = min(near_total, key=lambda other: abs(int(other.text) - total))
            difference = int(overall.text) - total
            chain_text = " + ".join(str(value) for value in values)
            issues.append(issue(
                "DIMENSION_CHAIN", "MEDIUM", "Dimension chain does not close against the overall dimension",
                "分段尺寸之和与总尺寸不闭合",
                f"{chain_text} = {total}, but the overall dimension reads {overall.text} (difference {difference:+d}).",
                f"{chain_text} = {total}，而总尺寸标注为 {overall.text}（相差 {difference:+d}）。",
                [cite_line(overall, drawing_id)] + [cite_line(line, drawing_id) for line in chain],
                f"The dimension string {chain_text} sums to {total} but the overall dimension is {overall.text}. "
                "Please confirm the correct segment or overall dimension.",
                f"分段尺寸 {chain_text} 合计 {total}，总尺寸为 {overall.text}，请确认正确的分段或总尺寸。",
                "DRAWING_INTERNAL_CONSISTENCY",
                measurements={"segments": values, "segment_sum": total, "overall": int(overall.text), "difference": difference},
            ))
    if not checked:
        return _check("DIMENSION_CHAIN", "NOT_APPLICABLE",
                      "No dimension string with an overall dimension was found to check.",
                      "未找到带总尺寸的分段尺寸串。"), issues
    return _check(
        "DIMENSION_CHAIN", "ISSUES" if issues else "PASSED",
        f"{checked} dimension string(s) checked against an overall dimension; {closed} close, {len(issues)} do not.",
        f"共检查 {checked} 道带总尺寸的尺寸串：{closed} 道闭合，{len(issues)} 道不闭合。",
        closed_evidence, checked_count=checked, closed_count=closed,
    ), issues


# ---------------------------------------------------------------------------
# 3. Plan vs schedule (opening tags and room names)
# ---------------------------------------------------------------------------

def check_schedule_tags(detail: dict, lines: Sequence[SourceLine]) -> tuple[dict, list[dict]]:
    drawing_id = detail["document"]["id"]
    rows = schedule_rows(detail)
    if not rows:
        return _check("SCHEDULE_TAGS", "NOT_APPLICABLE", "No door/window schedule rows were reconstructed.",
                      "未重建出门窗表行。"), []
    issues: list[dict] = []
    by_code: dict[str, list[dict]] = {}
    for row in rows:
        by_code.setdefault(str(row["properties"]["row_code"]).strip(), []).append(row)
    prefixes = {code_tag(code)[0] for code in by_code if code_tag(code)}
    occurrences = plan_tag_occurrences(detail, lines)
    relevant = {tag: found for tag, found in occurrences.items() if code_tag(tag) and code_tag(tag)[0] in prefixes}
    for code, duplicates in sorted(by_code.items()):
        sizes = {tuple(row["properties"].get("sizes") or []) for row in duplicates}
        if len(duplicates) > 1 and len(sizes) > 1:
            issues.append(issue(
                "SCHEDULE_TAGS", "MEDIUM", f"Schedule code {code} is listed more than once with different sizes",
                f"门窗表编号 {code} 重复且尺寸不同",
                f"{code} appears in {len(duplicates)} schedule rows with sizes {sorted(sizes)}.",
                f"{code} 在 {len(duplicates)} 行中出现，尺寸分别为 {sorted(sizes)}。",
                [cite_element(row) for row in duplicates],
                f"Which size applies to {code}?", f"{code} 应采用哪一个尺寸？", "DRAWING_INTERNAL_CONSISTENCY",
                extra_key=code,
            ))
        if code not in relevant:
            issues.append(issue(
                "SCHEDULE_TAGS", "LOW", f"Schedule item {code} is not tagged on the plan", f"门窗表中的 {code} 在平面图上未标注",
                f"{code} is listed in the schedule but no {code} tag was found on the sheet outside the schedule.",
                f"{code} 在门窗表中列出，但图面（门窗表以外）未找到 {code} 标注。",
                [cite_element(duplicates[0])], f"Where is {code} located, or should it be removed from the schedule?",
                f"{code} 位于何处？如不使用是否应从表中删除？", "DRAWING_INTERNAL_CONSISTENCY", extra_key=code,
            ))
    for tag, found in sorted(relevant.items()):
        if tag not in by_code:
            issues.append(issue(
                "SCHEDULE_TAGS", "MEDIUM", f"Plan tag {tag} has no schedule row", f"平面标注 {tag} 在门窗表中没有对应行",
                f"{tag} is tagged {len(found)} time(s) on the plan but the schedule has no {tag} row.",
                f"{tag} 在平面图上标注 {len(found)} 处，但门窗表中没有 {tag}。",
                [cite_line(line, drawing_id) for line in found],
                f"Please provide the size and specification for {tag}.", f"请补充 {tag} 的尺寸与做法。",
                "DRAWING_INTERNAL_CONSISTENCY", extra_key=tag,
            ))
    tagged = sum(1 for code in by_code if code in relevant)
    return _check(
        "SCHEDULE_TAGS", "ISSUES" if issues else "PASSED",
        f"{len(by_code)} schedule code(s); {tagged} tagged on the plan; {sum(len(v) for v in relevant.values())} plan tag(s) with schedule prefixes {sorted(prefixes)}.",
        f"门窗表 {len(by_code)} 个编号，其中 {tagged} 个在平面图上有标注；平面图共 {sum(len(v) for v in relevant.values())} 处同前缀标注 {sorted(prefixes)}。",
        [cite_element(rows[0])], schedule_codes=sorted(by_code),
        plan_tag_counts={tag: len(found) for tag, found in sorted(relevant.items())},
    ), issues


def _normal_name(text: str) -> str:
    return re.sub(r"[^A-Z0-9一-鿿]+", " ", text.upper()).strip()


def check_room_schedule(detail: dict, lines: Sequence[SourceLine]) -> tuple[dict, list[dict]]:
    drawing_id = detail["document"]["id"]
    titles = [line for line in lines if _ROOM_SCHEDULE_TITLE.search(line.text)]
    if not titles:
        return _check("ROOM_SCHEDULE", "NOT_APPLICABLE", "No room schedule is shown on this sheet.",
                      "本图未附房间表。"), []
    issues: list[dict] = []
    regions: list[tuple[int, tuple[float, float, float, float]]] = []
    schedule_names: dict[str, SourceLine] = {}
    for title in titles:
        box = (title.bbox[0] - 0.01, title.bbox[1], title.bbox[0] + 0.25, title.bbox[3] + 0.3)
        regions.append((title.page, box))
        for line in lines:
            if (
                line is not title and line.page == title.page
                and box[0] <= line.bbox[0] <= box[2] and title.bbox[3] < line.yc <= box[3]
                and re.search(r"[A-Za-z一-鿿]{3,}", line.text)
                and _normal_name(line.text) not in _SCHEDULE_HEADER_WORDS
                and _ROOM_WORDS.search(line.text)
            ):
                schedule_names.setdefault(_normal_name(line.text), line)
    plan_lines = [line for line in lines if not inside(line, regions)]
    plan_names: dict[str, SourceLine] = {}
    for line in plan_lines:
        if not _ROOM_WORDS.search(line.text):
            continue
        plan_names.setdefault(_normal_name(line.text), line)
        above = [
            other for other in plan_lines
            if other.page == line.page and 0 < line.yc - other.yc <= 0.012
            and min(line.bbox[2], other.bbox[2]) - max(line.bbox[0], other.bbox[0]) > 0
        ]
        for other in above:
            plan_names.setdefault(_normal_name(f"{other.text} {line.text}"), line)
    for name, line in sorted(schedule_names.items()):
        if name not in plan_names:
            issues.append(issue(
                "ROOM_SCHEDULE", "MEDIUM", f"Room '{line.text}' in the schedule is not labelled on the plan",
                f"房间表中的“{line.text}”在平面图上未找到",
                f"The room schedule lists '{line.text}' but no matching room label was found on the plan.",
                f"房间表列有“{line.text}”，平面图上未找到同名房间标注。",
                [cite_line(line, drawing_id)], f"Where is '{line.text}' on the plan, or is the schedule entry obsolete?",
                f"“{line.text}”在平面图上位于何处？还是该房间表条目已作废？", "DRAWING_INTERNAL_CONSISTENCY",
            ))
    plan_room_labels = {
        _normal_name(line.text): line for line in plan_lines
        if re.search(r"\bROOM\b|房|室", line.text, re.I) and len(_normal_name(line.text)) > 4
    }
    for name, line in sorted(plan_room_labels.items()):
        if name not in schedule_names and not any(name in other or other in name for other in schedule_names):
            issues.append(issue(
                "ROOM_SCHEDULE", "LOW", f"Plan room '{line.text}' is missing from the room schedule",
                f"平面房间“{line.text}”未列入房间表",
                f"'{line.text}' is labelled on the plan but not listed in the room schedule.",
                f"“{line.text}”在平面图上有标注，但房间表中没有。",
                [cite_line(line, drawing_id)], f"Should '{line.text}' be added to the room schedule?",
                f"是否应将“{line.text}”补入房间表？", "DRAWING_INTERNAL_CONSISTENCY",
            ))
    return _check(
        "ROOM_SCHEDULE", "ISSUES" if issues else "PASSED",
        f"{len(schedule_names)} room(s) in the schedule compared with the plan labels.",
        f"房间表 {len(schedule_names)} 个房间已与平面标注比对。",
        [cite_line(titles[0], drawing_id)],
    ), issues


# ---------------------------------------------------------------------------
# 4. Levels (FFL)
# ---------------------------------------------------------------------------

def _level_value(raw: str) -> float:
    return float(raw.replace("−", "-").replace(" ", ""))


def check_levels(detail: dict, lines: Sequence[SourceLine]) -> tuple[dict, list[dict]]:
    drawing_id = detail["document"]["id"]
    issues: list[dict] = []
    tags: list[tuple[SourceLine, float]] = []
    for line in lines:
        for match in _FFL.finditer(line.text):
            if match.group(2):  # "(H)" marks an opening height note, not a floor level.
                continue
            try:
                tags.append((line, _level_value(match.group(1))))
            except ValueError:
                continue
    if not tags:
        return _check("LEVELS", "NOT_APPLICABLE", "No FFL level tags were found.", "未识别到 FFL 标高标注。"), issues
    titles = [line for line in lines if _VIEW_TITLE.match(line.text)]
    groups: dict[str, list[tuple[SourceLine, float]]] = {}
    title_lines: dict[str, SourceLine] = {}
    for line, value in tags:
        same_page = [title for title in titles if title.page == line.page]
        below = [title for title in same_page if title.bbox[1] >= line.bbox[1] - 0.01]
        owner = min(below, key=lambda title: title.bbox[1] - line.bbox[1]) if below else (
            min(same_page, key=lambda title: abs(title.yc - line.yc)) if same_page else None
        )
        key = f"{line.page}:{owner.text.strip()}" if owner else f"{line.page}:SHEET"
        if owner:
            title_lines[key] = owner
        groups.setdefault(key, []).append((line, value))
    dominant: list[tuple[str, float, list[tuple[SourceLine, float]]]] = []
    for key, members in groups.items():
        counts = Counter(round(value, 3) for _, value in members)
        mode, mode_count = counts.most_common(1)[0]
        if mode_count < 2:
            continue
        dominant.append((key, mode, members))
        view = key.split(":", 1)[1]
        for line, value in members:
            step = round(value - mode, 3)
            if step != 0 and abs(step) <= 0.1:
                issues.append(issue(
                    "LEVELS", "LOW", f"Level step of {step * 1000:+.0f} mm in {view}",
                    f"{view} 内存在 {step * 1000:+.0f} mm 高差",
                    f"FFL {value:+.3f} differs from the dominant FFL {mode:+.3f} of {view} by {step * 1000:+.0f} mm.",
                    f"FFL {value:+.3f} 与 {view} 主要完成面标高 {mode:+.3f} 相差 {step * 1000:+.0f} mm。",
                    [cite_line(line, drawing_id)] + ([cite_line(title_lines[key], drawing_id)] if key in title_lines else []),
                    f"Please confirm the {step * 1000:+.0f} mm level change at FFL {value:+.3f} is intended "
                    "(e.g. wet-area drop or threshold) and how it is detailed.",
                    f"请确认 FFL {value:+.3f} 处 {step * 1000:+.0f} mm 高差是否为设计意图（如卫生间降板或门槛），以及节点做法。",
                    "DRAWING_INTERNAL_CONSISTENCY", extra_key=f"{key}:{value}",
                    measurements={"level": value, "dominant_level": mode, "step_mm": round(step * 1000)},
                ))
    dominant.sort(key=lambda item: item[1])
    storey = confirmed_parameter(detail, "height")
    measured_steps = [
        (lower, upper, round(upper[1] - lower[1], 3)) for lower, upper in zip(dominant, dominant[1:])
    ]
    if storey and measured_steps:
        confirmed_height = float(storey["value"])
        for lower, upper, difference in measured_steps:
            if abs(difference - confirmed_height) > 0.01:
                issues.append(issue(
                    "LEVELS", "MEDIUM", "Confirmed storey height differs from the FFL difference between floors",
                    "已确认层高与楼层完成面标高差不一致",
                    f"Dominant FFLs are {lower[1]:+.3f} and {upper[1]:+.3f} (difference {difference:.3f} m) "
                    f"but the confirmed storey height is {confirmed_height:.3f} m.",
                    f"两层主要完成面标高为 {lower[1]:+.3f} 与 {upper[1]:+.3f}（差 {difference:.3f} m），而已确认层高为 {confirmed_height:.3f} m。",
                    [cite_line(lower[2][0][0], drawing_id), cite_line(upper[2][0][0], drawing_id), cite_element(storey)],
                    "Please confirm the floor-to-floor height; the confirmed storey height drives the 3D model and quantities.",
                    "请确认层高；已确认层高将用于三维模型和工程量计算。", "CONFIRMED_PARAMETER_VS_DRAWING",
                    measurements={"ffl_difference_m": difference, "confirmed_storey_height_m": confirmed_height},
                ))
    view_summary = "; ".join(
        f"{key.split(':', 1)[1]} FFL {mode:+.3f} ({len(members)} tags)" for key, mode, members in dominant
    )
    step_text = ", ".join(f"{difference:.3f} m" for _, _, difference in measured_steps)
    return _check(
        "LEVELS", "ISSUES" if issues else "PASSED",
        f"{len(tags)} FFL tag(s). Dominant levels: {view_summary or 'none repeated'}."
        + (f" Floor-to-floor FFL difference: {step_text}." if step_text else "")
        + ("" if storey else " Storey height is not confirmed, so it was not cross-checked."),
        f"共 {len(tags)} 处 FFL 标注。主要标高：{view_summary or '无重复'}。"
        + (f" 楼层间标高差：{step_text}。" if step_text else "")
        + ("" if storey else " 层高尚未确认，未做交叉核对。"),
        [cite_line(members[0][0], drawing_id) for _, _, members in dominant][:4],
        ffl_differences_m=[difference for _, _, difference in measured_steps],
    ), issues


# ---------------------------------------------------------------------------
# 5. Stated notes vs confirmed geometry and parameters
# ---------------------------------------------------------------------------

def _rect_gap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = max(b[0] - a[2], a[0] - b[2], 0.0)
    dy = max(b[1] - a[3], a[1] - b[3], 0.0)
    return math.hypot(dx, dy)


def _contains(outer: tuple[float, float, float, float], inner: tuple[float, float, float, float]) -> bool:
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def _point_segment(point: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    ax, ay = a
    bx, by = b
    length2 = (bx - ax) ** 2 + (by - ay) ** 2
    if length2 == 0:
        return math.dist(point, a)
    t = max(0.0, min(1.0, ((point[0] - ax) * (bx - ax) + (point[1] - ay) * (by - ay)) / length2))
    return math.dist(point, (ax + t * (bx - ax), ay + t * (by - ay)))


def _segments_intersect(p1, p2, q1, q2) -> bool:
    def orient(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    d1, d2 = orient(q1, q2, p1), orient(q1, q2, p2)
    d3, d4 = orient(p1, p2, q1), orient(p1, p2, q2)
    return d1 * d2 < 0 and d3 * d4 < 0


def _segment_rect_gap(segment, rect) -> float:
    a, b = segment
    x0, y0, x1, y1 = rect
    if any(x0 <= point[0] <= x1 and y0 <= point[1] <= y1 for point in (a, b)):
        return 0.0
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    edges = list(zip(corners, corners[1:] + corners[:1]))
    if any(_segments_intersect(a, b, c, d) for c, d in edges):
        return 0.0
    return min(
        [min(_point_segment(point, c, d) for c, d in edges) for point in (a, b)]
        + [_point_segment(corner, a, b) for corner in corners]
    )


def clearance_m(detail: dict, target: dict, obstacle: dict, metres_per_unit: float) -> float:
    rect = paper_rect(detail, target)
    segment = paper_segment(detail, obstacle)
    if segment is not None:
        return _segment_rect_gap(segment, rect) * metres_per_unit
    other = paper_rect(detail, obstacle)
    if _contains(other, rect):
        inner = min(rect[0] - other[0], rect[1] - other[1], other[2] - rect[2], other[3] - rect[3])
        return inner * metres_per_unit
    return _rect_gap(rect, other) * metres_per_unit


def _stated_clearances(lines: Sequence[SourceLine]) -> list[dict]:
    rules: dict[tuple[str, float], dict] = {}
    for line in lines:
        for match in _CLEARANCE.finditer(line.text):
            target, value, unit = match.group(1), match.group(2), match.group(3)
            required = float(value) / (1000 if unit.upper() == "MM" else 1)
            key = (target.strip().upper(), required)
            rules.setdefault(key, {"target": target.strip().upper(), "required_m": required, "lines": []})["lines"].append(line)
        for match in _MIN_CLEARANCE.finditer(line.text):
            value, unit, target = match.group(1), match.group(2), match.group(3)
            required = float(value) / (1000 if unit.upper() == "MM" else 1)
            key = (target.strip().upper(), required)
            rules.setdefault(key, {"target": target.strip().upper(), "required_m": required, "lines": []})["lines"].append(line)
    return list(rules.values())


def check_stated_clearances(detail: dict, lines: Sequence[SourceLine]) -> tuple[list[dict], list[dict]]:
    drawing_id = detail["document"]["id"]
    rules = _stated_clearances(lines)
    if not rules:
        return [_check("STATED_CLEARANCE", "NOT_APPLICABLE", "No stated clearance note was found.",
                       "未发现标注净距要求的说明。")], []
    checks: list[dict] = []
    issues: list[dict] = []
    factor, scale = metres_per_source_unit(detail)
    geometry = [item for item in detail["elements"] if is_geometry(item) and is_confirmed(item)]
    for rule in rules:
        note_citations = [cite_line(line, drawing_id) for line in rule["lines"][:3]]
        target_word = rule["target"].split()[0]
        label = f"{rule['target']} ≥ {rule['required_m'] * 1000:.0f} mm"
        if factor is None:
            checks.append(_check(
                "STATED_CLEARANCE", "BLOCKED", f"{label}: scale/calibration is not confirmed, so distance cannot be measured.",
                f"{label}：比例尺/标定尚未确认，无法量测距离。", note_citations, rule=label,
                blocked_reason="SCALE_NOT_CONFIRMED",
            ))
            continue
        # The target is the equipment itself; a footprint named "TRANSFORMER
        # ROOM" is the enclosure the clearance is measured to, not the target.
        targets = [
            item for item in geometry
            if item["type"] != "WALL" and target_word.casefold() in str(item.get("value") or "").casefold()
            and (_ENCLOSURE_WORDS.search(rule["target"]) or not _ENCLOSURE_WORDS.search(str(item.get("value") or "")))
        ]
        if not targets:
            checks.append(_check(
                "STATED_CLEARANCE", "BLOCKED",
                f"{label}: no confirmed footprint is named '{target_word}'. Confirm the {target_word.lower()} outline "
                "(name it in the confirmation) to measure the clearance.",
                f"{label}：没有已确认且命名包含“{target_word}”的轮廓。请确认该设备轮廓并在确认时命名后再量测。",
                note_citations, rule=label, blocked_reason="TARGET_GEOMETRY_NOT_CONFIRMED",
            ))
            continue
        obstacles = [item for item in geometry if item not in targets]
        if not obstacles:
            checks.append(_check(
                "STATED_CLEARANCE", "BLOCKED", f"{label}: no other confirmed wall or footprint to measure against.",
                f"{label}：没有其他已确认的墙线或轮廓可供量测。", note_citations, rule=label,
                blocked_reason="NO_CONFIRMED_OBSTACLE_GEOMETRY",
            ))
            continue
        for target in targets:
            nearest = min(obstacles, key=lambda obstacle: clearance_m(detail, target, obstacle, factor))
            measured = clearance_m(detail, target, nearest, factor)
            evidence = note_citations + [cite_element(target), cite_element(nearest)] + ([cite_element(scale)] if scale else [])
            measurements = {
                "required_m": rule["required_m"], "measured_m": round(measured, 3),
                "target_element_id": target["id"], "nearest_element_id": nearest["id"],
                "method": "MIN_DISTANCE_CONFIRMED_GEOMETRY_X_CONFIRMED_SCALE",
            }
            if measured + 0.001 < rule["required_m"]:
                issues.append(issue(
                    "STATED_CLEARANCE", "HIGH", f"Measured clearance to {target['value']} is below the stated note",
                    f"{target['value']} 的量测净距小于图注要求",
                    f"Measured {measured * 1000:.0f} mm from confirmed '{target['value']}' to confirmed '{nearest['value']}'; "
                    f"the drawing note states {label}. Checked against the stated note only; needs engineer confirmation.",
                    f"已确认的“{target['value']}”与“{nearest['value']}”之间量测净距 {measured * 1000:.0f} mm，"
                    f"图注要求 {label}。仅对照图注检查，须工程师确认。",
                    evidence,
                    f"The note requires {label}, but the confirmed layout gives {measured * 1000:.0f} mm between "
                    f"{target['value']} and {nearest['value']}. Please confirm the layout or the clearance requirement.",
                    f"图注要求 {label}，按已确认布置 {target['value']} 与 {nearest['value']} 之间仅 {measured * 1000:.0f} mm，请确认布置或净距要求。",
                    "STATED_NOTE", extra_key=f"{target['id']}:{nearest['id']}:{rule['required_m']}",
                    measurements=measurements,
                ))
                status = "ISSUES"
            else:
                status = "PASSED"
            checks.append(_check(
                "STATED_CLEARANCE", status,
                f"{label}: measured {measured * 1000:.0f} mm from '{target['value']}' to '{nearest['value']}' "
                "(checked against the stated note, needs engineer confirmation).",
                f"{label}：“{target['value']}”至“{nearest['value']}”量测 {measured * 1000:.0f} mm（仅对照图注，须工程师确认）。",
                evidence, rule=label, measurements=measurements,
            ))
    return checks, issues


def check_note_parameters(detail: dict, lines: Sequence[SourceLine]) -> tuple[dict, list[dict]]:
    drawing_id = detail["document"]["id"]
    stated: dict[float, list[SourceLine]] = {}
    joined: list[SourceLine] = []
    # Notes wrap; read each line together with the next line in the same column.
    for line in lines:
        following = next(
            (
                other for other in lines
                if other.page == line.page and 0 < other.yc - line.yc <= 0.008 and abs(other.bbox[0] - line.bbox[0]) <= 0.003
            ),
            None,
        )
        joined.append(SourceLine(line.page, f"{line.text} {following.text}" if following else line.text,
                                 line.bbox if not following else (
                                     min(line.bbox[0], following.bbox[0]), line.bbox[1],
                                     max(line.bbox[2], following.bbox[2]), following.bbox[3])))
    for line in joined:
        for match in _WALL_THICKNESS_NOTE.finditer(line.text):
            stated.setdefault(int(match.group(1)) / 1000, []).append(line)
    if not stated:
        return _check("NOTE_PARAMETERS", "NOT_APPLICABLE", "No wall-thickness note was found.", "未发现墙厚说明。"), []
    thickness = confirmed_parameter(detail, "wall_thickness")
    values = ", ".join(f"{value * 1000:.0f} mm" for value in sorted(stated))
    evidence = [cite_line(found[0], drawing_id) for found in stated.values()][:4]
    if not thickness:
        return _check(
            "NOTE_PARAMETERS", "BLOCKED", f"Notes state wall thickness {values}; wall thickness is not yet confirmed.",
            f"图注墙厚为 {values}；墙厚尚未确认。", evidence, blocked_reason="WALL_THICKNESS_NOT_CONFIRMED",
        ), []
    confirmed_value = float(thickness["value"])
    if any(abs(confirmed_value - value) <= 0.0005 for value in stated):
        return _check(
            "NOTE_PARAMETERS", "PASSED", f"Confirmed wall thickness {confirmed_value * 1000:.0f} mm matches a stated note ({values}).",
            f"已确认墙厚 {confirmed_value * 1000:.0f} mm 与图注（{values}）一致。", evidence + [cite_element(thickness)],
        ), []
    found_issue = issue(
        "NOTE_PARAMETERS", "MEDIUM", "Confirmed wall thickness differs from the wall note",
        "已确认墙厚与图注墙厚不一致",
        f"Confirmed wall thickness is {confirmed_value * 1000:.0f} mm; the drawing note states {values}.",
        f"已确认墙厚为 {confirmed_value * 1000:.0f} mm，图注为 {values}。",
        evidence + [cite_element(thickness)],
        f"The note states {values} masonry; the model uses {confirmed_value * 1000:.0f} mm. Which thickness applies "
        "(and is plaster included)?",
        f"图注砌体墙厚为 {values}，模型采用 {confirmed_value * 1000:.0f} mm，应以哪个为准（是否含抹灰）？",
        "CONFIRMED_PARAMETER_VS_DRAWING",
        measurements={"confirmed_m": confirmed_value, "stated_m": sorted(stated)},
    )
    return _check(
        "NOTE_PARAMETERS", "ISSUES", found_issue["finding"], found_issue["finding_zh"], found_issue["evidence"],
    ), [found_issue]


# ---------------------------------------------------------------------------
# 6. Revision diff between two uploads of the same drawing number
# ---------------------------------------------------------------------------

def _normal_line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().upper()


def compare_revisions(new: dict, new_lines: Sequence[SourceLine], old: dict, old_lines: Sequence[SourceLine]) -> tuple[dict, list[dict]]:
    new_doc, old_doc = new["document"], old["document"]
    issues: list[dict] = []
    new_rev, old_rev = str(new_doc.get("revision") or ""), str(old_doc.get("revision") or "")
    meta_evidence = [
        {"drawing_id": new_doc["id"], "source_text": f"{new_doc.get('drawing_number')} rev {new_rev}",
         "source_sha256": new_doc.get("sha256"), "evidence_kind": "DOCUMENT_METADATA", "page": None, "bbox": None},
        {"drawing_id": old_doc["id"], "source_text": f"{old_doc.get('drawing_number')} rev {old_rev}",
         "source_sha256": old_doc.get("sha256"), "evidence_kind": "DOCUMENT_METADATA", "page": None, "bbox": None},
    ]
    if new_doc.get("sha256") == old_doc.get("sha256"):
        issues.append(issue(
            "REVISION_DIFF", "INFO", "Both uploads are the identical file", "两次上传为同一文件",
            "The two uploads have the same SHA-256; there is nothing to compare.", "两次上传的 SHA-256 相同，无差异可比。",
            meta_evidence, "No question; select a different revision to compare.", "无需提问；请选择不同版次比较。",
            "REVISION_COMPARISON",
        ))
    elif new_rev and new_rev == old_rev:
        issues.append(issue(
            "REVISION_DIFF", "HIGH", "Same revision letter, different content", "版次相同但内容不同",
            f"Both files are revision {new_rev} of {new_doc.get('drawing_number')} but their content differs.",
            f"两份文件均为 {new_doc.get('drawing_number')} 的 {new_rev} 版，但内容不同。",
            meta_evidence, f"Two different files are both issued as revision {new_rev}. Which one is current?",
            f"有两份不同文件均标为 {new_rev} 版，哪一份为现行版？", "REVISION_COMPARISON",
        ))
    elif new_rev and old_rev and _revision_key(new_rev) < _revision_key(old_rev):
        issues.append(issue(
            "REVISION_DIFF", "MEDIUM", "The reviewed drawing is older than the comparison", "被审图纸版次早于对比图纸",
            f"Reviewing revision {new_rev} against later revision {old_rev}.",
            f"正在用较早的 {new_rev} 版与较新的 {old_rev} 版对比。", meta_evidence,
            f"Confirm that revision {old_rev} supersedes {new_rev}.", f"请确认 {old_rev} 版已替代 {new_rev} 版。",
            "REVISION_COMPARISON",
        ))
    new_counter = Counter(_normal_line(line.text) for line in new_lines)
    old_counter = Counter(_normal_line(line.text) for line in old_lines)
    added_keys = new_counter - old_counter
    removed_keys = old_counter - new_counter

    def pick(lines: Sequence[SourceLine], keys: Counter, drawing_id: str) -> list[dict]:
        remaining = Counter(keys)
        selected: list[dict] = []
        for line in lines:
            key = _normal_line(line.text)
            if remaining[key] > 0:
                remaining[key] -= 1
                selected.append(cite_line(line, drawing_id))
                if len(selected) >= MAX_DIFF_LINES:
                    break
        return selected

    added = pick(new_lines, added_keys, new_doc["id"])
    removed = pick(old_lines, removed_keys, old_doc["id"])
    new_rows = {str(row["properties"]["row_code"]): row for row in schedule_rows(new)}
    old_rows = {str(row["properties"]["row_code"]): row for row in schedule_rows(old)}
    for code in sorted(set(new_rows) | set(old_rows)):
        before, after = old_rows.get(code), new_rows.get(code)
        if before and after and _normal_line(str(before["value"])) == _normal_line(str(after["value"])):
            continue
        if before and after:
            title, title_zh = f"Schedule row {code} changed", f"门窗表 {code} 已变更"
            finding = f"{code}: '{before['value']}' (rev {old_rev}) → '{after['value']}' (rev {new_rev})."
            finding_zh = f"{code}：{old_rev} 版“{before['value']}” → {new_rev} 版“{after['value']}”。"
        elif after:
            title, title_zh = f"Schedule row {code} added", f"门窗表新增 {code}"
            finding = f"{code} is new in rev {new_rev}: '{after['value']}'."
            finding_zh = f"{new_rev} 版新增 {code}：“{after['value']}”。"
        else:
            title, title_zh = f"Schedule row {code} removed", f"门窗表删除 {code}"
            finding = f"{code} was removed after rev {old_rev}: '{before['value']}'."
            finding_zh = f"{old_rev} 版之后删除了 {code}：“{before['value']}”。"
        issues.append(issue(
            "REVISION_DIFF", "MEDIUM", title, title_zh, finding, finding_zh,
            [cite_element(row) for row in (after, before) if row],
            f"Please confirm the {code} change between rev {old_rev} and rev {new_rev}; it affects door/window quantities.",
            f"请确认 {code} 在 {old_rev} 与 {new_rev} 版之间的变更，该变更影响门窗工程量。",
            "REVISION_COMPARISON", extra_key=code,
        ))
    summary = {
        "base_drawing_id": old_doc["id"], "base_revision": old_rev, "base_sha256": old_doc.get("sha256"),
        "revision": new_rev, "sha256": new_doc.get("sha256"),
        "added_line_count": sum(added_keys.values()), "removed_line_count": sum(removed_keys.values()),
        "added_lines": added, "removed_lines": removed,
        "truncated": sum(added_keys.values()) > len(added) or sum(removed_keys.values()) > len(removed),
    }
    return summary, issues


# ---------------------------------------------------------------------------
# RFI drafts and assembly
# ---------------------------------------------------------------------------

def rfi_draft(detail: dict, found: dict) -> dict:
    document = detail["document"]
    references = []
    for item in found["evidence"][:4]:
        location = f"sheet {item['page']}" if item.get("page") else "document"
        references.append(f"- {location}: \"{str(item.get('source_text') or '')[:160]}\"")
    text = "\n".join([
        "RFI DRAFT - NOT SENT - REQUIRES HUMAN APPROVAL",
        f"Drawing: {document.get('drawing_number') or document.get('filename')} Rev {document.get('revision') or '-'}",
        f"Subject: {found['title']}",
        "Reference:",
        *references,
        f"Query: {found['suggested_question']}",
        "Please confirm, or issue a revised drawing.",
        "Note: raised from a consistency check against the drawing's own notes and dimensions; "
        "it is not a code-compliance assessment.",
    ])
    return {"status": "DRAFT_PENDING_HUMAN_APPROVAL", "send_enabled": False, "language": "en", "text": text}


_SEVERITY_ORDER = {name: index for index, name in enumerate(SEVERITIES)}
_STATUS_ORDER = {"ISSUES": 0, "BLOCKED": 1, "PASSED": 2, "NOT_APPLICABLE": 3}


def _worst_status(checks: Sequence[dict]) -> dict[str, str]:
    """One status per check name; repeated checks (one per clearance rule) report the worst."""
    worst: dict[str, str] = {}
    for check in checks:
        current = worst.get(check["check"])
        if current is None or _STATUS_ORDER[check["status"]] < _STATUS_ORDER[current]:
            worst[check["check"]] = check["status"]
    return worst


def review(detail: dict, lines: Sequence[SourceLine], compare: tuple[dict, Sequence[SourceLine]] | None = None,
           include_rfi_drafts: bool = True) -> dict:
    checks: list[dict] = []
    issues: list[dict] = []
    for runner in (check_title_block, check_dimension_chains, check_schedule_tags, check_room_schedule, check_levels,
                   check_note_parameters):
        check, found = runner(detail, lines)
        checks.append(check)
        issues.extend(found)
    clearance_checks, clearance_issues = check_stated_clearances(detail, lines)
    checks.extend(clearance_checks)
    issues.extend(clearance_issues)
    revision_diff = None
    if compare is not None:
        revision_diff, diff_issues = compare_revisions(detail, lines, compare[0], compare[1])
        checks.append(_check(
            "REVISION_DIFF", "ISSUES" if diff_issues else "PASSED",
            f"Compared with rev {revision_diff['base_revision'] or '-'}: {revision_diff['added_line_count']} text line(s) added, "
            f"{revision_diff['removed_line_count']} removed.",
            f"与 {revision_diff['base_revision'] or '-'} 版对比：新增 {revision_diff['added_line_count']} 行文字，删除 {revision_diff['removed_line_count']} 行。",
        ))
        issues.extend(diff_issues)
    if not lines:
        checks.append(_check(
            "SOURCE_TEXT", "BLOCKED", "No vector text was extracted (raster or scanned sheet); text-based checks could not run.",
            "未提取到矢量文字（栅格或扫描图），文字类检查无法执行。", blocked_reason="NO_VECTOR_TEXT",
        ))
    unique: dict[str, dict] = {}
    for found in issues:
        unique.setdefault(found["id"], found)
    ordered = sorted(unique.values(), key=lambda item: (_SEVERITY_ORDER[item["severity"]], item["category"], item["id"]))
    if include_rfi_drafts:
        for found in ordered:
            if found["severity"] != "INFO":
                found["rfi_draft"] = rfi_draft(detail, found)
    document = detail["document"]
    fingerprint_source = json.dumps({
        "sha": document.get("sha256"), "review": REVIEW_VERSION,
        "confirmed": sorted(
            (item["id"], str(item.get("value")), str((item.get("properties") or {}).get("confirmed_at")))
            for item in detail["elements"] if is_confirmed(item)
        ),
        "compare": compare[0]["document"].get("sha256") if compare else None,
    }, sort_keys=True)
    return {
        "drawing_id": document["id"], "drawing_number": document.get("drawing_number"),
        "revision": document.get("revision"), "source_sha256": document.get("sha256"),
        "review_version": REVIEW_VERSION,
        "review_fingerprint": hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest(),
        "state": REVIEW_STATE, "label": "AI_GENERATED_DRAFT · NOT_FOR_CONSTRUCTION",
        "boundary": REVIEW_BOUNDARY, "boundary_zh": REVIEW_BOUNDARY_ZH,
        "summary": {
            "issue_count": len(ordered),
            "by_severity": {name: sum(item["severity"] == name for item in ordered) for name in SEVERITIES},
            "checks": _worst_status(checks),
        },
        "checks": checks, "issues": ordered, "revision_diff": revision_diff,
        "rfi_policy": "RFI drafts are text only. Nothing is sent from GlobalInfra; a person must approve and send through the project's document control.",
    }
