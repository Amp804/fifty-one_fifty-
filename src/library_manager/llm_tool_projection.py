from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlparse

from library_manager.person_identity_evidence import AUTHORITATIVE_PERSON_LINK_COMBINATIONS


TOOL_RESULT_FIELDS = (
    "search_id",
    "status",
    "read_only",
    "database_written",
    "returned",
    "scanned",
    "would_run",
    "would_exceed_threshold",
    "candidate_count",
    "candidate_count_estimate",
    "limit",
    "offset",
    "candidate_limit",
    "requested_window",
    "effective_candidate_cap",
    "result_window_within_cap",
    "person_diversification_status",
    "person_diversification_unknown_count",
    "person_diversification_ambiguous_count",
    "person_diversification_known_identity_count",
    "criteria",
    "results",
    "blocked_reasons",
    "warnings",
    "suggestions",
    "timing_ms",
    "preflight",
)

TOOL_RESULT_ROW_FIELDS = (
    "file_id",
    "logical_root",
    "relative_path",
    "filename",
    "width",
    "height",
    "missing",
    "score",
    "similarity",
    "reason",
    "metadata",
)

TOOL_PREVIEW_FIELDS = (
    "preview_requested",
    "preview_status",
    "preview_result_count",
    "preview_thumbnail_count",
    "review_url",
)

TOOL_CRITERIA_FIELDS = (
    "logical_roots",
    "path_filter",
    "folder_filter",
    "include_tags",
    "include_all_tags",
    "include_any_tags",
    "exclude_tags",
)

SAFE_REQUEST_OPTIONS = frozenset(
    {
        "anchor_file_id",
        "root_id",
        "root_ids",
        "path_filter",
        "folder_filter",
        "include_tags",
        "include_all_tags",
        "include_any_tags",
        "exclude_tags",
        "limit",
        "offset",
        "candidate_limit",
        "min_similarity",
        "max_similarity",
        "min_score",
        "max_score",
        "require_file_exists",
        "include_missing_files",
        "diversify_by_folder",
        "diversify_by_person",
        "unassigned_only",
        "seed_tag",
        "distinct_files",
        "region_type",
        "region_types",
        "exclude_truncated",
        "usable_for_embedding_only",
        "min_crop_width",
        "min_crop_height",
    }
)

SAFE_METADATA_FIELDS = frozenset(
    {
        "person_instance_id",
        "candidate_id",
        "region_id",
        "region_type",
        "region_index",
        "bbox",
        "confidence",
        "region_confidence",
        "anchor_confidence",
        "person_box_area_ratio",
        "pose_label",
        "viewpoint_label",
        "coverage_label",
        "pose_usable",
        "usable_for_full_person",
        "visible_body_coverage",
        "overall_confidence",
        "crop_width",
        "crop_height",
        "source_width",
        "source_height",
        "region_visible",
        "region_truncated",
        "region_usable",
        "usable_for_embedding",
        "body_crop_area",
        "tag",
        "status",
        "threshold",
        "seed_tag",
        "seed_file_ids",
    }
)

PUBLIC_MODE_INFO = {
    "global_image_similarity_search": (
        "Global Image Similarity Search",
        "Rank files using existing stored global-image similarity evidence.",
    ),
    "outfit_similarity_search": (
        "Outfit Similarity Search",
        "Rank files using existing stored outfit and body-region similarity evidence.",
    ),
    "setting_similarity_search": (
        "Setting Similarity Search",
        "Rank files using existing stored scene and setting similarity evidence.",
    ),
    "body_framing_search": (
        "Body Framing Search",
        "Find files using existing stored body-framing evidence.",
    ),
    "person_bbox_search": (
        "Person BBox Search",
        "Find files with existing stored person or body bounding boxes.",
    ),
    "full_body_candidate_search": (
        "Full Body Candidate Search",
        "Find files with existing stored full-body suitability evidence.",
    ),
    "body_crop_candidate_search": (
        "Body Crop Candidate Search",
        "Find existing stored body crop candidates within bounded result windows.",
    ),
    "watermark_filter": (
        "Watermark Filter",
        "Find files using existing stored watermark review evidence.",
    ),
    "label_propagation_queue": (
        "Label Propagation Queue",
        "Build a read-only candidate queue from existing stored tag and similarity evidence.",
    ),
    "pose_similarity_search": (
        "Pose Similarity Search",
        "This historical mode is deferred and is not callable through the tool API.",
    ),
}

