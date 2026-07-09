from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from library_manager.tag_audit.scanner import (
    get_tag_audit_run,
    list_tag_audit_candidates,
    list_tag_audit_evidence,
    list_tag_audit_proposals,
    list_tag_audit_runs,
)

from .deps import get_db
from .envelope import envelope


router = APIRouter(prefix="/tag-audit", tags=["tag-audit"])


@router.get("/runs")
def runs(
    limit: int | None = Query(None, ge=1, le=1000),
    offset: int | None = Query(None, ge=0),
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    return envelope(list_tag_audit_runs(get_db(profile), limit=limit, offset=offset))


@router.get("/runs/{run_key}")
def run_detail(run_key: str, profile: str = Query("production", pattern="^(production|fixture)$")):
    row = get_tag_audit_run(get_db(profile), run_key)
    if row is None:
        raise HTTPException(status_code=404, detail="Tag audit run not found")
    return envelope(row)


@router.get("/runs/{run_key}/candidates")
def run_candidates(
    run_key: str,
    limit: int | None = Query(None, ge=1, le=1000),
    offset: int | None = Query(None, ge=0),
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    payload = list_tag_audit_candidates(get_db(profile), run_key, limit=limit, offset=offset)
    if not payload["run_exists"]:
        raise HTTPException(status_code=404, detail="Tag audit run not found")
    return envelope(payload)


@router.get("/runs/{run_key}/proposals")
def run_proposals(
    run_key: str,
    limit: int | None = Query(None, ge=1, le=1000),
    offset: int | None = Query(None, ge=0),
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    payload = list_tag_audit_proposals(get_db(profile), run_key, limit=limit, offset=offset)
    if not payload["run_exists"]:
        raise HTTPException(status_code=404, detail="Tag audit run not found")
    return envelope(payload)


@router.get("/runs/{run_key}/evidence")
def run_evidence(
    run_key: str,
    limit: int | None = Query(None, ge=1, le=1000),
    offset: int | None = Query(None, ge=0),
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    payload = list_tag_audit_evidence(get_db(profile), run_key, limit=limit, offset=offset)
    if not payload["run_exists"]:
        raise HTTPException(status_code=404, detail="Tag audit run not found")
    return envelope(payload)
