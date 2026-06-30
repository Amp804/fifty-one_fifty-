from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from .deps import get_repo
from .envelope import envelope


router = APIRouter(prefix="/people", tags=["people"])


@router.get("")
def list_people(
    limit: int | None = Query(None, ge=1, le=1000),
    offset: int | None = Query(None, ge=0),
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    return envelope(get_repo(profile).people(limit=limit, offset=offset))


@router.get("/{person_id}")
def get_person(person_id: str, profile: str = Query("production", pattern="^(production|fixture)$")):
    row = get_repo(profile).person(person_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Person not found")
    return envelope(row)


@router.get("/{person_id}/candidates")
def get_person_candidates(person_id: str, limit: int | None = Query(None, ge=1, le=1000), profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(get_repo(profile).person_candidates(person_id, limit=limit))