PUBLIC_RESULT_REASONS = {
    "global_image_similarity_search": "Existing stored image evidence matched by read-only similarity.",
    "outfit_similarity_search": "Existing stored body-region evidence matched by read-only similarity.",
    "setting_similarity_search": "Existing stored setting evidence matched by read-only similarity.",
    "body_framing_search": "Existing stored body-framing evidence matched the request.",
    "person_bbox_search": "An existing stored person or body bounding box matched the request.",
    "full_body_candidate_search": "Existing stored full-body suitability evidence matched the request.",
    "body_crop_candidate_search": "An existing stored body crop candidate matched the request.",
    "watermark_filter": "Existing stored watermark review evidence matched the request.",
    "label_propagation_queue": "Read-only candidate from existing stored tag and similarity evidence.",
}

PUBLIC_ERROR_MESSAGES = {
    "invalid_request": "Request is invalid for the stable tool contract.",
    "unknown_search_mode": "Requested search mode is not available.",
    "search_mode_not_executable": "Requested search mode is not callable through this tool API.",
    "unsupported_request_option": "Request contains an option not supported by this search mode.",
    "person_diversification_unavailable": "Recognized authoritative canonical person evidence is unavailable for this diversification request.",
    "search_blocked": "Search is blocked by the bounded read-only tool contract.",
    "search_partially_available": "Search data is only partially available for this request.",
    "search_error": "Search could not be completed through the stable tool contract.",
    "unsafe_executor_result": "Search result safety could not be verified; no results were returned.",
}

INTERNAL_TEXT_MARKERS = (
    "pose_derived_regions",
    "pose_derived_person_metrics",
    "image_regions",
    "region_embeddings",
    "image_embeddings",
    "file_visual_embeddings",
    "image_tags",
    "watermark_annotations",
    "sqlite_schema",
    "db_path",
    "database path",
    "embedding table",
    "embedding_source",
    "embedding_table",
    "traceback",
    "valueerror",
)

