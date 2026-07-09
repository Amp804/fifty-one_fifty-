from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from library_manager.search_capabilities import get_search_capability, search_capability_registry

from .deps import get_db
from .envelope import envelope


router = APIRouter(prefix="/search", tags=["search"])


@router.get("/capabilities")
def capabilities(profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(search_capability_registry(get_db(profile)))


@router.get("/capabilities/{search_id}")
def capability(search_id: str, profile: str = Query("production", pattern="^(production|fixture)$")):
    item = get_search_capability(get_db(profile), search_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Search capability not found")
    return envelope(item)
