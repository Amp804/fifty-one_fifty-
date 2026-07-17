from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from library_manager.search_execution import (
    DEFAULT_LIMIT,
    DEFAULT_LARGE_SEARCH_THRESHOLD,
    MAX_CANDIDATE_LIMIT,
    MAX_LIMIT,
    SearchExecutionOptions,
    _normalized_criteria_terms,
)


class SearchRequestBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search_id: str | None = None
    search_mode: str | None = None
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
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    offset: int = Field(default=0, ge=0)
    candidate_limit: int | None = Field(default=None, ge=1, le=MAX_CANDIDATE_LIMIT)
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

    def resolved_search_id(self) -> str:
        resolved, error = resolve_search_identifier(self.search_id, self.search_mode)
        if error is not None:
            raise ValueError(error)
        return resolved

    def to_options(
        self,
        *,
        allow_large_search: bool | None = None,
        estimate_only: bool | None = None,
        large_search_threshold: int | None = None,
    ) -> SearchExecutionOptions:
        roots = [*(self.root_ids or [])]
        if self.root_id:
            roots.append(self.root_id)
        regions = [*(self.region_types or [])]
        if self.region_type:
            regions.append(self.region_type)
        return SearchExecutionOptions(
            search_id=self.resolved_search_id(),
            anchor_file_id=self.anchor_file_id,
            anchor_path=self.anchor_path,
            root_ids=tuple(dict.fromkeys(roots)),
            path_filter=self.path_filter,
            folder_filter=self.folder_filter,
            include_tags=tuple(_normalized_criteria_terms(self.include_tags)),
            include_all_tags=tuple(_normalized_criteria_terms(self.include_all_tags)),
            include_any_tags=tuple(_normalized_criteria_terms(self.include_any_tags)),
            exclude_tags=tuple(_normalized_criteria_terms(self.exclude_tags)),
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
            region_types=tuple(dict.fromkeys(part.strip() for raw in regions for part in str(raw).split(",") if part.strip())),
            exclude_truncated=self.exclude_truncated,
            usable_for_embedding_only=self.usable_for_embedding_only,
            min_crop_width=self.min_crop_width,
            min_crop_height=self.min_crop_height,
            estimate_only=bool(getattr(self, "estimate_only", False) if estimate_only is None else estimate_only),
            large_search_threshold=getattr(self, "large_search_threshold", None) if large_search_threshold is None else large_search_threshold,
            allow_large_search=bool(getattr(self, "allow_large_search", False) if allow_large_search is None else allow_large_search),
        )


class SearchExecuteBody(SearchRequestBase):
    profile: str = Field(default="production", pattern="^(production|fixture)$")
    estimate_only: bool = False
    large_search_threshold: int | None = Field(default=None, ge=0)
    allow_large_search: bool = False
    export_manifest: bool = False


class LibrarySearchEstimateBody(SearchRequestBase):
    large_search_threshold: int | None = Field(default=None, ge=0, le=DEFAULT_LARGE_SEARCH_THRESHOLD)


class LibrarySearchExecuteSmallBody(SearchRequestBase):
    large_search_threshold: int | None = Field(default=None, ge=0, le=DEFAULT_LARGE_SEARCH_THRESHOLD)
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=25)
    candidate_limit: int | None = Field(default=None, ge=1, le=1000)


def validate_search_request(body: SearchRequestBase, capability: dict[str, Any] | None = None) -> list[dict[str, str]]:
    errors: list[dict[str, str]] = []
    resolved_search_id, search_error = resolve_search_identifier(body.search_id, body.search_mode)
    search_id = _normalize_search_identifier(body.search_id) or ""
    search_mode = _normalize_search_identifier(body.search_mode) or ""
    if search_error is not None:
        errors.append({"code": "invalid_request", "message": search_error})
    if capability is not None:
        request_contract = capability.get("request_contract") or {}
        allowed = set(request_contract.get("request_options") or ())
        allowed.update(
            {
                "search_id",
                "search_mode",
                "profile",
                "estimate_only",
                "large_search_threshold",
                "allow_large_search",
                "export_manifest",
            }
        )
        unsupported = sorted(field for field in body.model_fields_set if field not in allowed)
        if unsupported:
            errors.append(
                {
                    "code": "unsupported_request_option",
                    "message": f"Unsupported request option(s) for {resolved_search_id or search_id or search_mode or 'unknown_search'}: {', '.join(unsupported)}",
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


def clamp_large_search_threshold(value: int | None) -> int:
    if value is None:
        return DEFAULT_LARGE_SEARCH_THRESHOLD
    return max(0, min(int(value), DEFAULT_LARGE_SEARCH_THRESHOLD))


def build_search_options(
    body: SearchRequestBase,
    *,
    allow_large_search: bool = False,
    estimate_only: bool = False,
    large_search_threshold: int | None = None,
) -> SearchExecutionOptions:
    return body.to_options(
        allow_large_search=allow_large_search,
        estimate_only=estimate_only,
        large_search_threshold=large_search_threshold,
    )


def resolve_search_identifier(search_id: str | None, search_mode: str | None) -> tuple[str | None, str | None]:
    normalized_search_id = _normalize_search_identifier(search_id)
    normalized_search_mode = _normalize_search_identifier(search_mode)
    if normalized_search_id and normalized_search_mode and normalized_search_id != normalized_search_mode:
        return None, "search_id and search_mode must match when both are supplied"
    resolved = normalized_search_id or normalized_search_mode
    if not resolved:
        return None, "search_id or search_mode is required"
    return resolved, None


def _normalize_search_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None
