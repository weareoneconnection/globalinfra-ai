"""Quantity takeoff (工程量计算) from confirmed drawing geometry and parameters only.

Each BQ line carries its formula, its inputs and the elements it was computed
from.  A line whose inputs are not all engineer-confirmed is emitted as
``BLOCKED`` with the reason -- it is never estimated.  The takeoff extends the
audited footprint-area calculation already used by drawing Q&A
(:func:`app.drawings._footprint_area_m2`).
"""
from __future__ import annotations

import csv
import io
import math
import re
import zipfile
from typing import Callable, Sequence
from xml.sax.saxutils import escape

from .drawing_lexicon import read_text
from .drawing_review import (
    SourceLine,
    cite_element,
    cite_line,
    confirmed_parameter,
    is_confirmed,
    is_geometry,
    metres_per_source_unit,
    paper_rect,
    paper_segment,
    plan_tag_occurrences,
    schedule_rows,
)

TAKEOFF_VERSION = "globalinfra.drawing-takeoff.v1"
TAKEOFF_LABEL = "DRAFT QUANTITIES · NOT_FOR_CONSTRUCTION · NOT FOR TENDER WITHOUT QS CHECK"
TAKEOFF_BOUNDARY = (
    "Quantities are computed only from engineer-confirmed geometry, scale, storey height, wall thickness and "
    "schedule rows. Lines with unconfirmed inputs are BLOCKED, not estimated. Each confirmed wall line is "
    "measured once as a wall run; do not confirm both faces of the same wall."
)
TAKEOFF_BOUNDARY_ZH = (
    "工程量仅由工程师已确认的几何、比例、层高、墙厚和门窗表行计算；输入未确认的条目标记为 BLOCKED，不做估算。"
    "每条已确认墙线按一道墙计长，同一道墙不要同时确认两侧边线。"
)
_SIZE = re.compile(r"(\d{3,5})\s*[X×x]\s*(\d{3,5})")
_UNIT_TO_M = {"mm": 0.001, "cm": 0.01, "m": 1.0}


def _line(
    item: str, section: str, description: str, unit: str, quantity: float | None, *,
    formula: str, inputs: dict, citations: list[dict], status: str = "COMPUTED",
    blocked_reason: str | None = None, basis: str = "CONFIRMED_GEOMETRY", description_zh: str | None = None,
) -> dict:
    return {
        "item": item, "section": section, "description": description,
        "description_zh": description_zh if description_zh is not None else read_text(description)["zh"],
        "unit": unit, "quantity": None if quantity is None else round(quantity, 3),
        "status": status, "blocked_reason": blocked_reason, "formula": formula,
        "inputs": inputs, "basis": basis, "citations": citations[:40],
        "source": "; ".join(
            f"{citation.get('element_id') or 'text'}@p{citation.get('page')}"
            for citation in citations[:6] if citation.get("page") is not None
        ),
    }


def _blocked(item: str, section: str, description: str, unit: str, reason: str, explanation: str,
             citations: list[dict] | None = None, description_zh: str | None = None) -> dict:
    return _line(
        item, section, description, unit, None, formula=explanation, inputs={}, citations=citations or [],
        status="BLOCKED", blocked_reason=reason, basis="NOT_COMPUTED", description_zh=description_zh,
    )


def _wall_length_units(detail: dict, item: dict) -> float:
    properties = item.get("properties") or {}
    try:
        length = float(properties.get("line_length_points"))
        if length > 0:
            return length
    except (TypeError, ValueError):
        pass
    segment = paper_segment(detail, item)
    return math.dist(segment[0], segment[1]) if segment else 0.0


def _parallel_pairs(detail: dict, walls: Sequence[dict], thickness_m: float | None, factor: float) -> list[tuple[dict, dict, float]]:
    """Confirmed wall lines that look like the two faces of one wall (possible double count)."""
    pairs: list[tuple[dict, dict, float]] = []
    segments = [(wall, paper_segment(detail, wall)) for wall in walls]
    segments = [(wall, segment) for wall, segment in segments if segment]
    limit = (thickness_m * 1.6) if thickness_m else 0.4
    for index, (first, (a1, a2)) in enumerate(segments):
        angle1 = math.atan2(a2[1] - a1[1], a2[0] - a1[0]) % math.pi
        for second, (b1, b2) in segments[index + 1:]:
            angle2 = math.atan2(b2[1] - b1[1], b2[0] - b1[0]) % math.pi
            if min(abs(angle1 - angle2), math.pi - abs(angle1 - angle2)) > math.radians(2):
                continue
            direction = (math.cos(angle1), math.sin(angle1))
            normal = (-direction[1], direction[0])
            offset = abs((b1[0] - a1[0]) * normal[0] + (b1[1] - a1[1]) * normal[1]) * factor
            project = lambda point: point[0] * direction[0] + point[1] * direction[1]  # noqa: E731
            lo1, hi1 = sorted((project(a1), project(a2)))
            lo2, hi2 = sorted((project(b1), project(b2)))
            overlap = min(hi1, hi2) - max(lo1, lo2)
            shorter = min(hi1 - lo1, hi2 - lo2)
            if 0 < offset <= limit and shorter > 0 and overlap / shorter >= 0.5:
                pairs.append((first, second, offset))
    return pairs


