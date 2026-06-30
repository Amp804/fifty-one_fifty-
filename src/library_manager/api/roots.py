from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from .deps import get_repo
from .envelope import envelope


router = APIRouter(prefix="/roots", tags=["roots"])


@router.get("")
def list_roots(profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(get_repo(profile).roots())


@router.get("/{root_id}")
def get_root(root_id: str, profile: str = Query("production", pattern="^(production|fixture)$")):
    row = get_repo(profile).root(root_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Root not found")
    return envelope(row)

