from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class SimilarFaceRequest(BaseModel):
    anchor_file_id: int | None = None
    anchor_path: str | None = None
    face_index: int = 0
    top_k: int = Field(default=25, ge=1, le=100)
    minimum_similarity: float = Field(default=0.0, ge=-1.0, le=1.0)
    exclude_same_file: bool = True
    exclude_exact_duplicates: bool = False
    exclude_same_folder: bool = False
    exclude_confirmed_same_identity: bool = False
    unassigned_only: bool = False
    root_filters: list[str] | None = None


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
    candidates_scanned: int
    candidates_returned: int
    candidates: list[SimilarFaceCandidate]
    warnings: list[str] = []

