from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from library_manager.config import load_config
from library_manager.root_inventory import RootInventoryService

from .deps import get_repo
from .envelope import envelope


router = APIRouter(prefix="/roots", tags=["roots"])


@router.get("")
def list_roots(profile: str = Query("production", pattern="^(production|fixture)$")):
    service = RootInventoryService(get_repo(profile), load_config())
    return envelope(service.list_roots())


@router.get("/{root_id}")
def get_root(root_id: str, profile: str = Query("production", pattern="^(production|fixture)$")):
    service = RootInventoryService(get_repo(profile), load_config())
    row = service.get_root(root_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Root not found")
    return envelope(row)
