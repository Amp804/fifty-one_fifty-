from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from library_manager.search_export import build_search_manifest, search_result_to_html
from library_manager.search_execution import SearchExecutionOptions, execute_search
from library_manager.search_capabilities import get_search_capability, search_capability_registry

from .deps import get_db
from .envelope import envelope


router = APIRouter(prefix="/search", tags=["search"])


class SearchExecuteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search_id: str | None = None
    search_mode: str | None = None
    profile: str = Field(default="production", pattern="^(production|fixture)$")
    anchor_file_id: int | None = None
    anchor_path: str | None = None
    root_id: str | None = None
    root_ids: list[str] = Field(default_factory=list)
    path_filter: str | None = None
    folder_filter: str | None = None
    include_tags: list[str] = Field(default_factory=list)
    include_all_tags: list[str] = Field(default_factory=list)
    include_any_tags: list[str] = Field(default_factory=list)
    exclude_tags: list[str] = Field(default_factory=list)
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    candidate_limit: int | None = Field(default=None, ge=1, le=10_000)
    min_similarity: float | None = Field(default=None, ge=-1.0, le=1.0)
    max_similarity: float | None = Field(default=None, ge=-1.0, le=1.0)
    min_score: float | None = None
    max_score: float | None = None
    require_file_exists: bool = False
    include_missing_files: bool = False
    diversify_by_folder: bool = False
    diversify_by_person: bool = False
    unassigned_only: bool = False
    seed_tag: str | None = None
    distinct_files: bool = False
    region_type: str | None = None
    region_types: list[str] = Field(default_factory=list)
    exclude_truncated: bool = False
    usable_for_embedding_only: bool = False
    min_crop_width: int | None = Field(default=None, ge=0)
    min_crop_height: int | None = Field(default=None, ge=0)
    estimate_only: bool = False
    large_search_threshold: int | None = Field(default=None, ge=0)
    allow_large_search: bool = False
    export_manifest: bool = False

    def resolved_search_id(self) -> str:
        search_id = (self.search_id or self.search_mode or "").strip()
        if self.search_id and self.search_mode and self.search_id != self.search_mode:
            raise ValueError("search_id and search_mode must match when both are supplied")
        if not search_id:
            raise ValueError("search_id or search_mode is required")
        return search_id

    def to_options(self) -> SearchExecutionOptions:
        return _options(
            search_id=self.resolved_search_id(),
            anchor_file_id=self.anchor_file_id,
            anchor_path=self.anchor_path,
            root_id=self.root_id,
            root_ids=self.root_ids,
            path_filter=self.path_filter,
            folder_filter=self.folder_filter,
            include_tags=self.include_tags,
            include_all_tags=self.include_all_tags,
            include_any_tags=self.include_any_tags,
            exclude_tags=self.exclude_tags,
            limit=self.limit,
            offset=self.offset,
            candidate_limit=self.candidate_limit,
            min_similarity=self.min_similarity,
            max_similarity=self.max_similarity,
            min_score=self.min_score,
            max_score=self.max_score,
            require_file_exists=self.require_file_exists,
            include_missing_files=self.include_missing_files,
            diversify_by_folder=self.diversify_by_folder,
            diversify_by_person=self.diversify_by_person,
            unassigned_only=self.unassigned_only,
            seed_tag=self.seed_tag,
            distinct_files=self.distinct_files,
            region_type=self.region_type,
            region_types=self.region_types,
            exclude_truncated=self.exclude_truncated,
            usable_for_embedding_only=self.usable_for_embedding_only,
            min_crop_width=self.min_crop_width,
            min_crop_height=self.min_crop_height,
            estimate_only=self.estimate_only,
            large_search_threshold=self.large_search_threshold,
            allow_large_search=self.allow_large_search,
        )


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
    export_manifest: bool = Query(False),
):
    result = execute_search(
        get_db(profile),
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
        ),
    )
    return envelope(build_search_manifest(result) if export_manifest else result)


