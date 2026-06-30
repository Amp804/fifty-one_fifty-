from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse

from library_manager.config import load_config
from library_manager.face_search.artifacts import attach_review_artifacts
from library_manager.face_search.repository import FaceSearchRepository
from library_manager.face_search.review_html import face_search_result_to_html
from library_manager.face_search.schemas import SimilarFaceRequest

from .deps import get_db
from .envelope import envelope


router = APIRouter(tags=["face-search"])


@router.post("/face-search/similar")
def similar_faces(request: SimilarFaceRequest, profile: str = Query("production", pattern="^(production|fixture)$")):
    try:
        result = FaceSearchRepository(get_db(profile)).find_similar(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return envelope(result)


@router.post("/face-search/similar/review-html", response_class=HTMLResponse)
def similar_faces_review_html(
    request: SimilarFaceRequest,
    profile: str = Query("production", pattern="^(production|fixture)$"),
    include_images: bool = Query(False),
):
    try:
        result = FaceSearchRepository(get_db(profile)).find_similar(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if include_images:
        output_dir = load_config().paths.reports_dir / "face_search_review" / f"anchor_{request.anchor_file_id or 'path'}"
        result = attach_review_artifacts(result, output_dir)
    return face_search_result_to_html(result)


@router.get("/faces/{face_id}/neighbors")
def face_neighbors(
    face_id: int,
    top_k: int = Query(25, ge=1, le=100),
    minimum_similarity: float = Query(0.0, ge=-1.0, le=1.0),
    profile: str = Query("production", pattern="^(production|fixture)$"),
):
    request = SimilarFaceRequest(anchor_file_id=face_id, top_k=top_k, minimum_similarity=minimum_similarity)
    try:
        result = FaceSearchRepository(get_db(profile)).find_similar(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return envelope(result)
