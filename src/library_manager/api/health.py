from __future__ import annotations

from fastapi import APIRouter, Query

from .deps import get_repo
from .envelope import envelope


router = APIRouter(tags=["health"])


@router.get("/health")
def health(profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(get_repo(profile).health())

