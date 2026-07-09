from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class SimilarFaceRequest(BaseModel):
    search_mode: Literal["identity", "compatible"] = "identity"
    anchor_file_id: int | None = None
    anchor_path: str | None = None
    face_index: int = 0
    top_k: int = Field(default=25, ge=1, le=100)
    candidate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    minimum_similarity: float = Field(default=0.0, ge=-1.0, le=1.0)
    maximum_similarity: float | None = Field(default=None, ge=-1.0, le=1.0)
    exclude_same_file: bool = True
    exclude_exact_duplicates: bool = False
    exclude_same_folder: bool = False
    exclude_confirmed_same_identity: bool = False
    unassigned_only: bool = False
    root_filters: list[str] | None = None
    diversify_by_person_or_folder: bool = False


class CompatibleFaceRequest(SimilarFaceRequest):
    search_mode: Literal["compatible"] = "compatible"
    minimum_similarity: float = Field(default=0.55, ge=-1.0, le=1.0)
    maximum_similarity: float | None = Field(default=0.92, ge=-1.0, le=1.0)
    exclude_exact_duplicates: bool = True
    exclude_same_folder: bool = True
    exclude_confirmed_same_identity: bool = True
    diversify_by_person_or_folder: bool = True


class SimilarFaceCandidate(BaseModel):
    file_id: int
    face_id: int
    face_index: int
    root_name: str | None
    relative_path: str | None
    absolute_path: str | None
    display_path: str
    similarity: float
    face_detection_confidence: float | None
    face_bounding_box: list[float] | None
    face_quality_metrics: dict[str, Any]
    current_identity_evidence: list[dict[str, Any]]
    duplicate_family_evidence: list[dict[str, Any]]
    same_folder: bool
    same_source_event: bool | None
    embedding_model: str | None
    embedding_model_version: str | None
    processing_status: str | None


class SimilarFaceResponse(BaseModel):
    anchor: dict[str, Any]
    method: str
    search_mode: str = "identity"
    compatibility_band: dict[str, float | None] | None = None
    candidates_scanned: int
    candidates_returned: int
    candidates: list[SimilarFaceCandidate]
    warnings: list[str] = []
