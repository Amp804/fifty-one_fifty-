from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from library_manager.db.query_limits import (
    DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD,
    MAX_FACE_SEARCH_CANDIDATES,
)


class SimilarFaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search_mode: Literal["identity", "compatible"] = "identity"
    anchor_file_id: int | None = None
    anchor_path: str | None = None
    face_index: int = 0
    top_k: int = Field(default=25, ge=1, le=100)
    candidate_limit: int | None = Field(default=None, ge=1, le=MAX_FACE_SEARCH_CANDIDATES)
    estimate_only: bool = False
    large_search_threshold: int = Field(
        default=DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD,
        ge=0,
        le=DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD,
    )
    allow_large_search: bool = False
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
    status: str = "ok"
    read_only: bool = True
    database_written: bool = False
    anchor: dict[str, Any]
    method: str | None
    search_mode: str = "identity"
    compatibility_band: dict[str, float | None] | None = None
    candidates_scanned: int
    candidates_returned: int
    candidate_count: int | None = None
    candidate_count_estimate: int | None = None
    candidate_limit: int = MAX_FACE_SEARCH_CANDIDATES
    effective_candidate_cap: int = MAX_FACE_SEARCH_CANDIDATES
    large_search_threshold: int = DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD
    would_run: bool = True
    would_exceed_threshold: bool = False
    candidate_pool_truncated: bool = False
    scanned: int = 0
    returned: int = 0
    candidates: list[SimilarFaceCandidate]
    blocked_reasons: list[str] = Field(default_factory=list)
    validation_errors: list[dict[str, str]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    timing_ms: dict[str, float] = Field(default_factory=dict)
