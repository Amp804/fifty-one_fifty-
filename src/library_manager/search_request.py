from __future__ import annotations

from dataclasses import dataclass, fields, replace
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.config import load_config
from library_manager.root_resolution import LibraryRootResolutionError, LibraryRootResolver
from library_manager.person_identity_evidence import authoritative_person_evidence_availability
from library_manager.search_capabilities import (
    BOUNDED_RESULT_WINDOW_MODES,
    get_search_capability,
)
from library_manager.search_execution import (
    BODY_CROP_REGION_TYPES,
    DEFAULT_LIMIT,
    DEFAULT_LARGE_SEARCH_THRESHOLD,
    MAX_CANDIDATE_LIMIT,
    MAX_LIMIT,
    SearchExecutionOptions,
    _normalized_criteria_terms,
)
from library_manager.siglip2_current_location import (
    SIGLIP2_WHOLE_IMAGE_MODEL,
    SigLIP2CurrentLocationError,
    validate_siglip2_model_revision,
    validate_siglip2_output_policy,
    validate_siglip2_processor_config_identity,
)


TRANSPORT_REQUEST_FIELDS = frozenset(
    {
        "search_id",
        "search_mode",
        "profile",
        "export_manifest",
        "preview",
    }
)


class SearchRequestCommon(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search_id: str | None = Field(default=None, description="Callable search identifier. Use the same value as search_mode when both are supplied.")
    search_mode: str | None = Field(default=None, description="Callable search identifier alias. Use the same value as search_id when both are supplied.")
    anchor_file_id: int | None = None
    root_id: str | None = Field(default=None, description="Durable logical root ID; never a physical filesystem path.")
    root_ids: list[str] = Field(default_factory=list, description="Durable logical root IDs; never physical filesystem paths.")
    path_filter: str | None = Field(default=None, description="Root-relative path criterion. Absolute paths, file URIs, and traversal are not accepted by the tool boundary.")
    folder_filter: str | None = Field(default=None, description="Folder-name or root-relative folder criterion for narrowing the candidate pool.")
    include_tags: list[str] = Field(default_factory=list)
    include_all_tags: list[str] = Field(default_factory=list)
    include_any_tags: list[str] = Field(default_factory=list)
    exclude_tags: list[str] = Field(default_factory=list)
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Maximum result rows to return after bounded execution.")
    offset: int = Field(default=0, ge=0)
    candidate_limit: int | None = Field(default=None, ge=1, le=MAX_CANDIDATE_LIMIT, description="Maximum candidate rows eligible for bounded scoring; this is not an allow-large-search override.")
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
    embedding_model_identity: str | None = None
    embedding_model_revision: str | None = None
    embedding_preprocessing_identity: str | None = None
    embedding_processor_config_identity: str | None = None
    embedding_normalization_policy: str | None = None
    legacy_siglip2: bool = False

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
            anchor_path=getattr(self, "anchor_path", None),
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
            embedding_model_identity=self.embedding_model_identity,
            embedding_model_revision=self.embedding_model_revision,
            embedding_preprocessing_identity=self.embedding_preprocessing_identity,
            embedding_processor_config_identity=self.embedding_processor_config_identity,
            embedding_normalization_policy=self.embedding_normalization_policy,
            legacy_siglip2=self.legacy_siglip2,
            estimate_only=bool(getattr(self, "estimate_only", False) if estimate_only is None else estimate_only),
            large_search_threshold=getattr(self, "large_search_threshold", None) if large_search_threshold is None else large_search_threshold,
            allow_large_search=bool(getattr(self, "allow_large_search", False) if allow_large_search is None else allow_large_search),
        )


class SearchRequestBase(SearchRequestCommon):
    anchor_path: str | None = None


class SearchExecuteBody(SearchRequestBase):
    profile: str = Field(default="production", pattern="^(production|fixture)$")
    estimate_only: bool = False
    large_search_threshold: int | None = Field(default=None, ge=0)
    allow_large_search: bool = False
    export_manifest: bool = False


class LibrarySearchEstimateBody(SearchRequestCommon):
    large_search_threshold: int | None = Field(
        default=None,
        ge=0,
        le=DEFAULT_LARGE_SEARCH_THRESHOLD,
        description="Optional stricter preflight threshold. Estimate counts candidates and does not execute scoring.",
    )


class LibrarySearchExecuteSmallBody(SearchRequestCommon):
    large_search_threshold: int | None = Field(
        default=None,
        ge=0,
        le=DEFAULT_LARGE_SEARCH_THRESHOLD,
        description="Optional stricter estimate-first threshold. The tool never enables allow_large_search.",
    )
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=25, description="Maximum returned rows for this bounded execution; hard-capped at 25.")
    candidate_limit: int | None = Field(
        default=None,
        ge=1,
        le=1000,
        description="Maximum candidate rows for bounded execution; hard-capped at 1000 and never bypasses estimate-first safety.",
    )
    preview: bool = Field(
        default=False,
        description=(
            "Request a temporary loopback-only HTML review with derivative JPEG thumbnails. "
            "Preview status and data.review_url are returned inside the response envelope's data object."
        ),
    )


