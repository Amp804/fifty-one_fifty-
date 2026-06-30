from __future__ import annotations

from fastapi import APIRouter, Query

from .deps import get_repo
from .envelope import envelope


router = APIRouter(prefix="/datasets", tags=["datasets"])


@router.get("")
def list_datasets(profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(get_repo(profile).datasets())