@router.post("/execute")
def execute_post(body: SearchExecuteBody):
    validation_errors = _validate_search_execute_body(body)
    if validation_errors:
        return envelope(
            _blocked_search_request(body, [error["message"] for error in validation_errors]),
            errors=[{"code": error["code"], "message": error["message"]} for error in validation_errors],
        )

    search_id = body.resolved_search_id()
    db = get_db(body.profile)
    capability = get_search_capability(db, search_id)
    if capability is None:
        return envelope(
            _blocked_search_request(body, [f"Unknown search capability: {search_id}"]),
            errors=[{"code": "unknown_search_mode", "message": f"Unknown search capability: {search_id}"}],
        )

    if not capability.get("execution_supported"):
        return envelope(
            _non_executable_search_request(body, capability),
            errors=[
                {
                    "code": "search_mode_not_executable",
                    "message": capability.get("execution_reason") or f"Search mode {search_id} is not executable in Track A",
                }
            ],
        )

    validation_errors = _validate_search_execute_body(body, capability)
    if validation_errors:
        return envelope(
            _blocked_search_request(body, [error["message"] for error in validation_errors]),
            errors=validation_errors,
        )

    result = execute_search(db, body.to_options())
    return envelope(build_search_manifest(result) if body.export_manifest else result)


@router.get("/review/{search_id}.html", response_class=HTMLResponse)
def review_html(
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
):
    result = execute_search(
        get_db(profile),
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
        ),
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
) -> SearchExecutionOptions:
    roots = [*(root_ids or [])]
    if root_id:
        roots.append(root_id)
    regions = [*(region_types or [])]
    if region_type:
        regions.append(region_type)
    return SearchExecutionOptions(
        search_id=search_id,
        anchor_file_id=anchor_file_id,
        anchor_path=anchor_path,
        root_ids=tuple(dict.fromkeys(roots)),
        path_filter=path_filter,
        folder_filter=folder_filter,
        include_tags=tuple(include_tags or ()),
        include_all_tags=tuple(include_all_tags or ()),
        include_any_tags=tuple(include_any_tags or ()),
        exclude_tags=tuple(exclude_tags or ()),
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
        region_types=tuple(dict.fromkeys(regions)),
        exclude_truncated=exclude_truncated,
        usable_for_embedding_only=usable_for_embedding_only,
        min_crop_width=min_crop_width,
        min_crop_height=min_crop_height,
        estimate_only=estimate_only,
        large_search_threshold=large_search_threshold,
        allow_large_search=allow_large_search,
    )


def _validate_search_execute_body(body: SearchExecuteBody, capability: dict[str, Any] | None = None) -> list[dict[str, str]]:
    errors: list[dict[str, str]] = []
    search_id = (body.search_id or "").strip()
    search_mode = (body.search_mode or "").strip()
    if not search_id and not search_mode:
        errors.append({"code": "invalid_request", "message": "search_id or search_mode is required"})
    if search_id and search_mode and search_id != search_mode:
        errors.append({"code": "invalid_request", "message": "search_id and search_mode must match when both are supplied"})
    if capability is not None:
        request_contract = capability.get("request_contract") or {}
        allowed = set(request_contract.get("request_options") or ())
        allowed.update({"search_id", "search_mode", "profile", "export_manifest"})
        unsupported = sorted(field for field in body.model_fields_set if field not in allowed)
        if unsupported:
            errors.append(
                {
                    "code": "unsupported_request_option",
                    "message": f"Unsupported request option(s) for {search_id or search_mode or 'unknown_search'}: {', '.join(unsupported)}",
                }
            )
        anchor_input = request_contract.get("anchor_input") or {}
        if anchor_input.get("required") and not (body.anchor_file_id is not None or body.anchor_path):
            errors.append(
                {
                    "code": "missing_required_anchor",
                    "message": "anchor_file_id or anchor_path is required for this search mode",
                }
            )
    return errors