@dataclass(frozen=True)
class SearchValidationDecision:
    options: SearchExecutionOptions
    capability: dict[str, Any] | None
    errors: tuple[dict[str, str], ...]

    @property
    def valid(self) -> bool:
        return not self.errors


def validate_search_request(
    db: ReadOnlySQLite,
    request: SearchRequestCommon | SearchExecutionOptions,
    *,
    option_overrides: Mapping[str, Any] | None = None,
    explicitly_requested_options: set[str] | None = None,
) -> SearchValidationDecision:
    errors: list[dict[str, str]] = []
    try:
        if isinstance(request, SearchExecutionOptions):
            options = request.normalized()
            requested_options = (
                set(explicitly_requested_options)
                if explicitly_requested_options is not None
                else _active_option_names(options)
            )
        else:
            resolved_search_id, search_error = resolve_search_identifier(request.search_id, request.search_mode)
            if search_error is not None:
                errors.append({"code": "invalid_request", "message": search_error})
            fallback_search_id = (
                resolved_search_id
                or _normalize_search_identifier(request.search_id)
                or _normalize_search_identifier(request.search_mode)
                or "unknown_search"
            )
            normalized_request = request.model_copy(update={"search_id": fallback_search_id, "search_mode": None})
            options = normalized_request.to_options().normalized()
            requested_options = set(request.model_fields_set) - TRANSPORT_REQUEST_FIELDS

        if option_overrides:
            options = replace(options, **option_overrides).normalized()
            requested_options.update(option_overrides)
    except Exception:
        return _invalid_normalization_decision(request)

    if errors:
        return SearchValidationDecision(options=options, capability=None, errors=tuple(errors))

    capability = get_search_capability(db, options.search_id)
    if capability is None:
        errors.append(
            {
                "code": "unknown_search_mode",
                "message": f"Unknown search capability: {options.search_id}",
            }
        )
        return SearchValidationDecision(options=options, capability=None, errors=tuple(errors))

    trusted_policy_values = (
        options.embedding_model_identity,
        options.embedding_model_revision,
        options.embedding_preprocessing_identity,
        options.embedding_processor_config_identity,
        options.embedding_normalization_policy,
    )
    if options.legacy_siglip2:
        if options.search_id not in {"global_image_similarity_search", "setting_similarity_search"}:
            errors.append({"code": "unsupported_request_option", "message": "Legacy SigLIP2 selection is only available for global/setting similarity."})
        elif any(value is not None for value in trusted_policy_values):
            errors.append({"code": "invalid_request", "message": "Select either the legacy SigLIP2 source or a trusted policy."})
    if any(value is not None for value in trusted_policy_values):
        if options.search_id not in {"global_image_similarity_search", "setting_similarity_search"}:
            errors.append({"code": "unsupported_request_option", "message": "Trusted SigLIP2 policy selection is supported only for global/setting similarity."})
        elif any(value is None for value in trusted_policy_values):
            errors.append({"code": "invalid_request", "message": "All trusted SigLIP2 model and processor policy fields are required together."})
        else:
            try:
                if options.embedding_model_identity != SIGLIP2_WHOLE_IMAGE_MODEL:
                    raise SigLIP2CurrentLocationError("invalid_model_identity", "Only the reviewed whole-image SigLIP2 model identity is supported.")
                validate_siglip2_model_revision(options.embedding_model_revision)
                validate_siglip2_processor_config_identity(options.embedding_processor_config_identity)
                validate_siglip2_output_policy(options.embedding_preprocessing_identity, options.embedding_normalization_policy)
            except SigLIP2CurrentLocationError as exc:
                errors.append({"code": "invalid_request", "message": str(exc)})

    if not capability.get("execution_supported"):
        errors.append(
            {
                "code": "search_mode_not_executable",
                "message": capability.get("execution_reason")
                or f"Search mode {options.search_id} is not executable in Track A",
            }
        )
        return SearchValidationDecision(options=options, capability=capability, errors=tuple(errors))

    request_contract = capability.get("request_contract") or {}
    allowed = set(request_contract.get("request_options") or ())
    unsupported = sorted(field for field in requested_options if field not in allowed)
    if unsupported:
        errors.append(
            {
                "code": "unsupported_request_option",
                "message": f"Unsupported request option(s) for {options.search_id}: {', '.join(unsupported)}",
            }
        )

    anchor_input = request_contract.get("anchor_input") or {}
    if options.anchor_file_id is not None and options.anchor_path:
        errors.append(
            {
                "code": "invalid_request",
                "message": "anchor_file_id and anchor_path are mutually exclusive",
            }
        )
    elif anchor_input.get("required") and not (options.anchor_file_id is not None or options.anchor_path):
        errors.append(
            {
                "code": "missing_required_anchor",
                "message": "anchor_file_id or anchor_path is required for this search mode",
            }
        )

    if request_contract.get("requires_candidate_limit") and not options.estimate_only and options.candidate_limit is None:
        errors.append(
            {
                "code": "invalid_request",
                "message": "candidate_limit is required for non-estimate execution of this search mode",
            }
        )

    for field_name in request_contract.get("required_request_options") or ():
        if not _option_has_value(options, str(field_name)):
            errors.append(
                {
                    "code": "invalid_request",
                    "message": f"{field_name} is required for {options.search_id}",
                }
            )

    if options.search_id == "body_crop_candidate_search":
        invalid_region_types = [value for value in options.region_types if value not in BODY_CROP_REGION_TYPES]
        if invalid_region_types:
            errors.append(
                {
                    "code": "invalid_request",
                    "message": (
                        "Invalid body crop region_type value(s): "
                        f"{', '.join(invalid_region_types)}. Allowed values: {', '.join(BODY_CROP_REGION_TYPES)}"
                    ),
                }
            )

    if options.search_id in BOUNDED_RESULT_WINDOW_MODES:
        effective_cap = options.candidate_limit if options.candidate_limit is not None else MAX_CANDIDATE_LIMIT
        if not options.estimate_only and options.offset + options.limit > effective_cap:
            errors.append(
                {
                    "code": "invalid_request",
                    "message": (
                        f"Requested_window={options.offset + options.limit} exceeds "
                        f"effective_candidate_cap={effective_cap}; offset cannot enlarge the bounded candidate pool."
                    ),
                }
            )

    if options.diversify_by_person and options.diversify_by_folder:
        errors.append(
            {
                "code": "invalid_request",
                "message": "diversify_by_person and diversify_by_folder are mutually exclusive",
            }
        )

    if options.diversify_by_person:
        person_contract = request_contract.get("person_diversification") or {}
        if person_contract.get("availability") == "unavailable":
            errors.append(
                {
                    "code": "person_diversification_unavailable",
                    "message": str(person_contract.get("unavailable_reason") or "Canonical person identity evidence is unavailable."),
                }
            )
        elif options.unassigned_only:
            errors.append(
                {
                    "code": "invalid_request",
                    "message": "diversify_by_person cannot be combined with unassigned_only because distinct people cannot be proven",
                }
            )
        elif not errors:
            evidence_availability = authoritative_person_evidence_availability(db)
            if not evidence_availability.available:
                errors.append(
                    {
                        "code": "person_diversification_unavailable",
                        "message": str(
                            evidence_availability.reason
                            or "Authoritative canonical person identity evidence is unavailable."
                        ),
                    }
                )

    if not errors:
        resolver = LibraryRootResolver(db, load_config())
        try:
            resolved_roots = [
                resolver.resolve(root_id, require_database=True, require_enabled=False)
                for root_id in options.root_ids
            ]
        except LibraryRootResolutionError as exc:
            errors.append(exc.operator_dict())
        else:
            options = replace(
                options,
                root_ids=tuple(root.logical_root_id for root in resolved_roots),
                database_root_names=tuple(
                    root.database_root_name for root in resolved_roots if root.database_root_name is not None
                ),
                root_identity_map=tuple(sorted(resolver.database_to_logical_map().items())),
            ).normalized()

    return SearchValidationDecision(options=options, capability=capability, errors=tuple(errors))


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


def _active_option_names(options: SearchExecutionOptions) -> set[str]:
    defaults = SearchExecutionOptions(search_id=options.search_id).normalized()
    return {
        field.name
        for field in fields(SearchExecutionOptions)
        if field.name not in {"search_id", "database_root_names", "root_identity_map"}
        and getattr(options, field.name) != getattr(defaults, field.name)
    }


def _option_has_value(options: SearchExecutionOptions, field_name: str) -> bool:
    if not hasattr(options, field_name):
        return False
    value = getattr(options, field_name)
    if isinstance(value, (tuple, list, str)):
        return bool(value)
    return value is not None and value is not False


def _invalid_normalization_decision(
    request: SearchRequestCommon | SearchExecutionOptions,
) -> SearchValidationDecision:
    search_id = "unknown_search"
    try:
        raw_search_id = request.search_id
        if type(raw_search_id) is str and raw_search_id.strip():
            search_id = raw_search_id.strip()
    except Exception:
        pass
    return SearchValidationDecision(
        options=SearchExecutionOptions(search_id=search_id).normalized(),
        capability=None,
        errors=(
            {
                "code": "invalid_request",
                "message": "Search request options could not be normalized safely.",
            },
        ),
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
