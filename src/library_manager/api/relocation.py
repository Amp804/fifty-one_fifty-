from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from library_manager.relocation.service import RelocationPreviewRequest, RelocationService

from .deps import get_db
from .envelope import envelope


router = APIRouter(prefix="/roots", tags=["relocation"])


class RelocationPreviewBody(BaseModel):
    new_base_path: str
    destination_files: list[str] = []
    destination_collisions: list[str] = []
    max_samples: int = Field(default=25, ge=1, le=100)

    def to_domain(self) -> RelocationPreviewRequest:
        return RelocationPreviewRequest(
            new_base_path=self.new_base_path,
            destination_files=self.destination_files,
            destination_collisions=self.destination_collisions,
            max_samples=self.max_samples,
        )


@router.get("/{root_id}/locations")
def root_locations(root_id: str, profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(RelocationService(get_db(profile)).root_locations(root_id))


@router.get("/{root_id}/relocation-readiness")
def relocation_readiness(root_id: str, profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(RelocationService(get_db(profile)).relocation_readiness(root_id))


@router.post("/{root_id}/relocation/preview")
def relocation_preview(
    root_id: str,
    body: RelocationPreviewBody,
    profile: str = Query("fixture", pattern="^(production|fixture)$"),
):
    return envelope(RelocationService(get_db(profile)).relocation_preview(root_id, body.to_domain()))


@router.post("/{root_id}/relocation/validate-destination")
def validate_destination(
    root_id: str,
    body: RelocationPreviewBody,
    profile: str = Query("fixture", pattern="^(production|fixture)$"),
):
    return envelope(RelocationService(get_db(profile)).validate_destination(root_id, body.to_domain()))