def _blocked_search_request(body: SearchExecuteBody, reasons: list[str]) -> dict[str, Any]:
    search_id = (body.search_id or body.search_mode or "unknown_search").strip() or "unknown_search"
    normalized = _options(
        search_id=search_id,
        anchor_file_id=body.anchor_file_id,
        anchor_path=body.anchor_path,
        root_id=body.root_id,
        root_ids=body.root_ids,
        path_filter=body.path_filter,
        folder_filter=body.folder_filter,
        include_tags=body.include_tags,
        include_all_tags=body.include_all_tags,
        include_any_tags=body.include_any_tags,
        exclude_tags=body.exclude_tags,
        limit=body.limit,
        offset=body.offset,
        candidate_limit=body.candidate_limit,
        min_similarity=body.min_similarity,
        max_similarity=body.max_similarity,
        min_score=body.min_score,
        max_score=body.max_score,
        require_file_exists=body.require_file_exists,
        include_missing_files=body.include_missing_files,
        diversify_by_folder=body.diversify_by_folder,
        diversify_by_person=body.diversify_by_person,
        unassigned_only=body.unassigned_only,
        seed_tag=body.seed_tag,
        distinct_files=body.distinct_files,
        region_type=body.region_type,
        region_types=body.region_types,
        exclude_truncated=body.exclude_truncated,
        usable_for_embedding_only=body.usable_for_embedding_only,
        min_crop_width=body.min_crop_width,
        min_crop_height=body.min_crop_height,
        estimate_only=body.estimate_only,
        large_search_threshold=body.large_search_threshold,
        allow_large_search=body.allow_large_search,
    ).normalized()
    parameters = asdict(normalized)
    parameters["root_ids"] = list(normalized.root_ids)
    parameters["include_tags"] = list(normalized.include_tags)
    parameters["include_all_tags"] = list(normalized.include_all_tags)
    parameters["include_any_tags"] = list(normalized.include_any_tags)
    parameters["exclude_tags"] = list(normalized.exclude_tags)
    parameters["region_types"] = list(normalized.region_types)
    criteria = {
        "root_ids": list(normalized.root_ids),
        "path_filter": normalized.path_filter,
        "folder_filter": normalized.folder_filter,
        "include_tags": list(normalized.include_tags),
        "include_all_tags": list(normalized.include_all_tags),
        "include_any_tags": list(normalized.include_any_tags),
        "exclude_tags": list(normalized.exclude_tags),
        "estimate_only": bool(normalized.estimate_only),
        "large_search_threshold": normalized.large_search_threshold,
        "allow_large_search": bool(normalized.allow_large_search),
    }
    return {
        "search_id": search_id,
        "status": "blocked",
        "capability_status": "unknown",
        "method": None,
        "read_only": True,
        "database_written": False,
        "writes_to": [],
        "limit": normalized.limit,
        "offset": normalized.offset,
        "candidate_limit": normalized.candidate_limit,
        "scanned": 0,
        "returned": 0,
        "would_run": False,
        "would_exceed_threshold": False,
        "parameters": parameters,
        "criteria": criteria,
        "results": [],
        "blocked_reasons": reasons,
        "warnings": [],
        "suggestions": [],
        "timing_ms": {"total": 0.0},
    }


def _non_executable_search_request(body: SearchExecuteBody, capability: dict[str, Any]) -> dict[str, Any]:
    request_contract = capability.get("request_contract") or {}
    search_id = (body.search_id or body.search_mode or "unknown_search").strip() or "unknown_search"
    execution_state = capability.get("execution_state") or "not_implemented"
    execution_reason = capability.get("execution_reason") or f"Search mode {search_id} is not executable in Track A"
    payload = _blocked_search_request(body, [execution_reason])
    payload["search_id"] = search_id
    payload["execution_state"] = execution_state
    payload["execution_reason"] = execution_reason
    payload["would_run"] = False
    payload["would_exceed_threshold"] = False
    payload["request_contract"] = request_contract
    return payload
