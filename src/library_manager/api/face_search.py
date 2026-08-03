from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse

from library_manager.config import load_config
from library_manager.db.query_limits import (
    DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD,
    MAX_FACE_SEARCH_CANDIDATES,
)
from library_manager.face_search.artifacts import attach_review_artifacts
from library_manager.face_search.repository import FaceSearchRepository
from library_manager.face_search.review_html import face_search_result_to_html
from library_manager.face_search.schemas import CompatibleFaceRequest, SimilarFaceRequest
from library_manager.file_location import CurrentFileLocationResolver

from .deps import get_db
from .envelope import envelope


router = APIRouter(tags=["face-search"])


def _json_result_envelope(result: dict[str, Any]) -> dict[str, Any]:
    validation_errors = result.get("validation_errors") or None
    return envelope(result, errors=validation_errors)


@router.post("/face-search/similar")
def similar_faces(request: SimilarFaceRequest, profile: str = Query("production", pattern="^(production|fixture)$")):
    try:
        result = FaceSearchRepository(get_db(profile)).find_similar(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _json_result_envelope(result)


@router.post("/face-search/compatible")
def compatible_faces(request: CompatibleFaceRequest, profile: str = Query("production", pattern="^(production|fixture)$")):
    try:
        result = FaceSearchRepository(get_db(profile)).find_compatible(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _json_result_envelope(result)


@router.post("/face-search/similar/review-html", response_class=HTMLResponse)
def similar_faces_review_html(
    request: SimilarFaceRequest,
    profile: str = Query("production", pattern="^(production|fixture)$"),
    include_images: bool = Query(False),
):
    try:
        db = get_db(profile)
        result = FaceSearchRepository(db).find_similar(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if include_images and result.get("status") in {"ok", "partial"}:
        output_dir = load_config().paths.reports_dir / "face_search_review" / f"anchor_{request.anchor_file_id or 'path'}"
        result = attach_review_artifacts(
            result,
            output_dir,
            location_resolver=CurrentFileLocationResolver(db, load_config()),
        )
    return face_search_result_to_html(result)


@router.post("/face-search/compatible/review-html", response_class=HTMLResponse)
def compatible_faces_review_html(
    request: CompatibleFaceRequest,
    profile: str = Query("production", pattern="^(production|fixture)$"),
    include_images: bool = Query(False),
):
    try:
        db = get_db(profile)
        result = FaceSearchRepository(db).find_compatible(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if include_images and result.get("status") in {"ok", "partial"}:
        output_dir = load_config().paths.reports_dir / "face_search_review" / f"compatible_anchor_{request.anchor_file_id or 'path'}"
        result = attach_review_artifacts(
            result,
            output_dir,
            location_resolver=CurrentFileLocationResolver(db, load_config()),
        )
    return face_search_result_to_html(result)


@router.get("/faces/{face_id}/neighbors")
def face_neighbors(
    face_id: int,
    top_k: int = Query(25, ge=1, le=100),
    candidate_limit: int | None = Query(None, ge=1, le=MAX_FACE_SEARCH_CANDIDATES),
    estimate_only: bool = Query(False),
    large_search_threshold: int = Query(
        DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD,
        ge=0,
        le=DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD,
    ),
    allow_large_search: bool = Query(False),
    minimum_similarity: float = Query(0.0, ge=-1.0, le=1.0),
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    request = SimilarFaceRequest(
        anchor_file_id=face_id,
        top_k=top_k,
        candidate_limit=candidate_limit,
        estimate_only=estimate_only,
        large_search_threshold=large_search_threshold,
        allow_large_search=allow_large_search,
        minimum_similarity=minimum_similarity,
    )
    try:
        result = FaceSearchRepository(get_db(profile)).find_similar(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _json_result_envelope(result)


@router.get("/faces/{face_id}/compatible")
def face_compatible_neighbors(
    face_id: int,
    top_k: int = Query(25, ge=1, le=100),
    candidate_limit: int | None = Query(None, ge=1, le=MAX_FACE_SEARCH_CANDIDATES),
    estimate_only: bool = Query(False),
    large_search_threshold: int = Query(
        DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD,
        ge=0,
        le=DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD,
    ),
    allow_large_search: bool = Query(False),
    minimum_similarity: float = Query(0.55, ge=-1.0, le=1.0),
    maximum_similarity: float | None = Query(0.92, ge=-1.0, le=1.0),
    exclude_same_file: bool = Query(True),
    exclude_exact_duplicates: bool = Query(True),
    exclude_same_folder: bool = Query(True),
    exclude_confirmed_same_identity: bool = Query(True),
    unassigned_only: bool = Query(False),
    root_filters: list[str] | None = Query(None),
    diversify_by_person_or_folder: bool = Query(True),
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    request = CompatibleFaceRequest(
        anchor_file_id=face_id,
        top_k=top_k,
        candidate_limit=candidate_limit,
        estimate_only=estimate_only,
        large_search_threshold=large_search_threshold,
        allow_large_search=allow_large_search,
        minimum_similarity=minimum_similarity,
        maximum_similarity=maximum_similarity,
        exclude_same_file=exclude_same_file,
        exclude_exact_duplicates=exclude_exact_duplicates,
        exclude_same_folder=exclude_same_folder,
        exclude_confirmed_same_identity=exclude_confirmed_same_identity,
        unassigned_only=unassigned_only,
        root_filters=root_filters,
        diversify_by_person_or_folder=diversify_by_person_or_folder,
    )
    try:
        result = FaceSearchRepository(get_db(profile)).find_compatible(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _json_result_envelope(result)