SQL_FRAGMENT_PATTERN = re.compile(r"(?i)(?:^|\s)(select|pragma|insert|update|delete|drop|alter|vacuum)\s")
WINDOWS_ABSOLUTE_PATTERN = re.compile(r"(?i)(?:^|[\s\"'(])(?:[a-z]:[\\/])")
UNC_PATTERN = re.compile(r"(?:^|[\s\"'(])(?:\\\\|//)[^\s]")
POSIX_ABSOLUTE_PATTERN = re.compile(r"(?:^|[\s\"'(])/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class ToolProjection:
    data: dict[str, Any]
    errors: list[dict[str, str]]


def project_tool_response(
    kind: str,
    payload: Mapping[str, Any] | None,
    errors: Sequence[Mapping[str, Any] | str] | None = None,
) -> ToolProjection:
    raw = payload if isinstance(payload, Mapping) else {}
    if kind == "context":
        return _project_context(raw)
    if kind != "result":
        return ToolProjection(data=_unsafe_result("unknown_search"), errors=[_public_error("unsafe_executor_result")])
    return _project_result(raw, errors or ())


def project_executor_result(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    return project_tool_response("result", payload).data


def _project_context(raw: Mapping[str, Any]) -> ToolProjection:
    if raw.get("read_only") is not True or raw.get("database_written") is not False:
        data = {
            "read_only": True,
            "database_written": False,
            "execution_mode_count": 0,
            "execution_modes": [],
            "deferred_modes": [],
            "configured_roots": [],
            "tag_storage": {
                "available": False,
                "status": "unavailable",
                "reason": "Stored tag evidence availability could not be verified.",
            },
            "hard_caps": {},
            "criteria_policy": [],
            "read_only_rules": ["No tool context was returned because its safety could not be verified."],
        }
        return ToolProjection(data=data, errors=[_public_error("unsafe_executor_result")])

    modes = [
        projected
        for item in _mapping_list(raw.get("execution_modes"), maximum=9)
        if (projected := _project_mode(item, deferred=False)) is not None
    ]
    deferred_modes = [
        projected
        for item in _mapping_list(raw.get("deferred_modes"), maximum=20)
        if (projected := _project_mode(item, deferred=True)) is not None
    ]
    roots = [
        projected
        for item in _mapping_list(raw.get("configured_roots"), maximum=100)
        if (projected := _project_root(item)) is not None
    ]
    tag_storage = raw.get("tag_storage") if isinstance(raw.get("tag_storage"), Mapping) else {}
    tags_available = tag_storage.get("available") is True
    data = {
        "read_only": True,
        "database_written": False,
        "execution_mode_count": len(modes),
        "execution_modes": modes,
        "deferred_modes": deferred_modes,
        "configured_roots": roots,
        "tag_storage": {
            "available": tags_available,
            "status": "available" if tags_available else "unavailable",
            "reason": (
                "Stored tag evidence is available for search criteria."
                if tags_available
                else "Stored tag evidence is unavailable for search criteria."
            ),
        },
        "hard_caps": _project_hard_caps(raw.get("hard_caps")),
        "criteria_policy": [
            "Sensitive criteria use existing stored evidence only; no new pixel inference is performed.",
            "Use callable modes and bounded criteria exposed by this tool contract.",
        ],
        "read_only_rules": [
            "Tool responses are read-only and never write database or source-file state.",
            "Results identify files by file ID and safe logical-root or root-relative references only.",
            "Absolute filesystem paths and source images are not part of this tool contract.",
            "Large or unverified requests are blocked rather than implicitly expanded.",
        ],
    }
    return ToolProjection(data=data, errors=[])


def _project_result(raw: Mapping[str, Any], raw_errors: Sequence[Mapping[str, Any] | str]) -> ToolProjection:
    search_id = _safe_identifier(raw.get("search_id")) or "unknown_search"
    if raw.get("read_only") is not True or raw.get("database_written") is not False:
        return ToolProjection(data=_unsafe_result(search_id), errors=[_public_error("unsafe_executor_result")])
    raw_results = raw.get("results")
    if raw_results is not None and (
        not isinstance(raw_results, list)
        or len(raw_results) > 25
        or any(not isinstance(item, Mapping) for item in raw_results)
    ):
        return ToolProjection(data=_unsafe_result(search_id), errors=[_public_error("unsafe_executor_result")])

    status = str(raw.get("status") or "blocked").strip().lower()
    if status not in {"ok", "blocked", "partially_available", "error"}:
        status = "blocked"
    projected_rows: list[dict[str, Any]] = []
    row_warnings: list[str] = []
    for row in _mapping_list(raw_results, maximum=25):
        projected, warnings = _project_result_row(search_id, row)
        projected_rows.append(projected)
        row_warnings.extend(warnings)

    error_codes = _error_codes(raw_errors)
    messages, suggestions = _public_status_messages(raw, status, error_codes)
    person_diversification_status = _person_diversification_status(raw.get("person_diversification_status"))
    warnings = list(dict.fromkeys(row_warnings))
    if person_diversification_status == "partial_unknown":
        warnings.append(
            "One returned file lacks authoritative person identity evidence; distinct-person behavior cannot be guaranteed for that result."
        )
    elif person_diversification_status == "partial_ambiguous":
        warnings.append(
            "One returned file has multiple authoritative person links; distinct-person behavior cannot be guaranteed for that result."
        )
    if raw.get("warnings"):
        warnings.append("Some stored candidate evidence could not be represented in the stable tool response.")
    warnings = list(dict.fromkeys(warnings))
    response_rows = projected_rows if status in {"ok", "partially_available"} else []

    data = {
        "search_id": search_id,
        "status": status,
        "read_only": True,
        "database_written": False,
        "returned": len(response_rows),
        "scanned": _nonnegative_int(raw.get("scanned"), default=0),
        "would_run": raw.get("would_run") is True,
        "would_exceed_threshold": raw.get("would_exceed_threshold") is True,
        "candidate_count": _optional_nonnegative_int(raw.get("candidate_count")),
        "candidate_count_estimate": _optional_nonnegative_int(raw.get("candidate_count_estimate")),
        "limit": _optional_nonnegative_int(raw.get("limit")),
        "offset": _optional_nonnegative_int(raw.get("offset")),
        "candidate_limit": _optional_nonnegative_int(raw.get("candidate_limit")),
        "requested_window": _optional_nonnegative_int(raw.get("requested_window")),
        "effective_candidate_cap": _optional_nonnegative_int(raw.get("effective_candidate_cap")),
        "result_window_within_cap": _optional_bool(raw.get("result_window_within_cap")),
        "person_diversification_status": person_diversification_status,
        "person_diversification_unknown_count": _optional_nonnegative_int(raw.get("person_diversification_unknown_count")),
        "person_diversification_ambiguous_count": _optional_nonnegative_int(raw.get("person_diversification_ambiguous_count")),
        "person_diversification_known_identity_count": _optional_nonnegative_int(raw.get("person_diversification_known_identity_count")),
        "criteria": _project_criteria(raw.get("criteria")),
        "results": response_rows,
        "blocked_reasons": messages if status != "ok" or not data_would_run(raw) else [],
        "warnings": warnings,
        "suggestions": suggestions,
        "timing_ms": _project_timing(raw.get("timing_ms")),
        "preflight": _project_preflight(raw.get("preflight")),
    }
    if raw.get("preview_requested") is True:
        data["preview_requested"] = True
        preview_status = str(raw.get("preview_status") or "unavailable").strip().lower()
        if preview_status not in {"generated", "partially_available", "unavailable", "blocked"}:
            preview_status = "unavailable"
        data["preview_status"] = preview_status
        data["preview_result_count"] = min(
            25,
            _nonnegative_int(raw.get("preview_result_count"), default=0),
        )
        data["preview_thumbnail_count"] = min(
            data["preview_result_count"],
            _nonnegative_int(raw.get("preview_thumbnail_count"), default=0),
        )
        review_url = _safe_review_url(raw.get("review_url"))
        if review_url is not None and preview_status in {"generated", "partially_available"}:
            data["review_url"] = review_url
    projected_errors = [_public_error(code) for code in error_codes]
    if status != "ok" and not projected_errors:
        fallback_code = "search_partially_available" if status == "partially_available" else "search_blocked"
        projected_errors = [_public_error(fallback_code)]
    return ToolProjection(data=data, errors=_dedupe_errors(projected_errors))


def data_would_run(raw: Mapping[str, Any]) -> bool:
    return raw.get("would_run") is True


def _unsafe_result(search_id: str) -> dict[str, Any]:
    return {
        "search_id": search_id,
        "status": "blocked",
        "read_only": True,
        "database_written": False,
        "returned": 0,
        "scanned": 0,
        "would_run": False,
        "would_exceed_threshold": False,
        "candidate_count": None,
        "candidate_count_estimate": None,
        "limit": None,
        "offset": None,
        "candidate_limit": None,
        "requested_window": None,
        "effective_candidate_cap": None,
        "result_window_within_cap": None,
        "person_diversification_status": None,
        "person_diversification_unknown_count": None,
        "person_diversification_ambiguous_count": None,
        "person_diversification_known_identity_count": None,
        "criteria": _empty_criteria(),
        "results": [],
        "blocked_reasons": [PUBLIC_ERROR_MESSAGES["unsafe_executor_result"]],
        "warnings": [],
        "suggestions": ["Use the bounded read-only tool contract and retry the request."],
        "timing_ms": {"total": 0.0},
        "preflight": {},
    }


def _project_result_row(search_id: str, row: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    relative_path = _safe_relative_path(row.get("relative_path"))
    if row.get("relative_path") not in {None, ""} and relative_path is None:
        warnings.append("A stored relative path was omitted because it was not safely root-relative.")
    logical_root = _safe_label(row.get("logical_root_id")) or _safe_label(row.get("root_id"))
    filename = _safe_filename(row.get("filename"))
    if filename is None and relative_path:
        filename = relative_path.rsplit("/", 1)[-1]
    reason = _safe_public_text(row.get("reason")) or PUBLIC_RESULT_REASONS.get(
        search_id,
        "Existing stored evidence matched the read-only search request.",
    )
    projected = {
        "file_id": _optional_nonnegative_int(row.get("file_id")),
        "logical_root": logical_root,
        "filename": filename,
        "width": _optional_nonnegative_int(row.get("width")),
        "height": _optional_nonnegative_int(row.get("height")),
        "missing": _optional_bool(row.get("missing")),
        "score": _optional_number(row.get("score")),
        "similarity": _optional_number(row.get("similarity")),
        "reason": reason,
        "metadata": _project_metadata(row.get("metadata")),
    }
    if relative_path is not None:
        projected["relative_path"] = relative_path
    return {key: projected[key] for key in TOOL_RESULT_ROW_FIELDS if key in projected}, warnings


def _project_metadata(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    projected: dict[str, Any] = {}
    for key in SAFE_METADATA_FIELDS:
        if key not in value:
            continue
        raw = value[key]
        if key == "bbox":
            bbox = _project_number_mapping(raw, ("x1", "y1", "x2", "y2"))
            if bbox:
                projected[key] = bbox
        elif key == "threshold":
            threshold = _project_number_mapping(raw, ("min_score", "max_score"), allow_none=True)
            if threshold:
                projected[key] = threshold
        elif key == "seed_file_ids" and isinstance(raw, (list, tuple)):
            projected[key] = [item for item in (_optional_nonnegative_int(item) for item in raw[:25]) if item is not None]
        elif isinstance(raw, bool):
            projected[key] = raw
        elif isinstance(raw, int):
            projected[key] = raw
        elif isinstance(raw, float) and math.isfinite(raw):
            projected[key] = raw
        else:
            text = _safe_public_text(raw, maximum=200)
            if text is not None:
                projected[key] = text
    return projected


def _project_criteria(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, Mapping) else {}
    roots = raw.get("root_ids") or raw.get("logical_roots") or ()
    if isinstance(roots, str):
        roots = [roots]
    criteria = {
        "logical_roots": [item for item in (_safe_label(root) for root in list(roots)[:25]) if item is not None],
        "path_filter": _safe_filter(raw.get("path_filter")),
        "folder_filter": _safe_filter(raw.get("folder_filter")),
        "include_tags": _safe_text_list(raw.get("include_tags")),
        "include_all_tags": _safe_text_list(raw.get("include_all_tags")),
        "include_any_tags": _safe_text_list(raw.get("include_any_tags")),
        "exclude_tags": _safe_text_list(raw.get("exclude_tags")),
    }
    return {key: criteria[key] for key in TOOL_CRITERIA_FIELDS}


def _empty_criteria() -> dict[str, Any]:
    return {
        "logical_roots": [],
        "path_filter": None,
        "folder_filter": None,
        "include_tags": [],
        "include_all_tags": [],
        "include_any_tags": [],
        "exclude_tags": [],
    }


def _project_preflight(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    status = str(value.get("status") or "").strip().lower()
    if status not in {"ok", "blocked", "partially_available", "error"}:
        status = "blocked"
    projected = {
        "status": status,
        "candidate_count": _optional_nonnegative_int(value.get("candidate_count")),
        "candidate_count_estimate": _optional_nonnegative_int(value.get("candidate_count_estimate")),
        "would_exceed_threshold": value.get("would_exceed_threshold") is True,
        "would_run": value.get("would_run") is True,
        "requested_window": _optional_nonnegative_int(value.get("requested_window")),
        "effective_candidate_cap": _optional_nonnegative_int(value.get("effective_candidate_cap")),
        "result_window_within_cap": _optional_bool(value.get("result_window_within_cap")),
    }
    return projected


def _project_mode(item: Mapping[str, Any], *, deferred: bool) -> dict[str, Any] | None:
    search_id = _safe_identifier(item.get("id"))
    if search_id not in PUBLIC_MODE_INFO:
        return None
    name, description = PUBLIC_MODE_INFO[search_id]
    if deferred:
        return {
            "id": search_id,
            "name": name,
            "description": description,
            "execution_supported": False,
            "execution_state": "deferred",
            "execution_reason": "This mode is deferred and is not callable through the tool API.",
        }
    return {
        "id": search_id,
        "name": name,
        "description": description,
        "execution_supported": item.get("execution_supported") is True,
        "execution_state": "available" if item.get("execution_supported") is True else "unavailable",
        "can_estimate_without_scoring": item.get("can_estimate_without_scoring") is True,
        "supports_large_search_preflight": item.get("supports_large_search_preflight") is True,
        "request_contract": _project_request_contract(item.get("request_contract")),
        "read_only": True,
    }


def _project_request_contract(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, Mapping) else {}
    anchor = raw.get("anchor_input") if isinstance(raw.get("anchor_input"), Mapping) else {}
    projected = {
        "supported_criteria": _filter_request_options(raw.get("supported_criteria")),
        "common_request_options": _filter_request_options(raw.get("common_request_options")),
        "mode_specific_options": _filter_request_options(raw.get("mode_specific_options")),
        "request_options": _filter_request_options(raw.get("request_options")),
        "required_request_options": _filter_request_options(raw.get("required_request_options")),
        "anchor_input": {
            "required": anchor.get("required") is True,
            "one_of": ["anchor_file_id"] if anchor.get("required") is True else [],
        },
        "hard_caps": _project_hard_caps(raw.get("hard_caps")),
        "requires_candidate_limit": raw.get("requires_candidate_limit") is True,
        "supports_offset": raw.get("supports_offset") is True,
        "read_only": True,
    }
    if raw.get("bounded_result_window") is not None:
        projected["bounded_result_window"] = {
            "requested_window": "offset + limit",
            "effective_candidate_cap": "candidate_limit when supplied, otherwise the core hard cap",
            "impossible_window_behavior": "blocked before candidate scoring or result-row fetching",
            "estimate_only_behavior": "candidate sizing only; impossible windows report would_run=false",
        }
    if raw.get("body_crop_result_window") is not None:
        projected["body_crop_result_window"] = {
            "requested_window": "offset + limit",
            "effective_candidate_cap": "candidate_limit when supplied, otherwise the core hard cap",
            "impossible_window_behavior": "blocked before candidate scoring or result-row fetching",
            "estimate_only_behavior": "candidate sizing only; impossible windows report would_run=false",
        }
    person = raw.get("person_diversification") if isinstance(raw.get("person_diversification"), Mapping) else None
    if person is not None:
        availability = str(person.get("availability") or "unavailable")
        if availability not in {"available", "profile_evidence_dependent", "unavailable"}:
            availability = "unavailable"
        projected["person_diversification"] = {
            "supported": person.get("supported") is True,
            "availability": availability,
            "required_evidence": "Recognized authoritative canonical person identity links already stored by the library.",
            "authoritative_combinations": [
                {"source": source, "link_type": link_type}
                for source, link_type in AUTHORITATIVE_PERSON_LINK_COMBINATIONS
            ],
            "unknown_policy": (
                "At most one unassigned or ambiguous result may be returned with partial status and a warning."
            ),
            "ambiguous_policy": (
                "Multiple qualifying person links make a file ambiguous; it consumes no known-person slot."
            ),
            "unavailable_reason": (
                "Recognized authoritative canonical person identity evidence is unavailable in this profile."
                if availability == "unavailable"
                else None
            ),
        }
    return projected


def _project_root(item: Mapping[str, Any]) -> dict[str, Any] | None:
    root_id = _safe_label(item.get("root_id"))
    display_name = _safe_public_text(item.get("display_name") or item.get("root_name"), maximum=100)
    if root_id is None:
        return None
    return {
        "logical_root_id": root_id,
        "display_name": display_name or root_id,
        "enabled": item.get("enabled") is True,
    }


def _project_hard_caps(value: Any) -> dict[str, int]:
    raw = value if isinstance(value, Mapping) else {}
    projected: dict[str, int] = {}
    for key in ("limit", "candidate_limit", "large_search_threshold_default"):
        number = _optional_nonnegative_int(raw.get(key))
        if number is not None:
            projected[key] = number
    return projected


def _project_timing(value: Any) -> dict[str, float]:
    raw = value if isinstance(value, Mapping) else {}
    total = _optional_number(raw.get("total"))
    return {"total": max(0.0, float(total or 0.0))}


def _public_status_messages(
    raw: Mapping[str, Any],
    status: str,
    error_codes: Sequence[str],
) -> tuple[list[str], list[str]]:
    if raw.get("result_window_within_cap") is False:
        return (
            ["Requested result window exceeds the effective candidate cap."],
            ["Lower offset or limit, or raise candidate_limit within the advertised hard cap."],
        )
    if raw.get("would_exceed_threshold") is True:
        return (
            ["Estimated candidate count exceeds the bounded tool threshold."],
            ["Narrow by logical root, root-relative path, folder, or stored tags."],
        )
    if error_codes:
        messages = [PUBLIC_ERROR_MESSAGES.get(code, PUBLIC_ERROR_MESSAGES["search_error"]) for code in error_codes]
    elif status == "partially_available":
        messages = [PUBLIC_ERROR_MESSAGES["search_partially_available"]]
    elif status != "ok" or raw.get("would_run") is not True:
        messages = [PUBLIC_ERROR_MESSAGES["search_blocked"]]
    else:
        messages = []
    suggestions = [] if not messages else ["Choose a callable mode and narrow the safe search criteria before retrying."]
    return list(dict.fromkeys(messages)), suggestions


def _public_error(code: str) -> dict[str, str]:
    public_code = code if code in PUBLIC_ERROR_MESSAGES else "search_error"
    return {"code": public_code, "message": PUBLIC_ERROR_MESSAGES[public_code]}


def _person_diversification_status(value: Any) -> str | None:
    status = str(value or "").strip().lower()
    return status if status in {"complete", "partial_unknown", "partial_ambiguous", "unavailable"} else None


def _error_codes(errors: Sequence[Mapping[str, Any] | str]) -> list[str]:
    codes: list[str] = []
    for error in errors:
        if isinstance(error, Mapping):
            code = str(error.get("code") or "search_error").strip()
        else:
            code = "search_error"
        codes.append(code if code in PUBLIC_ERROR_MESSAGES else "search_error")
    return list(dict.fromkeys(codes))


def _dedupe_errors(errors: Sequence[dict[str, str]]) -> list[dict[str, str]]:
    selected: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for error in errors:
        marker = (error["code"], error["message"])
        if marker not in seen:
            seen.add(marker)
            selected.append(error)
    return selected


def _filter_request_options(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if str(item) in SAFE_REQUEST_OPTIONS]


def _safe_relative_path(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip().replace("\\", "/")
    if not candidate or _contains_absolute_path(candidate) or candidate.startswith("/"):
        return None
    parts = candidate.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    if any(":" in part or "\x00" in part for part in parts):
        return None
    return "/".join(parts)[:500]


def _safe_filter(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or _contains_absolute_path(candidate) or "file://" in candidate.lower():
        return None
    normalized = candidate.replace("\\", "/")
    if ".." in normalized.split("/") or "\x00" in normalized:
        return None
    return normalized[:200]


def _safe_filename(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or "/" in candidate or "\\" in candidate or ":" in candidate or "\x00" in candidate:
        return None
    return candidate[:255]


def _safe_label(value: Any) -> str | None:
    text = _safe_public_text(value, maximum=100)
    if text is None or "/" in text or "\\" in text or ".." in text:
        return None
    return text


def _safe_identifier(value: Any) -> str | None:
    text = _safe_label(value)
    if text is None or not re.fullmatch(r"[A-Za-z0-9_.-]+", text):
        return None
    return text


def _safe_public_text(value: Any, *, maximum: int = 500) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = " ".join(value.strip().split())
    lowered = candidate.lower()
    if not candidate or _contains_absolute_path(candidate) or "file://" in lowered:
        return None
    if any(marker in lowered for marker in INTERNAL_TEXT_MARKERS):
        return None
    if SQL_FRAGMENT_PATTERN.search(candidate):
        return None
    return candidate[:maximum]


def _safe_text_list(value: Any) -> list[str]:
    if isinstance(value, str):
        values: Iterable[Any] = [value]
    elif isinstance(value, (list, tuple)):
        values = value[:25]
    else:
        values = ()
    return [text for item in values if (text := _safe_public_text(item, maximum=100)) is not None]


def _contains_absolute_path(value: str) -> bool:
    return bool(
        WINDOWS_ABSOLUTE_PATTERN.search(value)
        or UNC_PATTERN.search(value)
        or POSIX_ABSOLUTE_PATTERN.search(value)
    )


def _safe_review_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    try:
        parsed = urlparse(candidate)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment or port is None or port < 1 or port > 65535:
        return None
    if not re.fullmatch(r"/tools/library-search/previews/[0-9a-f]{48}/", parsed.path):
        return None
    return candidate


def _project_number_mapping(value: Any, keys: Sequence[str], *, allow_none: bool = False) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    projected: dict[str, Any] = {}
    for key in keys:
        number = _optional_number(value.get(key))
        if number is not None:
            projected[key] = number
        elif allow_none and key in value:
            projected[key] = None
    return projected


def _mapping_list(value: Any, *, maximum: int) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value[:maximum] if isinstance(item, Mapping)]


def _nonnegative_int(value: Any, *, default: int) -> int:
    projected = _optional_nonnegative_int(value)
    return default if projected is None else projected


def _optional_nonnegative_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return max(0, value)


def _optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    return None


def _optional_number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value
