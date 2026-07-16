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
    destination_files: list[str] = Field(default_factory=list)
    destination_collisions: list[str] = Field(default_factory=list)
    max_samples: int = Field(default=25, ge=1, le=100)
    requested_root_ids: list[str] = Field(default_factory=list)
    proposed_root_paths: dict[str, str] = Field(default_factory=dict)
    filesystem_check_limit: int = Field(default=25, ge=1, le=250)
    hash_sample_limit: int = Field(default=25, ge=1, le=250)
    verify_hashes: bool = False
    verify_all_hashes: bool = False
    large_validation_threshold: int = Field(default=50_000, ge=0)
    allow_large_validation: bool = False

    def to_domain(self) -> RelocationPreviewRequest:
        return RelocationPreviewRequest(
            new_base_path=self.new_base_path,
            destination_files=self.destination_files,
            destination_collisions=self.destination_collisions,
            max_samples=self.max_samples,
            requested_root_ids=self.requested_root_ids,
            proposed_root_paths=self.proposed_root_paths,
            filesystem_check_limit=self.filesystem_check_limit,
            hash_sample_limit=self.hash_sample_limit,
            verify_hashes=self.verify_hashes,
            verify_all_hashes=self.verify_all_hashes,
            large_validation_threshold=self.large_validation_threshold,
            allow_large_validation=self.allow_large_validation,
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
