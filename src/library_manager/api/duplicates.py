from __future__ import annotations

from fastapi import APIRouter, Query

from .deps import get_repo
from .envelope import envelope


router = APIRouter(prefix="/duplicates", tags=["duplicates"])


@router.get("/exact-families")
def exact_families(limit: int | None = Query(None, ge=1, le=1000), profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(get_repo(profile).exact_families(limit=limit))


@router.get("/perceptual-candidates")
def perceptual_candidates(limit: int | None = Query(None, ge=1, le=1000), profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(get_repo(profile).perceptual_candidates(limit=limit))

