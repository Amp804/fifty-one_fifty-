from __future__ import annotations

from fastapi import APIRouter, Query

from library_manager.image_io.decode_report import list_decode_failures, summarize_decode_failures

from .deps import get_db, get_repo
from .envelope import envelope


router = APIRouter(prefix="/processing", tags=["processing"])


@router.get("/gaps")
def gaps(limit: int | None = Query(None, ge=1, le=1000), profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(get_repo(profile).processing_gaps(limit=limit))


@router.get("/decode-failures")
def decode_failures(limit: int | None = Query(100, ge=1, le=1000), profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(list_decode_failures(get_db(profile), limit=limit))


@router.get("/decode-failures/summary")
def decode_failure_summary(profile: str = Query("production", pattern="^(production|fixture)$")):
    rows = list_decode_failures(get_db(profile))
    return envelope(summarize_decode_failures(rows))

