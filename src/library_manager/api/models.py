from __future__ import annotations

from fastapi import APIRouter, Query

from .deps import get_repo
from .envelope import envelope


router = APIRouter(prefix="/models", tags=["models"])


@router.get("/inventory")
def model_inventory(profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(get_repo(profile).model_inventory())
