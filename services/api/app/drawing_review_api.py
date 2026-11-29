"""Drawing review (图纸会审) and quantity takeoff (工程量计算) endpoints.

Both are read-only over the immutable source drawing and its audited
confirmations: they persist nothing, so every response can be recomputed and
its ``review_fingerprint`` / ``source_sha256`` compared.  Neither endpoint can
send an RFI; drafts are returned as text for a person to approve.
"""
from __future__ import annotations

from collections import OrderedDict
from threading import Lock
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .database import get_db
from .drawing_review import SourceLine, review
from .drawing_takeoff import compute_takeoff, export_csv, export_xlsx
from .drawings import _content_disposition, _detail, _footprint_area_m2, _get_document, _parse_pdf
from .models import DrawingDocument
from .security import Principal, get_principal

router = APIRouter(prefix="/drawings", tags=["drawing-review"])
_LINE_CACHE: "OrderedDict[str, tuple[SourceLine, ...]]" = OrderedDict()
_LINE_CACHE_LOCK = Lock()
_LINE_CACHE_SIZE = 8


class ReviewDrawingRequest(BaseModel):
    compare_to_drawing_id: str | None = Field(default=None, min_length=3, max_length=64)
    include_rfi_drafts: bool = True


def source_lines(document: DrawingDocument) -> tuple[SourceLine, ...]:
    """Re-read exact text lines from the immutable source (cached by SHA-256)."""
    if document.file_type != "pdf" or not document.original_content:
        return ()
    with _LINE_CACHE_LOCK:
        cached = _LINE_CACHE.get(document.sha256)
        if cached is not None:
            _LINE_CACHE.move_to_end(document.sha256)
            return cached
    pages = _parse_pdf(document.original_content)
    lines = tuple(
        SourceLine(line.page, line.text, tuple(float(value) for value in line.bbox))  # type: ignore[arg-type]
        for page in pages for line in page.lines
    )
    with _LINE_CACHE_LOCK:
        _LINE_CACHE[document.sha256] = lines
        while len(_LINE_CACHE) > _LINE_CACHE_SIZE:
            _LINE_CACHE.popitem(last=False)
    return lines


def _normal_number(value: str | None) -> str:
    return (value or "").replace("_", "/").strip().upper()


def build_review(db: Session, document: DrawingDocument, principal: Principal,
                 compare_to: str | None = None, include_rfi_drafts: bool = True) -> dict:
    detail = _detail(db, document)
    lines = source_lines(document)
    compare = None
    if compare_to:
        if compare_to == document.id:
            raise HTTPException(422, "Choose a different upload to compare against")
        other = _get_document(db, compare_to, principal)
        if not document.drawing_number or _normal_number(other.drawing_number) != _normal_number(document.drawing_number):
            raise HTTPException(
                422, "Revision comparison needs two uploads with the same drawing number"
            )
        compare = (_detail(db, other), source_lines(other))
    return review(detail, lines, compare, include_rfi_drafts=include_rfi_drafts)


def build_takeoff(db: Session, document: DrawingDocument) -> dict:
    detail = _detail(db, document)
    lines = source_lines(document)
    return compute_takeoff(detail, lines, lambda item: _footprint_area_m2(document, detail, item))


@router.post("/{drawing_id}/review")
async def review_drawing(
    drawing_id: str, payload: ReviewDrawingRequest | None = None,
    principal: Principal = Depends(get_principal), db: Session = Depends(get_db),
):
    payload = payload or ReviewDrawingRequest()
    document = _get_document(db, drawing_id, principal)
    if payload.compare_to_drawing_id:
        _get_document(db, payload.compare_to_drawing_id, principal)
    # PDF re-reading is CPU bound; keep it off the event loop.
    await run_in_threadpool(source_lines, document)
    return build_review(db, document, principal, payload.compare_to_drawing_id, payload.include_rfi_drafts)


@router.get("/{drawing_id}/takeoff")
async def drawing_takeoff(
    drawing_id: str, principal: Principal = Depends(get_principal), db: Session = Depends(get_db),
):
    document = _get_document(db, drawing_id, principal)
    await run_in_threadpool(source_lines, document)
    return build_takeoff(db, document)


@router.get("/{drawing_id}/takeoff/export")
async def drawing_takeoff_export(
    drawing_id: str, format: Literal["csv", "xlsx"] = Query(default="xlsx"),
    principal: Principal = Depends(get_principal), db: Session = Depends(get_db),
):
    document = _get_document(db, drawing_id, principal)
    await run_in_threadpool(source_lines, document)
    takeoff = build_takeoff(db, document)
    stem = (document.drawing_number or document.id).replace("/", "_")
    rev = (document.revision or "x").replace("/", "_")
    if format == "csv":
        content, media_type, filename = export_csv(takeoff), "text/csv; charset=utf-8", f"{stem}_rev{rev}_BQ_DRAFT.csv"
    else:
        content = export_xlsx(takeoff)
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"{stem}_rev{rev}_BQ_DRAFT.xlsx"
    return Response(
        content=content, media_type=media_type,
        headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": _content_disposition(filename, "attachment"),
            "X-GlobalInfra-Label": "DRAFT_NOT_FOR_CONSTRUCTION",
            "X-Source-SHA256": document.sha256,
        },
    )