def compute_takeoff(detail: dict, lines: Sequence[SourceLine], footprint_area: Callable[[dict], float | None]) -> dict:
    document = detail["document"]
    drawing_id = document["id"]
    elements = detail["elements"]
    result_lines: list[dict] = []
    warnings: list[dict] = []
    factor, calibration = metres_per_source_unit(detail)
    height = confirmed_parameter(detail, "height")
    thickness = confirmed_parameter(detail, "wall_thickness")
    unit = confirmed_parameter(detail, "unit")
    height_m = float(height["value"]) if height else None
    thickness_m = float(thickness["value"]) if thickness else None
    calibration_citation = [cite_element(calibration)] if calibration else []
    rows = schedule_rows(detail)
    schedule_codes = {str(row["properties"]["row_code"]).strip().upper() for row in rows}

    def opening_code(item: dict) -> str | None:
        token = str(item.get("value") or "").strip().split(" ")[0].upper()
        return token if token in schedule_codes else None

    # Geometry confirmed under a schedule code (e.g. "FD1") is an opening, not
    # a wall run or a room, so it never enters length or area lines.
    confirmed_geometry = [
        item for item in elements if is_geometry(item) and is_confirmed(item) and not opening_code(item)
    ]
    footprints = [
        item for item in confirmed_geometry
        if str(item["properties"].get("geometry_type")).upper() in {"RECTANGLE_FOOTPRINT", "POLYGON_FOOTPRINT"}
    ]
    walls = [
        item for item in confirmed_geometry
        if item["type"] == "WALL" and str(item["properties"].get("geometry_type")).upper() == "LINE"
    ]
    scale_text = f"scale {calibration['value']}" if calibration else "unconfirmed scale"

    # A. Floor area per confirmed room footprint --------------------------------
    if not footprints:
        result_lines.append(_blocked(
            "A", "FLOOR_AREA", "Floor area per room", "m²", "NO_CONFIRMED_ROOM_FOOTPRINT",
            "Confirm each room's closed footprint (and name it) in the drawing workbench.",
            description_zh="各房间楼地面面积",
        ))
    for index, item in enumerate(footprints, start=1):
        name = str(item.get("value") or item["label"])
        if factor is None:
            result_lines.append(_blocked(
                f"A.{index}", "FLOOR_AREA", f"Floor area - {name}", "m²", "SCALE_NOT_CONFIRMED",
                "Footprint is confirmed but the scale/calibration is not.", [cite_element(item)],
            ))
            continue
        area = footprint_area(item)
        if area is None:
            result_lines.append(_blocked(
                f"A.{index}", "FLOOR_AREA", f"Floor area - {name}", "m²", "FOOTPRINT_AREA_UNAVAILABLE",
                "The confirmed footprint has no measurable closed outline.", [cite_element(item)],
            ))
            continue
        source_area = item["properties"].get("source_area_points2")
        result_lines.append(_line(
            f"A.{index}", "FLOOR_AREA", f"Floor area - {name}", "m²", area,
            formula="source_area × (metres per source unit)²",
            inputs={"source_area_units2": source_area, "metres_per_source_unit": factor, "scale": scale_text},
            citations=[cite_element(item)] + calibration_citation,
        ))

    # B. Wall length -------------------------------------------------------------
    wall_lengths: list[tuple[dict, float]] = []
    if not walls:
        result_lines.append(_blocked(
            "B", "WALL_LENGTH", "Wall length", "m", "NO_CONFIRMED_WALL_LINE",
            "Confirm wall centre lines in the drawing workbench.", description_zh="墙体长度",
        ))
    elif factor is None:
        result_lines.append(_blocked(
            "B", "WALL_LENGTH", "Wall length", "m", "SCALE_NOT_CONFIRMED",
            "Wall lines are confirmed but the scale/calibration is not.", [cite_element(wall) for wall in walls],
            description_zh="墙体长度",
        ))
    else:
        for index, wall in enumerate(walls, start=1):
            length = _wall_length_units(detail, wall) * factor
            wall_lengths.append((wall, length))
            result_lines.append(_line(
                f"B.{index}", "WALL_LENGTH", f"Wall length - {wall.get('value') or wall['label']}", "m", length,
                formula="line length × metres per source unit",
                inputs={"line_length_units": round(_wall_length_units(detail, wall), 6), "metres_per_source_unit": factor,
                        "scale": scale_text},
                citations=[cite_element(wall)] + calibration_citation,
            ))
        total_length = sum(length for _, length in wall_lengths)
        result_lines.append(_line(
            "B.T", "WALL_LENGTH", "Total confirmed wall length", "m", total_length,
            formula="Σ confirmed wall lengths", inputs={"wall_count": len(wall_lengths)},
            citations=[cite_element(wall) for wall, _ in wall_lengths] + calibration_citation,
            description_zh="已确认墙体总长",
        ))
        for first, second, offset in _parallel_pairs(detail, walls, thickness_m, factor):
            warnings.append({
                "code": "POSSIBLE_DOUBLE_COUNTED_WALL",
                "message": f"Confirmed lines {first['id']} and {second['id']} are parallel {offset * 1000:.0f} mm apart "
                           "and may be the two faces of one wall; wall length may be double counted.",
                "message_zh": f"已确认线 {first['id']} 与 {second['id']} 平行、相距 {offset * 1000:.0f} mm，可能是同一道墙的两侧边线，墙长可能重复计算。",
                "citations": [cite_element(first), cite_element(second)],
            })

    # C. Masonry volume ---------------------------------------------------------
    missing = [
        reason for reason, present in (
            ("NO_CONFIRMED_WALL_LENGTH", bool(wall_lengths)),
            ("STOREY_HEIGHT_NOT_CONFIRMED", height is not None),
            ("WALL_THICKNESS_NOT_CONFIRMED", thickness is not None),
        ) if not present
    ]
    total_length = sum(length for _, length in wall_lengths)
    parameter_citations = [cite_element(row) for row in (height, thickness) if row]
    if missing:
        result_lines.append(_blocked(
            "C", "MASONRY", "Masonry wall volume", "m³", " + ".join(missing),
            "Needs confirmed wall length, storey height and wall thickness.",
            parameter_citations, description_zh="砌体墙体积",
        ))
    else:
        result_lines.append(_line(
            "C", "MASONRY", f"Masonry wall volume ({thickness_m * 1000:.0f} mm, {height_m:.2f} m high)", "m³",
            total_length * height_m * thickness_m,
            formula="Σ wall length × confirmed storey height × confirmed wall thickness",
            inputs={"wall_length_m": round(total_length, 3), "storey_height_m": height_m, "wall_thickness_m": thickness_m},
            citations=[cite_element(wall) for wall, _ in wall_lengths] + parameter_citations + calibration_citation,
            description_zh=f"砌体墙体积（墙厚 {thickness_m * 1000:.0f} mm，高 {height_m:.2f} m）",
        ))

    # D. Plaster, both faces, with confirmed opening deductions ------------------
    confirmed_rows = {str(row["properties"]["row_code"]).strip(): row for row in rows if is_confirmed(row)}
    openings: list[tuple[dict, dict | None]] = []
    for item in elements:
        if not is_confirmed(item) or item["type"] in {"PARAMETER", "METADATA", "SCHEDULE_ITEM"}:
            continue
        code = opening_code(item)
        if code:
            row = next((row for key, row in confirmed_rows.items() if key.upper() == code), None)
            openings.append((item, row))
    if height is None or not wall_lengths:
        result_lines.append(_blocked(
            "D", "PLASTER", "Cement plaster, both faces", "m²",
            " + ".join(reason for reason in missing if reason != "WALL_THICKNESS_NOT_CONFIRMED") or "STOREY_HEIGHT_NOT_CONFIRMED",
            "Needs confirmed wall length and storey height.", parameter_citations, description_zh="墙面水泥抹灰（双面）",
        ))
    else:
        gross = 2 * total_length * height_m
        result_lines.append(_line(
            "D.1", "PLASTER", "Cement plaster, both faces - gross", "m²", gross,
            formula="2 faces × Σ wall length × confirmed storey height",
            inputs={"wall_length_m": round(total_length, 3), "storey_height_m": height_m, "faces": 2},
            citations=[cite_element(wall) for wall, _ in wall_lengths] + ([cite_element(height)] if height else []),
            description_zh="墙面水泥抹灰（双面）毛面积",
        ))
        unit_factor = _UNIT_TO_M.get(str(unit["value"]).lower()) if unit else None
        deduction_total = 0.0
        for index, (item, row) in enumerate(openings, start=2):
            code = str(item.get("value")).split(" ")[0]
            size = _SIZE.search(" ".join(row["properties"].get("sizes") or []) or str(row["value"])) if row else None
            if row is None or size is None or unit_factor is None:
                reason = (
                    "SCHEDULE_ROW_NOT_CONFIRMED" if row is None
                    else "UNIT_NOT_CONFIRMED" if unit_factor is None else "SCHEDULE_SIZE_NOT_READABLE"
                )
                result_lines.append(_blocked(
                    f"D.{index}", "PLASTER", f"Deduct opening {code}", "m²", reason,
                    "Opening deduction needs a confirmed opening, its confirmed schedule row with W x H and a confirmed unit.",
                    [cite_element(item)] + ([cite_element(row)] if row else []),
                ))
                continue
            width_m, height_open_m = int(size.group(1)) * unit_factor, int(size.group(2)) * unit_factor
            deduction = 2 * width_m * height_open_m
            deduction_total += deduction
            result_lines.append(_line(
                f"D.{index}", "PLASTER", f"Deduct opening {code} ({size.group(0)})", "m²", -deduction,
                formula="− 2 faces × schedule width × schedule height",
                inputs={"width_m": width_m, "height_m": height_open_m, "faces": 2, "unit": unit["value"]},
                citations=[cite_element(item), cite_element(row), cite_element(unit)],
                basis="CONFIRMED_OPENING_X_CONFIRMED_SCHEDULE_ROW",
            ))
        applied = sum(1 for line in result_lines if line["section"] == "PLASTER" and line["quantity"] is not None and line["quantity"] < 0)
        net_description = (
            "Cement plaster, both faces - net" if applied
            else "Cement plaster, both faces - gross (no confirmed openings deducted)"
        )
        result_lines.append(_line(
            "D.T", "PLASTER", net_description, "m²", gross - deduction_total,
            formula="gross − Σ confirmed opening deductions",
            inputs={"gross_m2": round(gross, 3), "deductions_m2": round(deduction_total, 3), "openings_deducted": applied},
            citations=[cite_element(wall) for wall, _ in wall_lengths][:10],
            description_zh="墙面水泥抹灰（双面）净面积" if applied else "墙面水泥抹灰（双面）——未扣除洞口（无已确认洞口）",
        ))
        if not applied:
            warnings.append({
                "code": "NO_CONFIRMED_OPENINGS",
                "message": "No opening is confirmed, so the plaster quantity is gross. Confirm door/window positions "
                           "(name them with their schedule code, e.g. FD1) to deduct them.",
                "message_zh": "没有已确认的洞口，抹灰量为毛面积。请确认门窗位置并以门窗表编号（如 FD1）命名后再扣减。",
                "citations": [],
            })

    # E. Door / window counts from schedules ------------------------------------
    occurrences = plan_tag_occurrences(detail, lines)
    if not rows:
        result_lines.append(_blocked(
            "E", "OPENINGS", "Doors and windows", "nr", "NO_SCHEDULE_ROWS",
            "No door/window schedule rows were reconstructed from the sheet.", description_zh="门窗数量",
        ))
    seen: set[str] = set()
    for index, row in enumerate(rows, start=1):
        code = str(row["properties"]["row_code"]).strip()
        if code in seen:
            continue
        seen.add(code)
        kind = str(row["properties"].get("schedule_kind") or "OPENING").title()
        description = f"{kind} {code} - {row['value']}"
        tags = occurrences.get(code, [])
        tag_citations = [cite_line(line, drawing_id) for line in tags]
        if not is_confirmed(row):
            result_lines.append(_blocked(
                f"E.{index}", "OPENINGS", description, "nr", "SCHEDULE_ROW_NOT_CONFIRMED",
                "Confirm this schedule row in the drawing workbench before it is counted.",
                [cite_element(row)] + tag_citations,
            ))
            continue
        quantity = row["properties"].get("quantity")
        if isinstance(quantity, int) and quantity > 0:
            result_lines.append(_line(
                f"E.{index}", "OPENINGS", description, "nr", quantity, formula="explicit quantity stated in the schedule row",
                inputs={"schedule_quantity": quantity}, citations=[cite_element(row)],
                basis="EXPLICIT_SCHEDULE_QUANTITY",
            ))
        elif tags:
            result_lines.append(_line(
                f"E.{index}", "OPENINGS", description, "nr", len(tags),
                formula=f"count of {code} tags on the sheet outside the schedule",
                inputs={"tag_occurrences": len(tags)}, citations=[cite_element(row)] + tag_citations,
                basis="PLAN_TAG_OCCURRENCES",
            ))
        else:
            result_lines.append(_blocked(
                f"E.{index}", "OPENINGS", description, "nr", "NO_QUANTITY_EVIDENCE",
                f"The schedule row states no quantity and no {code} tag was found on the plan.", [cite_element(row)],
            ))
    if any(line["basis"] == "PLAN_TAG_OCCURRENCES" for line in result_lines):
        warnings.append({
            "code": "TAG_COUNT_BASIS",
            "message": "Door/window counts are tag occurrences on this sheet; confirm tags are not repeated in sections or details.",
            "message_zh": "门窗数量为本图上编号标注的出现次数；请确认剖面或详图中没有重复标注。",
            "citations": [],
        })
    computed = [line for line in result_lines if line["status"] == "COMPUTED"]
    blocked = [line for line in result_lines if line["status"] == "BLOCKED"]
    return {
        "drawing_id": drawing_id, "drawing_number": document.get("drawing_number"),
        "revision": document.get("revision"), "source_sha256": document.get("sha256"),
        "takeoff_version": TAKEOFF_VERSION, "label": TAKEOFF_LABEL,
        "boundary": TAKEOFF_BOUNDARY, "boundary_zh": TAKEOFF_BOUNDARY_ZH,
        "confirmed_inputs": {
            "scale_or_calibration": calibration["value"] if calibration else None,
            "unit": unit["value"] if unit else None,
            "storey_height_m": height_m, "wall_thickness_m": thickness_m,
            "confirmed_footprints": len(footprints), "confirmed_wall_lines": len(walls),
            "confirmed_schedule_rows": len(confirmed_rows), "confirmed_openings": len(openings),
        },
        "summary": {"computed": len(computed), "blocked": len(blocked), "lines": len(result_lines)},
        "lines": result_lines, "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# BQ export (CSV / XLSX). XLSX is written directly as SpreadsheetML so the
# export needs no extra dependency.
# ---------------------------------------------------------------------------

BQ_COLUMNS = ("Item", "Description", "Description (ZH)", "Unit", "Quantity", "Status", "Formula", "Source")


def _bq_rows(takeoff: dict) -> list[list]:
    rows: list[list] = []
    for line in takeoff["lines"]:
        rows.append([
            line["item"], line["description"], line["description_zh"], line["unit"],
            "" if line["quantity"] is None else line["quantity"],
            line["status"] if line["status"] != "BLOCKED" else f"BLOCKED: {line['blocked_reason']}",
            line["formula"], line["source"],
        ])
    return rows


def _preamble(takeoff: dict) -> list[list]:
    return [
        ["GlobalInfra AI - Bill of Quantities (draft)"],
        [takeoff["label"]],
        [f"Drawing {takeoff['drawing_number'] or takeoff['drawing_id']} Rev {takeoff['revision'] or '-'}"],
        [f"Source SHA-256 {takeoff['source_sha256']}"],
        [takeoff["boundary"]],
        [],
    ]


def export_csv(takeoff: dict) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    for row in _preamble(takeoff):
        writer.writerow(row)
    writer.writerow(BQ_COLUMNS)
    for row in _bq_rows(takeoff):
        writer.writerow(row)
    return ("﻿" + buffer.getvalue()).encode("utf-8")


def _column(index: int) -> str:
    name = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def _xml_text(value: object) -> str:
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value))
    return escape(text)


def export_xlsx(takeoff: dict) -> bytes:
    rows = _preamble(takeoff) + [list(BQ_COLUMNS)] + _bq_rows(takeoff)
    header_row = len(_preamble(takeoff)) + 1
    sheet_rows: list[str] = []
    for row_index, row in enumerate(rows, start=1):
        cells = []
        for column_index, value in enumerate(row):
            ref = f"{_column(column_index)}{row_index}"
            style = ' s="1"' if row_index == header_row else ""
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                cells.append(f'<c r="{ref}"{style}><v>{value}</v></c>')
            elif value != "":
                cells.append(f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{_xml_text(value)}</t></is></c>')
        sheet_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    widths = (8, 48, 36, 7, 12, 34, 48, 40)
    columns = "".join(
        f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>' for index, width in enumerate(widths, start=1)
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<cols>{columns}</cols><sheetData>{"".join(sheet_rows)}</sheetData></worksheet>'
    )
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            '</Types>'
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        ),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="BQ draft" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>'
        ),
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
            '</styleSheet>'
        ),
        "xl/worksheets/sheet1.xml": sheet,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            info = zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    return buffer.getvalue()
