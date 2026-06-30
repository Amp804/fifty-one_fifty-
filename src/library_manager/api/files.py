from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from .deps import get_repo
from .envelope import envelope


router = APIRouter(prefix="/files", tags=["files"])


@router.get("")
def list_files(
    limit: int | None = Query(None, ge=1, le=1000),
    offset: int | None = Query(None, ge=0),
    root: str | None = None,
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    return envelope(get_repo(profile).files(limit=limit, offset=offset, root=root))


@router.get("/{file_id}")
def get_file(file_id: int, profile: str = Query("production", pattern="^(production|fixture)$")):
    row = get_repo(profile).file(file_id)
    if row is None:
        raise HTTPException(status_code=404, detail="File not found")
    return envelope(row)


@router.get("/{file_id}/faces")
def get_file_faces(file_id: int, profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(get_repo(profile).file_faces(file_id))

