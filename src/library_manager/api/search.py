from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from library_manager.search_export import build_search_manifest, search_result_to_html
from library_manager.search_execution import SearchExecutionOptions, execute_search
from library_manager.search_capabilities import get_search_capability, search_capability_registry
from library_manager.search_request import SearchExecuteBody, build_search_options

from .deps import get_db
from .envelope import envelope


router = APIRouter(prefix="/search", tags=["search"])


@router.get("/capabilities")
def capabilities(profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(search_capability_registry(get_db(profile)))


@router.get("/capabilities/{search_id}")
def capability(search_id: str, profile: str = Query("production", pattern="^(production|fixture)$")):
    item = get_search_capability(get_db(profile), search_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Search capability not found")
    return envelope(item)


@router.get("/execute/{search_id}")
def execute(
    request: Request,
    search_id: str,
    profile: str = Query("production", pattern="^(production|fixture)$"),
    anchor_file_id: int | None = Query(None),
    anchor_path: str | None = Query(None),
    root_id: str | None = Query(None),
    root_ids: list[str] | None = Query(None),
    path_filter: str | None = Query(None),
    folder_filter: str | None = Query(None),
    include_tags: list[str] | None = Query(None),
    include_all_tags: list[str] | None = Query(None),
    include_any_tags: list[str] | None = Query(None),
    exclude_tags: list[str] | None = Query(None),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    candidate_limit: int | None = Query(None, ge=1, le=10000),
    min_similarity: float | None = Query(None, ge=-1.0, le=1.0),
    max_similarity: float | None = Query(None, ge=-1.0, le=1.0),
    min_score: float | None = Query(None),
    max_score: float | None = Query(None),
    require_file_exists: bool = Query(False),
    include_missing_files: bool = Query(False),
    diversify_by_folder: bool = Query(False),
    diversify_by_person: bool = Query(False),
    unassigned_only: bool = Query(False),
    seed_tag: str | None = Query(None),
    distinct_files: bool = Query(False),
    region_type: str | None = Query(None),
    region_types: list[str] | None = Query(None),
    exclude_truncated: bool = Query(False),
    usable_for_embedding_only: bool = Query(False),
    min_crop_width: int | None = Query(None, ge=0),
    min_crop_height: int | None = Query(None, ge=0),
    estimate_only: bool = Query(False),
    large_search_threshold: int | None = Query(None, ge=0),
    allow_large_search: bool = Query(False),
    embedding_model_identity: str | None = Query(None),
    embedding_model_revision: str | None = Query(None),
    embedding_preprocessing_identity: str | None = Query(None),
    embedding_processor_config_identity: str | None = Query(None),
    embedding_normalization_policy: str | None = Query(None),
    legacy_siglip2: bool = Query(False),
    export_manifest: bool = Query(False),
):
    db = get_db(profile)
    result = execute_search(
        db,
        _options(
            search_id=search_id,
            anchor_file_id=anchor_file_id,
            anchor_path=anchor_path,
            root_id=root_id,
            root_ids=root_ids,
            path_filter=path_filter,
            folder_filter=folder_filter,
            include_tags=include_tags,
            include_all_tags=include_all_tags,
            include_any_tags=include_any_tags,
            exclude_tags=exclude_tags,
            limit=limit,
            offset=offset,
            candidate_limit=candidate_limit,
            min_similarity=min_similarity,
            max_similarity=max_similarity,
            min_score=min_score,
            max_score=max_score,
            require_file_exists=require_file_exists,
            include_missing_files=include_missing_files,
            diversify_by_folder=diversify_by_folder,
            diversify_by_person=diversify_by_person,
            unassigned_only=unassigned_only,
            seed_tag=seed_tag,
            distinct_files=distinct_files,
            region_type=region_type,
            region_types=region_types,
            exclude_truncated=exclude_truncated,
            usable_for_embedding_only=usable_for_embedding_only,
            min_crop_width=min_crop_width,
            min_crop_height=min_crop_height,
            estimate_only=estimate_only,
            large_search_threshold=large_search_threshold,
            allow_large_search=allow_large_search,
            embedding_model_identity=embedding_model_identity,
            embedding_model_revision=embedding_model_revision,
            embedding_preprocessing_identity=embedding_preprocessing_identity,
            embedding_processor_config_identity=embedding_processor_config_identity,
            embedding_normalization_policy=embedding_normalization_policy,
            legacy_siglip2=legacy_siglip2,
        ),
        explicitly_requested_options=_query_request_options(request, exclude={"profile", "export_manifest"}),
    )
    validation_errors = result.get("validation_errors") or []
    payload = build_search_manifest(result) if export_manifest and not validation_errors else result
    return envelope(payload, errors=validation_errors)


@router.post("/execute")
def execute_post(body: SearchExecuteBody):
    db = get_db(body.profile)
    result = execute_search(db, body)
    validation_errors = result.get("validation_errors") or []
    payload = build_search_manifest(result) if body.export_manifest and not validation_errors else result
    return envelope(payload, errors=validation_errors)


@router.get("/review/{search_id}.html", response_class=HTMLResponse)
def review_html(
    request: Request,
    search_id: str,
    profile: str = Query("production", pattern="^(production|fixture)$"),
    anchor_file_id: int | None = Query(None),
    anchor_path: str | None = Query(None),
    root_id: str | None = Query(None),
    root_ids: list[str] | None = Query(None),
    path_filter: str | None = Query(None),
    folder_filter: str | None = Query(None),
    include_tags: list[str] | None = Query(None),
    include_all_tags: list[str] | None = Query(None),
    include_any_tags: list[str] | None = Query(None),
    exclude_tags: list[str] | None = Query(None),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    candidate_limit: int | None = Query(None, ge=1, le=10000),
    min_similarity: float | None = Query(None, ge=-1.0, le=1.0),
    max_similarity: float | None = Query(None, ge=-1.0, le=1.0),
    min_score: float | None = Query(None),
    max_score: float | None = Query(None),
    require_file_exists: bool = Query(False),
    include_missing_files: bool = Query(False),
    diversify_by_folder: bool = Query(False),
    diversify_by_person: bool = Query(False),
    unassigned_only: bool = Query(False),
    seed_tag: str | None = Query(None),
    distinct_files: bool = Query(False),
    region_type: str | None = Query(None),
    region_types: list[str] | None = Query(None),
    exclude_truncated: bool = Query(False),
    usable_for_embedding_only: bool = Query(False),
    min_crop_width: int | None = Query(None, ge=0),
    min_crop_height: int | None = Query(None, ge=0),
    estimate_only: bool = Query(False),
    large_search_threshold: int | None = Query(None, ge=0),
    allow_large_search: bool = Query(False),
    embedding_model_identity: str | None = Query(None),
    embedding_model_revision: str | None = Query(None),
    embedding_preprocessing_identity: str | None = Query(None),
    embedding_processor_config_identity: str | None = Query(None),
    embedding_normalization_policy: str | None = Query(None),
    legacy_siglip2: bool = Query(False),
):
    db = get_db(profile)
    result = execute_search(
        db,
        _options(
            search_id=search_id,
            anchor_file_id=anchor_file_id,
            anchor_path=anchor_path,
            root_id=root_id,
            root_ids=root_ids,
            path_filter=path_filter,
            folder_filter=folder_filter,
            include_tags=include_tags,
            include_all_tags=include_all_tags,
            include_any_tags=include_any_tags,
            exclude_tags=exclude_tags,
            limit=limit,
            offset=offset,
            candidate_limit=candidate_limit,
            min_similarity=min_similarity,
            max_similarity=max_similarity,
            min_score=min_score,
            max_score=max_score,
            require_file_exists=require_file_exists,
            include_missing_files=include_missing_files,
            diversify_by_folder=diversify_by_folder,
            diversify_by_person=diversify_by_person,
            unassigned_only=unassigned_only,
            seed_tag=seed_tag,
            distinct_files=distinct_files,
            region_type=region_type,
            region_types=region_types,
            exclude_truncated=exclude_truncated,
            usable_for_embedding_only=usable_for_embedding_only,
            min_crop_width=min_crop_width,
            min_crop_height=min_crop_height,
            estimate_only=estimate_only,
            large_search_threshold=large_search_threshold,
            allow_large_search=allow_large_search,
            embedding_model_identity=embedding_model_identity,
            embedding_model_revision=embedding_model_revision,
            embedding_preprocessing_identity=embedding_preprocessing_identity,
            embedding_processor_config_identity=embedding_processor_config_identity,
            embedding_normalization_policy=embedding_normalization_policy,
            legacy_siglip2=legacy_siglip2,
        ),
        explicitly_requested_options=_query_request_options(request, exclude={"profile"}),
    )
    return search_result_to_html(result)


def _options(
    *,
    search_id: str,
    anchor_file_id: int | None,
    anchor_path: str | None,
    root_id: str | None,
    root_ids: list[str] | None,
    path_filter: str | None,
    folder_filter: str | None,
    include_tags: list[str] | None,
    include_all_tags: list[str] | None,
    include_any_tags: list[str] | None,
    exclude_tags: list[str] | None,
    limit: int,
    offset: int,
    candidate_limit: int | None,
    min_similarity: float | None,
    max_similarity: float | None,
    min_score: float | None,
    max_score: float | None,
    require_file_exists: bool,
    include_missing_files: bool,
    diversify_by_folder: bool,
    diversify_by_person: bool,
    unassigned_only: bool,
    seed_tag: str | None,
    distinct_files: bool,
    region_type: str | None,
    region_types: list[str] | None,
    exclude_truncated: bool,
    usable_for_embedding_only: bool,
    min_crop_width: int | None,
    min_crop_height: int | None,
    estimate_only: bool,
    large_search_threshold: int | None,
    allow_large_search: bool,
    embedding_model_identity: str | None,
    embedding_model_revision: str | None,
    embedding_preprocessing_identity: str | None,
    embedding_processor_config_identity: str | None,
    embedding_normalization_policy: str | None,
    legacy_siglip2: bool,
) -> SearchExecutionOptions:
    return build_search_options(
        SearchExecuteBody(
            search_id=search_id,
            anchor_file_id=anchor_file_id,
            anchor_path=anchor_path,
            root_id=root_id,
            root_ids=root_ids or [],
            path_filter=path_filter,
            folder_filter=folder_filter,
            include_tags=include_tags or [],
            include_all_tags=include_all_tags or [],
            include_any_tags=include_any_tags or [],
            exclude_tags=exclude_tags or [],
            limit=limit,
            offset=offset,
            candidate_limit=candidate_limit,
            min_similarity=min_similarity,
            max_similarity=max_similarity,
            min_score=min_score,
            max_score=max_score,
            require_file_exists=require_file_exists,
            include_missing_files=include_missing_files,
            diversify_by_folder=diversify_by_folder,
            diversify_by_person=diversify_by_person,
            unassigned_only=unassigned_only,
            seed_tag=seed_tag,
            distinct_files=distinct_files,
            region_type=region_type,
            region_types=region_types or [],
            exclude_truncated=exclude_truncated,
            usable_for_embedding_only=usable_for_embedding_only,
            min_crop_width=min_crop_width,
            min_crop_height=min_crop_height,
            estimate_only=estimate_only,
            large_search_threshold=large_search_threshold,
            allow_large_search=allow_large_search,
            embedding_model_identity=embedding_model_identity,
            embedding_model_revision=embedding_model_revision,
            embedding_preprocessing_identity=embedding_preprocessing_identity,
            embedding_processor_config_identity=embedding_processor_config_identity,
            embedding_normalization_policy=embedding_normalization_policy,
            legacy_siglip2=legacy_siglip2,
        ),
        allow_large_search=allow_large_search,
        estimate_only=estimate_only,
    )


def _query_request_options(request: Request, *, exclude: set[str]) -> set[str]:
    return {key for key in request.query_params.keys() if key not in exclude}
