from __future__ import annotations

from dataclasses import asdict, dataclass
import html
import json
import math
from typing import TYPE_CHECKING, Any, Sequence
from time import perf_counter

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import display_path
from library_manager.db.schema_catalog import quote_identifier
from library_manager.face_search.similarity import cosine_similarity, decode_float32_vector, normalize
from library_manager.person_identity_evidence import authoritative_person_evidence_for_files
from library_manager.search_capabilities import (
    BOUNDED_RESULT_WINDOW_MODES,
    EXECUTION_MODE_SET,
    get_search_capability,
)
from library_manager.siglip2_current_location import (
    SIGLIP2_L2_NORMALIZATION_POLICY,
    SIGLIP2_OUTPUT_ENCODING,
    SIGLIP2_WHOLE_IMAGE_DIMENSION,
    SIGLIP2_WHOLE_IMAGE_MODEL,
    valid_l2_siglip2_embedding,
)

if TYPE_CHECKING:
    from library_manager.search_request import SearchRequestCommon


EXECUTABLE_SEARCH_IDS = EXECUTION_MODE_SET
SIMILARITY_SEARCH_IDS = frozenset(
    {
        "global_image_similarity_search",
        "outfit_similarity_search",
        "setting_similarity_search",
        "pose_similarity_search",
    }
)
MAX_LIMIT = 100
MAX_CANDIDATE_LIMIT = 10_000
DEFAULT_LARGE_SEARCH_THRESHOLD = 50_000
DEFAULT_LIMIT = 25
BODY_CROP_REGION_TYPES = (
    "full_person",
    "upper_body",
    "torso",
    "chest",
    "waist",
    "pelvis_hips",
    "pelvis_buttocks_candidate",
    "legs",
    "both_thighs",
    "left_thigh",
    "right_thigh",
)
BODY_CROP_REGION_PRIORITY = {
    "full_person": 100,
    "upper_body": 90,
    "torso": 85,
    "chest": 80,
    "pelvis_hips": 76,
    "waist": 74,
    "legs": 70,
    "both_thighs": 65,
    "left_thigh": 60,
    "right_thigh": 60,
    "pelvis_buttocks_candidate": 55,
}


@dataclass(frozen=True)
class SearchExecutionOptions:
    search_id: str
    anchor_file_id: int | None = None
    anchor_path: str | None = None
    root_ids: tuple[str, ...] = ()
    database_root_names: tuple[str, ...] = ()
    root_identity_map: tuple[tuple[str, str], ...] = ()
    path_filter: str | None = None
    folder_filter: str | None = None
    include_tags: tuple[str, ...] = ()
    include_all_tags: tuple[str, ...] = ()
    include_any_tags: tuple[str, ...] = ()
    exclude_tags: tuple[str, ...] = ()
    limit: int = DEFAULT_LIMIT
    offset: int = 0
    candidate_limit: int | None = None
    min_similarity: float | None = None
    max_similarity: float | None = None
    min_score: float | None = None
    max_score: float | None = None
    require_file_exists: bool = False
    include_missing_files: bool = False
    diversify_by_folder: bool = False
    diversify_by_person: bool = False
    unassigned_only: bool = False
    seed_tag: str | None = None
    distinct_files: bool = False
    region_types: tuple[str, ...] = ()
    exclude_truncated: bool = False
    usable_for_embedding_only: bool = False
    min_crop_width: int | None = None
    min_crop_height: int | None = None
    estimate_only: bool = False
    large_search_threshold: int | None = None
    allow_large_search: bool = False
    embedding_model_identity: str | None = None
    embedding_model_revision: str | None = None
    embedding_preprocessing_identity: str | None = None
    embedding_processor_config_identity: str | None = None
    embedding_normalization_policy: str | None = None
    legacy_siglip2: bool = False

    def normalized(self) -> "SearchExecutionOptions":
        search_id = str(self.search_id or "").strip()
        anchor_path = str(self.anchor_path).strip() if self.anchor_path is not None else None
        path_filter = str(self.path_filter).strip() if self.path_filter is not None else None
        folder_filter = str(self.folder_filter).strip() if self.folder_filter is not None else None
        seed_tag = str(self.seed_tag).strip() if self.seed_tag is not None else None
        root_ids = tuple(
            dict.fromkeys(
                normalized
                for raw in self.root_ids
                if (normalized := str(raw).strip())
            )
        )
        database_root_names = tuple(
            dict.fromkeys(
                normalized
                for raw in self.database_root_names
                if (normalized := str(raw).strip())
            )
        )
        root_identity_map = tuple(
            (str(database_name).strip(), str(logical_id).strip())
            for database_name, logical_id in self.root_identity_map
            if str(database_name).strip() and str(logical_id).strip()
        )
        region_types = tuple(
            dict.fromkeys(
                part.strip()
                for raw in self.region_types
                for part in str(raw).split(",")
                if part.strip()
            )
        )
        include_tags = _normalized_criteria_terms(self.include_tags)
        include_all_tags = _normalized_criteria_terms(self.include_all_tags)
        include_any_tags = _normalized_criteria_terms(self.include_any_tags)
        exclude_tags = _normalized_criteria_terms(self.exclude_tags)
        return SearchExecutionOptions(
            search_id=search_id,
            anchor_file_id=self.anchor_file_id,
            anchor_path=anchor_path or None,
            root_ids=root_ids,
            database_root_names=database_root_names,
            root_identity_map=root_identity_map,
            path_filter=path_filter or None,
            folder_filter=folder_filter or None,
            include_tags=include_tags,
            include_all_tags=include_all_tags,
            include_any_tags=include_any_tags,
            exclude_tags=exclude_tags,
            limit=max(1, min(int(self.limit or DEFAULT_LIMIT), MAX_LIMIT)),
            offset=max(0, int(self.offset or 0)),
            candidate_limit=None if self.candidate_limit is None else max(1, min(int(self.candidate_limit), MAX_CANDIDATE_LIMIT)),
            min_similarity=self.min_similarity,
            max_similarity=self.max_similarity,
            min_score=self.min_score,
            max_score=self.max_score,
            require_file_exists=self.require_file_exists,
            include_missing_files=self.include_missing_files,
            diversify_by_folder=self.diversify_by_folder,
            diversify_by_person=self.diversify_by_person,
            unassigned_only=self.unassigned_only,
            seed_tag=seed_tag or None,
            distinct_files=self.distinct_files,
            region_types=region_types,
            exclude_truncated=self.exclude_truncated,
            usable_for_embedding_only=self.usable_for_embedding_only,
            min_crop_width=None if self.min_crop_width is None else max(0, int(self.min_crop_width)),
            min_crop_height=None if self.min_crop_height is None else max(0, int(self.min_crop_height)),
            estimate_only=self.estimate_only,
            large_search_threshold=None if self.large_search_threshold is None else max(0, int(self.large_search_threshold)),
            allow_large_search=self.allow_large_search,
            embedding_model_identity=self.embedding_model_identity,
            embedding_model_revision=self.embedding_model_revision,
            embedding_preprocessing_identity=self.embedding_preprocessing_identity,
            embedding_processor_config_identity=self.embedding_processor_config_identity,
            embedding_normalization_policy=self.embedding_normalization_policy,
            legacy_siglip2=self.legacy_siglip2,
        )


def _normalized_criteria_terms(values: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if not values:
        return ()
    terms: list[str] = []
    seen: set[str] = set()
    for raw in values:
        for part in str(raw).split(","):
            term = part.strip().lower()
            if term and term not in seen:
                seen.add(term)
                terms.append(term)
    return tuple(terms)


def _search_criteria(opts: SearchExecutionOptions) -> dict[str, Any]:
    return {
        "root_ids": list(opts.root_ids),
        "path_filter": opts.path_filter,
        "folder_filter": opts.folder_filter,
        "include_tags": list(opts.include_tags),
        "include_all_tags": list(opts.include_all_tags),
        "include_any_tags": list(opts.include_any_tags),
        "exclude_tags": list(opts.exclude_tags),
        "estimate_only": bool(opts.estimate_only),
        "large_search_threshold": opts.large_search_threshold,
        "allow_large_search": bool(opts.allow_large_search),
    }


def _tag_filter_terms(opts: SearchExecutionOptions) -> dict[str, tuple[str, ...]]:
    include_all = _normalized_criteria_terms((*opts.include_tags, *opts.include_all_tags))
    return {
        "include_all": include_all,
        "include_any": _normalized_criteria_terms(opts.include_any_tags),
        "exclude": _normalized_criteria_terms(opts.exclude_tags),
    }


def _has_tag_filters(opts: SearchExecutionOptions) -> bool:
    terms = _tag_filter_terms(opts)
    return bool(terms["include_all"] or terms["include_any"] or terms["exclude"])


def _preflight_enabled(opts: SearchExecutionOptions) -> bool:
    return bool(
        opts.estimate_only
        or opts.large_search_threshold is not None
        or _has_tag_filters(opts)
        or opts.root_ids
        or opts.path_filter
        or opts.folder_filter
    )


def _effective_large_search_threshold(opts: SearchExecutionOptions) -> int:
    threshold = DEFAULT_LARGE_SEARCH_THRESHOLD if opts.large_search_threshold is None else int(opts.large_search_threshold)
    return max(0, threshold)


def _candidate_count_threshold_exceeded(candidate_count: int, opts: SearchExecutionOptions) -> bool:
    return candidate_count > _effective_large_search_threshold(opts)


def _large_search_block(opts: SearchExecutionOptions, capability: dict[str, Any], candidate_count: int) -> dict[str, Any]:
    threshold = _effective_large_search_threshold(opts)
    return _blocked(
        opts,
        capability,
        [
            f"Estimated candidate count {candidate_count} exceeds large_search_threshold={threshold}.",
            "Use root/path/folder/tag criteria to narrow the candidate pool or pass --allow-large-search.",
        ],
    )


def _estimated(
    opts: SearchExecutionOptions,
    capability: dict[str, Any],
    *,
    candidate_count: int,
    method: str,
) -> dict[str, Any]:
    payload = _complete(opts, capability, [], scanned=0, method=method)
    payload["candidate_count"] = candidate_count
    payload["candidate_count_estimate"] = candidate_count
    payload["criteria"] = _search_criteria(opts)
    threshold_exceeded = _candidate_count_threshold_exceeded(candidate_count, opts)
    payload["would_run"] = not (_preflight_enabled(opts) and threshold_exceeded) or opts.allow_large_search
    payload["would_exceed_threshold"] = threshold_exceeded if _preflight_enabled(opts) else False
    payload["results"] = []
    payload["scanned"] = 0
    payload["returned"] = 0
    if opts.search_id in BOUNDED_RESULT_WINDOW_MODES and not _result_window_within_cap(opts):
        payload["would_run"] = False
        payload["warnings"] = [_result_window_reason(opts)]
        payload["suggestions"] = [_result_window_suggestion()]
    return payload


def execute_search(
    db: ReadOnlySQLite,
    request: SearchExecutionOptions | SearchRequestCommon,
    *,
    option_overrides: dict[str, Any] | None = None,
    explicitly_requested_options: set[str] | None = None,
) -> dict[str, Any]:
    started_at = perf_counter()
    from library_manager.search_request import validate_search_request

    decision = validate_search_request(
        db,
        request,
        option_overrides=option_overrides,
        explicitly_requested_options=explicitly_requested_options,
    )
    if decision.errors:
        result = _validation_block(decision.options, decision.capability, decision.errors)
    else:
        result = _execute_search_impl(db, decision.options, decision.capability)
    _apply_root_identity(result, decision.options)
    result = _ensure_response_defaults(result)
    timing_ms = dict(result.get("timing_ms") or {})
    timing_ms["total"] = (perf_counter() - started_at) * 1000.0
    result["timing_ms"] = timing_ms
    return result


def _execute_search_impl(
    db: ReadOnlySQLite,
    options: SearchExecutionOptions,
    capability: dict[str, Any] | None = None,
) -> dict[str, Any]:
    opts = options.normalized()
    capability = capability or get_search_capability(db, opts.search_id)
    if capability is None:
        return _blocked(opts, None, [f"Unknown search capability: {opts.search_id}"])
    if opts.search_id not in EXECUTABLE_SEARCH_IDS:
        return _blocked(opts, capability, [f"Search execution is not implemented for {opts.search_id} in Track A"])
    if capability["status"] == "blocked":
        return _blocked(opts, capability, capability.get("missing_requirements") or ["Capability is blocked in this profile"])
    if _has_tag_filters(opts) and not _has_table(db, "image_tags"):
        return _blocked(opts, capability, ["Tag filters require image_tags, which is unavailable in this profile"])

    if opts.search_id in {"global_image_similarity_search", "setting_similarity_search"}:
        return _global_similarity(db, opts, capability)
    if opts.search_id == "outfit_similarity_search":
        return _region_similarity(db, opts, capability, mode="outfit")
    if opts.search_id == "pose_similarity_search":
        return _pose_similarity(db, opts, capability)
    if opts.search_id == "body_framing_search":
        return _body_framing(db, opts, capability)
    if opts.search_id == "person_bbox_search":
        return _person_bbox(db, opts, capability)
    if opts.search_id == "full_body_candidate_search":
        return _full_body(db, opts, capability)
    if opts.search_id == "body_crop_candidate_search":
        return _body_crop(db, opts, capability)
    if opts.search_id == "watermark_filter":
        return _watermark_filter(db, opts, capability)
    if opts.search_id == "label_propagation_queue":
        return _label_propagation_queue(db, opts, capability)
    return _blocked(opts, capability, [f"Unhandled search capability: {opts.search_id}"])


def search_result_to_html(result: dict[str, Any]) -> str:
    rows = "\n".join(_html_row(row) for row in result.get("results") or [])
    title = f"Search review: {result.get('search_id')}"
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{_esc(title)}</title>"
        "<style>"
        "body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#222}"
        "table{border-collapse:collapse;width:100%;font-size:13px}"
        "td,th{border:1px solid #ddd;padding:6px;vertical-align:top}"
        "th{background:#f5f5f5;text-align:left}"
        ".muted{color:#666}code{white-space:pre-wrap}"
        "</style></head><body>"
        f"<h1>{_esc(title)}</h1>"
        "<p class='muted'>Read-only review output. No source images are served, copied, moved, or modified. No decisions are written.</p>"
        f"<p>Status: {_esc(result.get('status'))}; returned: {_esc(result.get('returned'))}; scanned: {_esc(result.get('scanned'))}; database_written: {_esc(result.get('database_written'))}</p>"
        "<table><thead><tr><th>Score</th><th>File</th><th>Reason</th><th>Metadata</th></tr></thead><tbody>"
        f"{rows}"
        "</tbody></table></body></html>"
    )


def _global_similarity(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    if opts.candidate_limit is None and not opts.estimate_only:
        return _blocked(opts, capability, ["candidate_limit is required for exact embedding similarity scans"])
    source = _global_embedding_source(db, opts)
    if source is None:
        return _blocked(opts, capability, ["No populated global image embedding table is available"])
    return _embedding_similarity(db, opts, capability, source)


def _region_similarity(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any], *, mode: str) -> dict[str, Any]:
    if opts.candidate_limit is None and not opts.estimate_only:
        return _blocked(opts, capability, ["candidate_limit is required for exact embedding similarity scans"])
    if not _has_table(db, "region_embeddings") or not _has_table(db, "image_regions"):
        return _blocked(opts, capability, ["missing object: region_embeddings", "missing object: image_regions"])
    region_types = ("person", "full_person", "body", "body_crop", "upper_body", "torso", "outfit")
    region_type_sql = "(" + ",".join(f"'{region_type}'" for region_type in region_types) + ")"
    source = {
        "kind": mode,
        "embedding_table": "region_embeddings",
        "id_column": "region_id",
        "model_column": "model_name",
        "status_column": "status",
        "join_sql": "JOIN image_regions ir ON ir.region_id = re.region_id JOIN files f ON f.file_id = ir.file_id",
        "alias": "re",
        "file_id_expr": "ir.file_id",
        "extra_select": (
            "ir.region_id, ir.region_type, ir.confidence AS region_confidence, "
            "ir.bbox_x1, ir.bbox_y1, ir.bbox_x2, ir.bbox_y2, ir.source_width, ir.source_height"
        ),
        "where_sql": f"ir.region_type IN {region_type_sql}",
        "anchor_missing_reason": (
            "Anchor outfit/body-region embedding was not found. Track A does not use face-region embeddings "
            "as outfit evidence and does not generate new region embeddings."
        ),
    }
    return _embedding_similarity(db, opts, capability, source)


def _pose_similarity(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    return _blocked(
        opts,
        capability,
        [
            "pose_similarity_search needs a persisted pose embedding or similarity source. "
            "Track A does not synthesize similarity from pose labels or run pose generation jobs."
        ],
    )


def _body_framing(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    if not _has_table(db, "pose_derived_person_metrics"):
        return _blocked(opts, capability, ["missing object: pose_derived_person_metrics"])
    where = ["1=1"]
    params: list[Any] = []
    _append_file_filters(where, params, opts, "f")
    if opts.min_score is not None:
        where.append("COALESCE(pm.visible_body_coverage, pm.overall_confidence, 0) >= ?")
        params.append(float(opts.min_score))
    if opts.max_score is not None:
        where.append("COALESCE(pm.visible_body_coverage, pm.overall_confidence, 0) <= ?")
        params.append(float(opts.max_score))
    candidate_count = db.fetch_one(
        f"""
        SELECT COUNT(*) AS candidate_count
        FROM pose_derived_person_metrics pm
        JOIN files f ON f.file_id = pm.file_id
        WHERE {" AND ".join(where)}
        """,
        params,
    )
    count = int(candidate_count["candidate_count"]) if candidate_count else 0
    if opts.estimate_only:
        return _estimated(opts, capability, candidate_count=count, method="read_only_body_framing_estimate")
    if _preflight_enabled(opts) and _candidate_count_threshold_exceeded(count, opts) and not opts.allow_large_search:
        return {
            **_large_search_block(opts, capability, count),
            "candidate_count": count,
            "candidate_count_estimate": count,
            "would_run": False,
            "would_exceed_threshold": True,
        }
    params.extend([opts.limit, opts.offset])
    rows = db.fetch_all(
        f"""
        SELECT pm.*, f.path, f.root_name, f.relative_path, f.parent_folder, f.filename,
               f.width, f.height, f.missing
        FROM pose_derived_person_metrics pm
        JOIN files f ON f.file_id = pm.file_id
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(pm.visible_body_coverage, pm.overall_confidence, 0) DESC, pm.file_id
        LIMIT ? OFFSET ?
        """,
        params,
    )
    results = [
        _result_payload(
            row,
            score=_coalesce_float(row, "visible_body_coverage", "overall_confidence"),
            reason="Stored pose_derived_person_metrics indicate usable body framing.",
            metadata=_body_metadata(row),
        )
        for row in rows
    ]
    return _complete(opts, capability, results, scanned=len(rows), method="read_only_body_framing")


def _person_bbox(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    if _has_table(db, "image_regions"):
        return _image_region_bbox(db, opts, capability)
    if _has_table(db, "pose_derived_regions"):
        return _pose_region_bbox(db, opts, capability)
    return _blocked(opts, capability, ["missing object: image_regions", "missing object: pose_derived_regions"])


def _full_body(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    if not _has_table(db, "pose_derived_person_metrics"):
        return _blocked(opts, capability, ["missing object: pose_derived_person_metrics"])
    where = ["COALESCE(pm.usable_for_full_person, 0) = 1"]
    params: list[Any] = []
    _append_file_filters(where, params, opts, "f")
    if opts.min_score is not None:
        where.append("COALESCE(pm.overall_confidence, pm.confidence_coverage, 0) >= ?")
        params.append(float(opts.min_score))
    candidate_count = db.fetch_one(
        f"""
        SELECT COUNT(*) AS candidate_count
        FROM pose_derived_person_metrics pm
        JOIN files f ON f.file_id = pm.file_id
        WHERE {" AND ".join(where)}
        """,
        params,
    )
    count = int(candidate_count["candidate_count"]) if candidate_count else 0
    if opts.estimate_only:
        return _estimated(opts, capability, candidate_count=count, method="read_only_full_body_candidates_estimate")
    if _preflight_enabled(opts) and _candidate_count_threshold_exceeded(count, opts) and not opts.allow_large_search:
        return {
            **_large_search_block(opts, capability, count),
            "candidate_count": count,
            "candidate_count_estimate": count,
            "would_run": False,
            "would_exceed_threshold": True,
        }
    params.extend([opts.limit, opts.offset])
    rows = db.fetch_all(
        f"""
        SELECT pm.*, f.path, f.root_name, f.relative_path, f.parent_folder, f.filename,
               f.width, f.height, f.missing
        FROM pose_derived_person_metrics pm
        JOIN files f ON f.file_id = pm.file_id
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(pm.overall_confidence, pm.confidence_coverage, 0) DESC, pm.file_id
        LIMIT ? OFFSET ?
        """,
        params,
    )
    results = [
        _result_payload(
            row,
            score=_coalesce_float(row, "overall_confidence", "confidence_coverage"),
            reason="Stored person metrics mark this person instance usable for full-body review.",
            metadata=_body_metadata(row),
        )
        for row in rows
    ]
    return _complete(opts, capability, results, scanned=len(rows), method="read_only_full_body_candidates")


def _body_crop(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    if not _has_table(db, "pose_derived_regions"):
        return _blocked(opts, capability, ["missing object: pose_derived_regions"])
    requested_region_types = opts.region_types or BODY_CROP_REGION_TYPES
    invalid_region_types = [region_type for region_type in requested_region_types if region_type not in BODY_CROP_REGION_TYPES]
    if invalid_region_types:
        return _blocked(
            opts,
            capability,
            [
                "Invalid body crop region_type value(s): "
                f"{', '.join(invalid_region_types)}. Allowed values: {', '.join(BODY_CROP_REGION_TYPES)}"
            ],
        )
    if not opts.estimate_only and not _body_crop_window_within_cap(opts):
        return _body_crop_window_block(opts, capability)
    region_type_placeholders = ",".join("?" for _ in requested_region_types)
    where = [
        "COALESCE(pr.region_usable, 0) = 1",
        f"pr.region_type IN ({region_type_placeholders})",
    ]
    params: list[Any] = [*requested_region_types]
    if opts.exclude_truncated:
        where.append("COALESCE(pr.region_truncated, 0) = 0")
    if opts.usable_for_embedding_only:
        where.append("COALESCE(pr.usable_for_embedding, 0) = 1")
    if opts.min_crop_width is not None:
        where.append("COALESCE(pr.crop_width, 0) >= ?")
        params.append(opts.min_crop_width)
    if opts.min_crop_height is not None:
        where.append("COALESCE(pr.crop_height, 0) >= ?")
        params.append(opts.min_crop_height)
    _append_file_filters(where, params, opts, "f")
    candidate_count = _count_body_crop_candidates(db, where, params)
    if opts.estimate_only:
        result = _estimated(opts, capability, candidate_count=candidate_count, method="read_only_body_crop_candidates_estimate")
        _add_body_crop_window_details(result, opts)
        if not _body_crop_window_within_cap(opts):
            result["would_run"] = False
            result["warnings"] = [_body_crop_window_reason(opts)]
            result["suggestions"] = [_body_crop_window_suggestion()]
        return result
    if _preflight_enabled(opts) and _candidate_count_threshold_exceeded(candidate_count, opts) and not opts.allow_large_search:
        return {
            **_large_search_block(opts, capability, candidate_count),
            "candidate_count": candidate_count,
            "candidate_count_estimate": candidate_count,
            "would_run": False,
            "would_exceed_threshold": True,
        }
    if candidate_count == 0:
        return {
            **_blocked(
                opts,
                capability,
                [
                    "No eligible body/person crop regions were found in pose_derived_regions. "
                    "Face/head regions and rows outside the requested body crop filters are excluded."
                ],
            ),
            "status": "partially_available",
        }
    needs_post_filter = opts.distinct_files or opts.diversify_by_folder or opts.diversify_by_person
    pool_limit = _body_crop_pool_limit(opts) if needs_post_filter else opts.limit
    sql_offset = 0 if needs_post_filter else opts.offset
    query_params = [*params]
    query_params.extend([pool_limit, sql_offset])
    rows = db.fetch_all(
        f"""
        SELECT pr.*, f.path, f.root_name, f.relative_path, f.parent_folder, f.filename,
               f.width, f.height, f.missing,
               COALESCE(pr.crop_width, 0) * COALESCE(pr.crop_height, 0) AS body_crop_area,
               {_body_crop_priority_case()} AS body_crop_region_priority,
               ROUND(
                   (CASE WHEN COALESCE(pr.usable_for_embedding, 0) = 1 THEN 0.45 ELSE 0 END) +
                   (CASE WHEN COALESCE(pr.region_truncated, 0) = 0 THEN 0.25 ELSE 0 END) +
                   (MIN((COALESCE(pr.crop_width, 0) * COALESCE(pr.crop_height, 0)) / 500000.0, 1.0) * 0.20) +
                   (({_body_crop_priority_case()}) / 1000.0),
                   6
               ) AS body_crop_score
        FROM pose_derived_regions pr
        JOIN files f ON f.file_id = pr.file_id
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(pr.usable_for_embedding, 0) DESC,
                 CASE WHEN COALESCE(pr.region_truncated, 0) = 0 THEN 1 ELSE 0 END DESC,
                 body_crop_area DESC,
                 body_crop_region_priority DESC,
                 COALESCE(pr.anchor_confidence, 0) DESC,
                 pr.file_id,
                 pr.derived_region_id
        LIMIT ? OFFSET ?
        """,
        query_params,
    )
    if opts.diversify_by_person:
        identity_error = _attach_authoritative_person_identity_evidence(db, rows)
        if identity_error is not None:
            return _blocked(opts, capability, [identity_error])
    scanned = len(rows)
    selected_scored: list[tuple[float, dict[str, Any]]] = []
    if needs_post_filter:
        scored_rows = [(float(row.get("body_crop_score") or 0.0), row) for row in rows]
        if opts.distinct_files:
            scored_rows = _distinct_file_rows(scored_rows)
        if opts.diversify_by_folder or opts.diversify_by_person:
            scored_rows = _diversify(scored_rows, opts, target_limit=opts.offset + opts.limit)
        selected_scored = scored_rows[opts.offset : opts.offset + opts.limit]
        rows = [row for _, row in selected_scored]
    results = [
        _result_payload(
            row,
            score=_coalesce_float(row, "body_crop_score"),
            reason=f"Stored pose_derived_regions {row.get('region_type')} crop is marked usable.",
            metadata={**_region_metadata(row), **_person_identity_metadata(row, opts)},
        )
        for row in rows
    ]
    result = _complete(opts, capability, results, scanned=scanned, method="read_only_body_crop_candidates")
    _add_body_crop_window_details(result, opts)
    _apply_person_diversification_outcome(result, selected_scored, opts)
    return result


def _count_body_crop_candidates(db: ReadOnlySQLite, where: Sequence[str], params: Sequence[Any]) -> int:
    row = db.fetch_one(
        f"""
        SELECT COUNT(*) AS candidate_count
        FROM pose_derived_regions pr
        JOIN files f ON f.file_id = pr.file_id
        WHERE {" AND ".join(where)}
        """,
        params,
    )
    return int(row["candidate_count"]) if row else 0


def _body_crop_pool_limit(opts: SearchExecutionOptions) -> int:
    requested_window = opts.limit + opts.offset
    requested = max(requested_window, requested_window * 25, 250)
    return min(requested, _effective_body_crop_pool_cap(opts))


def _effective_body_crop_pool_cap(opts: SearchExecutionOptions) -> int:
    return _effective_result_window_cap(opts)


def _effective_result_window_cap(opts: SearchExecutionOptions) -> int:
    if opts.candidate_limit is None:
        return MAX_CANDIDATE_LIMIT
    return min(int(opts.candidate_limit), MAX_CANDIDATE_LIMIT)


def _body_crop_window_within_cap(opts: SearchExecutionOptions) -> bool:
    return _result_window_within_cap(opts)


def _result_window_within_cap(opts: SearchExecutionOptions) -> bool:
    return opts.offset + opts.limit <= _effective_result_window_cap(opts)


def _body_crop_window_reason(opts: SearchExecutionOptions) -> str:
    return _result_window_reason(opts)


def _result_window_reason(opts: SearchExecutionOptions) -> str:
    return (
        f"Requested_window={opts.offset + opts.limit} exceeds "
        f"effective_candidate_cap={_effective_result_window_cap(opts)}; "
        "offset cannot enlarge the bounded candidate pool."
    )


def _body_crop_window_suggestion() -> str:
    return _result_window_suggestion()


def _result_window_suggestion() -> str:
    return (
        "Lower offset or limit, or raise candidate_limit within "
        f"the hard cap of {MAX_CANDIDATE_LIMIT}."
    )


def _add_body_crop_window_details(payload: dict[str, Any], opts: SearchExecutionOptions) -> None:
    _add_result_window_details(payload, opts)


def _add_result_window_details(payload: dict[str, Any], opts: SearchExecutionOptions) -> None:
    payload["requested_window"] = opts.offset + opts.limit
    payload["effective_candidate_cap"] = _effective_result_window_cap(opts)
    payload["result_window_within_cap"] = _result_window_within_cap(opts)


def _body_crop_window_block(opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    payload = _blocked(opts, capability, [_body_crop_window_reason(opts)])
    payload["suggestions"] = [_body_crop_window_suggestion()]
    _add_body_crop_window_details(payload, opts)
    return payload


def _body_crop_priority_case() -> str:
    cases = " ".join(
        f"WHEN '{region_type}' THEN {priority}"
        for region_type, priority in BODY_CROP_REGION_PRIORITY.items()
    )
    return f"CASE pr.region_type {cases} ELSE 0 END"


def _distinct_file_rows(scored: Sequence[tuple[float, dict[str, Any]]]) -> list[tuple[float, dict[str, Any]]]:
    selected: list[tuple[float, dict[str, Any]]] = []
    seen: set[int] = set()
    for item in scored:
        file_id = int(item[1].get("file_id") or -1)
        if file_id in seen:
            continue
        seen.add(file_id)
        selected.append(item)
    return selected


def _watermark_filter(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    if not _has_table(db, "watermark_annotations"):
        return _blocked(opts, capability, ["missing object: watermark_annotations"])
    where = ["1=1"]
    params: list[Any] = []
    _append_file_filters(where, params, opts, "f")
    if opts.min_score is not None:
        where.append("COALESCE(w.confidence, 0) >= ?")
        params.append(float(opts.min_score))
    if opts.max_score is not None:
        where.append("COALESCE(w.confidence, 0) <= ?")
        params.append(float(opts.max_score))
    candidate_count = db.fetch_one(
        f"""
        SELECT COUNT(*) AS candidate_count
        FROM watermark_annotations w
        JOIN files f ON f.file_id = w.file_id
        WHERE {" AND ".join(where)}
        """,
        params,
    )
    count = int(candidate_count["candidate_count"]) if candidate_count else 0
    if opts.estimate_only:
        return _estimated(opts, capability, candidate_count=count, method="read_only_watermark_filter_estimate")
    if _preflight_enabled(opts) and _candidate_count_threshold_exceeded(count, opts) and not opts.allow_large_search:
        return {
            **_large_search_block(opts, capability, count),
            "candidate_count": count,
            "candidate_count_estimate": count,
            "would_run": False,
            "would_exceed_threshold": True,
        }
    params.extend([opts.limit, opts.offset])
    rows = db.fetch_all(
        f"""
        SELECT w.*, f.path, f.root_name, f.relative_path, f.parent_folder, f.filename,
               f.width, f.height, f.missing
        FROM watermark_annotations w
        JOIN files f ON f.file_id = w.file_id
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(w.confidence, 0) DESC, w.file_id
        LIMIT ? OFFSET ?
        """,
        params,
    )
    results = [
        _result_payload(
            row,
            score=_coalesce_float(row, "confidence"),
            reason="Existing watermark annotation matched the requested threshold.",
            metadata={
                "tag": row.get("tag"),
                "status": row.get("status"),
                "source": row.get("source"),
                "confidence": row.get("confidence"),
                "bbox": _bbox(row, "bbox_x", "bbox_y", "bbox_w", "bbox_h"),
                "threshold": {"min_score": opts.min_score, "max_score": opts.max_score},
            },
        )
        for row in rows
    ]
    return _complete(opts, capability, results, scanned=len(rows), method="read_only_watermark_filter")


def _label_propagation_queue(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    if not opts.seed_tag:
        return {
            **_blocked(opts, capability, ["seed_tag is required for read-only label_propagation_queue execution"]),
            "status": "partially_available",
        }
    source = _global_embedding_source(db, opts)
    if source is None or not _has_table(db, "image_tags"):
        return _blocked(opts, capability, ["image_tags and a populated global image embedding table are required"])
    anchors = _tag_seed_files(db, opts.seed_tag, source, limit=5)
    if not anchors:
        return _blocked(opts, capability, [f"No seed files found for seed_tag={opts.seed_tag!r}"])
    anchor_ids = {int(row["file_id"]) for row in anchors}
    candidate_count = _embedding_candidate_count(db, opts, source, anchor_ids=anchor_ids)
    if opts.estimate_only:
        return _estimated(opts, capability, candidate_count=candidate_count, method="read_only_label_propagation_candidates_estimate")
    if _preflight_enabled(opts) and _candidate_count_threshold_exceeded(candidate_count, opts) and not opts.allow_large_search:
        return {
            **_large_search_block(opts, capability, candidate_count),
            "candidate_count": candidate_count,
            "candidate_count_estimate": candidate_count,
            "would_run": False,
            "would_exceed_threshold": True,
        }
    if opts.candidate_limit is None:
        return _blocked(opts, capability, ["candidate_limit is required for read-only label propagation candidate scans"])
    rows = _embedding_candidate_rows(db, opts, source, anchor_ids=anchor_ids)
    if opts.diversify_by_person:
        identity_error = _attach_authoritative_person_identity_evidence(db, rows)
        if identity_error is not None:
            return _blocked(opts, capability, [identity_error])
    anchor_vectors = []
    for row in anchors:
        try:
            anchor_vectors.append(normalize(decode_float32_vector(row["embedding"], int(row["embedding_dim"] or 0))))
        except ValueError:
            continue
    if not anchor_vectors:
        return _blocked(opts, capability, ["No usable seed embeddings found"])
    scored = []
    for row in rows:
        try:
            candidate = normalize(decode_float32_vector(row["embedding"], int(row["embedding_dim"] or 0)))
        except ValueError:
            continue
        score = max(cosine_similarity(anchor, candidate) for anchor in anchor_vectors)
        if opts.min_similarity is not None and score < float(opts.min_similarity):
            continue
        scored.append((score, row))
    _sort_scored(scored)
    selected = _window_scored(scored, opts)
    results = [
        _result_payload(
            row,
            score=score,
            reason="Read-only candidate for label propagation based on existing tag seeds and image embeddings; no label is written.",
            metadata={
                "seed_tag": opts.seed_tag,
                "seed_file_ids": [int(anchor["file_id"]) for anchor in anchors],
                "score_basis": "max_seed_embedding_cosine",
                "embedding_source": source["embedding_table"],
                "database_written": False,
                **_person_identity_metadata(row, opts),
            },
        )
        for score, row in selected
    ]
    payload = _complete(opts, capability, results, scanned=len(rows), method="read_only_label_propagation_candidates")
    _apply_person_diversification_outcome(payload, selected, opts)
    return payload


def _embedding_similarity(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any], source: dict[str, str]) -> dict[str, Any]:
    if opts.anchor_file_id is None and not opts.anchor_path:
        return _blocked(opts, capability, ["anchor_file_id or anchor_path is required for similarity execution"])
    anchor = _load_embedding_anchor(db, opts, source)
    if anchor is None:
        return _blocked(
            opts,
            capability,
            [source.get("anchor_missing_reason") or "Anchor embedding was not found in the selected embedding source"],
        )
    try:
        anchor_vec = _similarity_vector(anchor, opts)
    except ValueError as exc:
        return _blocked(opts, capability, [f"Anchor embedding is malformed: {exc}"])
    anchor_ids = {int(anchor["file_id"])}
    candidate_count = _embedding_candidate_count(db, opts, source, anchor_ids=anchor_ids)
    if opts.estimate_only:
        return _estimated(
            opts,
            capability,
            candidate_count=candidate_count,
            method=f"read_only_exact_cosine_{source['kind']}_estimate",
        )
    if _preflight_enabled(opts) and _candidate_count_threshold_exceeded(candidate_count, opts) and not opts.allow_large_search:
        return {
            **_large_search_block(opts, capability, candidate_count),
            "candidate_count": candidate_count,
            "candidate_count_estimate": candidate_count,
            "would_run": False,
            "would_exceed_threshold": True,
        }
    if opts.candidate_limit is None:
        return _blocked(opts, capability, ["candidate_limit is required for exact embedding similarity scans"])
    rows = _embedding_candidate_rows(db, opts, source, anchor_ids=anchor_ids)
    if opts.diversify_by_person:
        identity_error = _attach_authoritative_person_identity_evidence(db, rows)
        if identity_error is not None:
            return _blocked(opts, capability, [identity_error])
    scored = []
    warnings: list[str] = []
    for row in rows:
        try:
            candidate_vec = _similarity_vector(row, opts)
        except ValueError as exc:
            warnings.append(f"Skipped malformed embedding for file_id={row.get('file_id')}: {exc}")
            continue
        score = cosine_similarity(anchor_vec, candidate_vec)
        if opts.min_similarity is not None and score < float(opts.min_similarity):
            continue
        if opts.max_similarity is not None and score > float(opts.max_similarity):
            continue
        scored.append((score, row))
    _sort_scored(scored)
    selected = _window_scored(scored, opts)
    results = [
        _result_payload(
            row,
            score=score,
            reason="Exact cosine similarity over an existing embedding table.",
            metadata={
                "embedding_source": source["embedding_table"],
                "embedding_model": row.get("embedding_model"),
                "embedding_model_version": row.get("embedding_model_version"),
                "embedding_dim": row.get("embedding_dim"),
                "embedding_asset_id": row.get("embedding_asset_id"),
                "embedding_content_sha256": row.get("embedding_content_sha256"),
                "embedding_preprocessing_identity": row.get("embedding_preprocessing_identity"),
                "embedding_processor_config_identity": row.get("embedding_processor_config_identity"),
                "embedding_normalization_policy": row.get("embedding_normalization_policy"),
                "embedding_output_encoding": row.get("embedding_output_encoding"),
                **({"embedding_provenance": "legacy_unverified"} if opts.legacy_siglip2 else {}),
                "source_kind": source["kind"],
                **_region_metadata(row),
                **_person_identity_metadata(row, opts),
            },
        )
        for score, row in selected
    ]
    payload = _complete(opts, capability, results, scanned=len(rows), method=f"read_only_exact_cosine_{source['kind']}")
    payload["anchor"] = _result_payload(anchor, score=None, reason="Anchor embedding", metadata={"embedding_source": source["embedding_table"]})
    payload["warnings"] = warnings[:20]
    _apply_person_diversification_outcome(payload, selected, opts)
    return payload


def _similarity_vector(row: dict[str, Any], opts: SearchExecutionOptions):
    blob = row["embedding"]
    if opts.embedding_normalization_policy == SIGLIP2_L2_NORMALIZATION_POLICY and not valid_l2_siglip2_embedding(blob):
        raise ValueError("Standardized SigLIP2 receipt is not a finite unit vector")
    vector = decode_float32_vector(blob, int(row["embedding_dim"] or 0))
    if opts.legacy_siglip2 and not all(map(math.isfinite, vector)):
        raise ValueError("Historical SigLIP2 vector contains non-finite values")
    return normalize(vector)


def _global_embedding_source(
    db: ReadOnlySQLite, opts: SearchExecutionOptions | None = None
) -> dict[str, Any] | None:
    if opts is not None and _trusted_siglip2_policy_requested(opts):
        if not db.table_exists("siglip2_current_embedding_receipts"):
            return None
        return {
            "kind": "global_image",
            "embedding_table": "siglip2_current_embedding_receipts",
            "alias": "sr",
            "id_column": "file_id",
            "model_column": "model_identity",
            "version_column": "model_revision",
            "status_column": "",
            "file_id_expr": "sr.file_id",
            "join_sql": "JOIN files f ON f.file_id = sr.file_id",
            "extra_select": "NULL AS region_id, NULL AS region_type, NULL AS region_confidence",
            "trust_select": (
                "sr.asset_id AS embedding_asset_id, sr.content_sha256 AS embedding_content_sha256, "
                "sr.preprocessing_identity AS embedding_preprocessing_identity, "
                "sr.processor_config_identity AS embedding_processor_config_identity, "
                "sr.normalization_policy AS embedding_normalization_policy, "
                "sr.output_encoding AS embedding_output_encoding"
            ),
            "where_sql": (
                "sr.model_identity = ? AND sr.model_revision = ? "
                "AND sr.preprocessing_identity = ? AND sr.processor_config_identity = ? "
                "AND sr.normalization_policy = ? AND sr.embedding_dim = ? "
                "AND sr.output_encoding = ? AND length(sr.embedding) = ?"
            ),
            "where_params": (
                opts.embedding_model_identity,
                opts.embedding_model_revision,
                opts.embedding_preprocessing_identity,
                opts.embedding_processor_config_identity,
                opts.embedding_normalization_policy,
                SIGLIP2_WHOLE_IMAGE_DIMENSION,
                SIGLIP2_OUTPUT_ENCODING,
                SIGLIP2_WHOLE_IMAGE_DIMENSION * 4,
            ),
        }
    if opts is not None and opts.legacy_siglip2:
        if not db.table_exists("image_embeddings"):
            return None
        columns = {row["name"] for row in db.fetch_all("PRAGMA main.table_info(image_embeddings)")}
        if not {"file_id", "model", "status", "embedding", "embedding_dim"}.issubset(columns):
            return None
        kind_filter = ""
        if "model_kind" in columns:
            kind_filter = " AND (e.model_kind IS NULL OR LOWER(TRIM(e.model_kind)) IN ('full_image', 'siglip'))"
        return {
            "kind": "legacy_siglip2", "embedding_table": "image_embeddings", "alias": "e",
            "id_column": "file_id", "model_column": "model", "version_column": "",
            "status_column": "status", "file_id_expr": "e.file_id",
            "join_sql": "JOIN files f ON f.file_id = e.file_id",
            "extra_select": "NULL AS region_id, NULL AS region_type, NULL AS region_confidence",
            "where_sql": "e.model=? AND e.status='embedded' AND e.embedding_dim=? AND length(e.embedding)=?" + kind_filter,
            "where_params": (SIGLIP2_WHOLE_IMAGE_MODEL, SIGLIP2_WHOLE_IMAGE_DIMENSION, SIGLIP2_WHOLE_IMAGE_DIMENSION * 4),
        }
    if _has_populated_embedding(db, "file_visual_embeddings", "embedding", "status"):
        return {
            "kind": "global_image",
            "embedding_table": "file_visual_embeddings",
            "alias": "e",
            "id_column": "file_id",
            "model_column": "model_name",
            "version_column": "model_version",
            "status_column": "status",
            "file_id_expr": "e.file_id",
            "join_sql": "JOIN files f ON f.file_id = e.file_id",
            "extra_select": "NULL AS region_id, NULL AS region_type, NULL AS region_confidence",
            "trust_select": "NULL AS embedding_asset_id, NULL AS embedding_content_sha256, NULL AS embedding_preprocessing_identity, NULL AS embedding_processor_config_identity, NULL AS embedding_normalization_policy, NULL AS embedding_output_encoding",
        }
    if _has_populated_embedding(db, "image_embeddings", "embedding", "status"):
        return {
            "kind": "global_image",
            "embedding_table": "image_embeddings",
            "alias": "e",
            "id_column": "file_id",
            "model_column": "model",
            "version_column": "",
            "status_column": "status",
            "file_id_expr": "e.file_id",
            "join_sql": "JOIN files f ON f.file_id = e.file_id",
            "extra_select": "NULL AS region_id, NULL AS region_type, NULL AS region_confidence",
            "trust_select": "NULL AS embedding_asset_id, NULL AS embedding_content_sha256, NULL AS embedding_preprocessing_identity, NULL AS embedding_processor_config_identity, NULL AS embedding_normalization_policy, NULL AS embedding_output_encoding",
        }
    return None


def _trusted_siglip2_policy_requested(opts: SearchExecutionOptions) -> bool:
    values = (
        opts.embedding_model_identity,
        opts.embedding_model_revision,
        opts.embedding_preprocessing_identity,
        opts.embedding_processor_config_identity,
        opts.embedding_normalization_policy,
    )
    return any(value is not None for value in values)


def _load_embedding_anchor(db: ReadOnlySQLite, opts: SearchExecutionOptions, source: dict[str, str]) -> dict[str, Any] | None:
    alias = source["alias"]
    where = [f"{alias}.embedding IS NOT NULL"]
    if source.get("where_sql"):
        where.append(source["where_sql"])
    params: list[Any] = []
    if source.get("where_params"):
        params.extend(source["where_params"])
    if opts.anchor_file_id is not None:
        where.append("f.file_id = ?")
        params.append(int(opts.anchor_file_id))
    else:
        where.append("f.path = ?")
        params.append(opts.anchor_path)
    return db.fetch_one(_embedding_sql(source, where, limit_sql="LIMIT 1"), params)


def _embedding_candidate_rows(
    db: ReadOnlySQLite,
    opts: SearchExecutionOptions,
    source: dict[str, str],
    *,
    anchor_ids: set[int],
) -> list[dict[str, Any]]:
    where, params = _embedding_candidate_query(db, opts, source, anchor_ids=anchor_ids)
    params.append(opts.candidate_limit or opts.limit)
    return db.fetch_all(_embedding_sql(source, where, limit_sql="LIMIT ?"), params)


def _embedding_candidate_count(
    db: ReadOnlySQLite,
    opts: SearchExecutionOptions,
    source: dict[str, str],
    *,
    anchor_ids: set[int],
) -> int:
    where, params = _embedding_candidate_query(db, opts, source, anchor_ids=anchor_ids)
    row = db.fetch_one(
        f"""
        SELECT COUNT(*) AS candidate_count
        FROM {source["embedding_table"]} {source["alias"]}
        {source["join_sql"]}
        WHERE {" AND ".join(where)}
        """,
        params,
    )
    return int(row["candidate_count"]) if row else 0


def _embedding_candidate_query(
    db: ReadOnlySQLite,
    opts: SearchExecutionOptions,
    source: dict[str, str],
    *,
    anchor_ids: set[int],
) -> tuple[list[str], list[Any]]:
    alias = source["alias"]
    where = [f"{alias}.embedding IS NOT NULL"]
    if source.get("where_sql"):
        where.append(source["where_sql"])
    params: list[Any] = []
    if source.get("where_params"):
        params.extend(source["where_params"])
    if anchor_ids:
        placeholders = ",".join("?" for _ in anchor_ids)
        where.append(f"f.file_id NOT IN ({placeholders})")
        params.extend(sorted(anchor_ids))
    _append_file_filters(where, params, opts, "f")
    if opts.unassigned_only and _has_table(db, "file_identity_links"):
        where.append("NOT EXISTS (SELECT 1 FROM file_identity_links fil WHERE fil.file_id = f.file_id)")
    return where, params


def _embedding_sql(source: dict[str, str], where: Sequence[str], *, limit_sql: str) -> str:
    alias = source["alias"]
    model_version = (
        f"{alias}.{source['version_column']} AS embedding_model_version"
        if source.get("version_column")
        else "NULL AS embedding_model_version"
    )
    return f"""
        SELECT {source["file_id_expr"]} AS file_id, f.path, f.root_name, f.relative_path,
               f.parent_folder, f.filename, f.width, f.height, f.missing,
               {alias}.embedding, {alias}.embedding_dim,
               {alias}.{source["model_column"]} AS embedding_model,
               {model_version},
               {source.get("trust_select") or "NULL AS embedding_asset_id, NULL AS embedding_content_sha256, NULL AS embedding_preprocessing_identity, NULL AS embedding_processor_config_identity, NULL AS embedding_normalization_policy, NULL AS embedding_output_encoding"},
               {source["extra_select"]}
        FROM {source["embedding_table"]} {alias}
        {source["join_sql"]}
        WHERE {" AND ".join(where)}
        ORDER BY {source["file_id_expr"]}
        {limit_sql}
    """


def _image_region_bbox(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    where = ["ir.region_type IN ('person', 'full_person', 'body', 'body_crop', 'upper_body', 'torso')"]
    params: list[Any] = []
    _append_file_filters(where, params, opts, "f")
    candidate_count = db.fetch_one(
        f"""
        SELECT COUNT(*) AS candidate_count
        FROM image_regions ir
        JOIN files f ON f.file_id = ir.file_id
        WHERE {" AND ".join(where)}
        """,
        params,
    )
    count = int(candidate_count["candidate_count"]) if candidate_count else 0
    if opts.estimate_only:
        return _estimated(opts, capability, candidate_count=count, method="read_only_person_bbox_estimate")
    if _preflight_enabled(opts) and _candidate_count_threshold_exceeded(count, opts) and not opts.allow_large_search:
        return {
            **_large_search_block(opts, capability, count),
            "candidate_count": count,
            "candidate_count_estimate": count,
            "would_run": False,
            "would_exceed_threshold": True,
        }
    params.extend([opts.limit, opts.offset])
    rows = db.fetch_all(
        f"""
        SELECT ir.*, f.path, f.root_name, f.relative_path, f.parent_folder, f.filename,
               f.width, f.height, f.missing
        FROM image_regions ir
        JOIN files f ON f.file_id = ir.file_id
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(ir.confidence, 0) DESC, ir.file_id
        LIMIT ? OFFSET ?
        """,
        params,
    )
    results = [
        _result_payload(
            row,
            score=_coalesce_float(row, "confidence"),
            reason="Stored image_regions person/body bounding box is available.",
            metadata=_image_region_metadata(row),
        )
        for row in rows
    ]
    return _complete(opts, capability, results, scanned=len(rows), method="read_only_person_bbox")


def _pose_region_bbox(db: ReadOnlySQLite, opts: SearchExecutionOptions, capability: dict[str, Any]) -> dict[str, Any]:
    where = ["1=1"]
    params: list[Any] = []
    _append_file_filters(where, params, opts, "f")
    candidate_count = db.fetch_one(
        f"""
        SELECT COUNT(*) AS candidate_count
        FROM pose_derived_regions pr
        JOIN files f ON f.file_id = pr.file_id
        WHERE {" AND ".join(where)}
        """,
        params,
    )
    count = int(candidate_count["candidate_count"]) if candidate_count else 0
    if opts.estimate_only:
        return _estimated(opts, capability, candidate_count=count, method="read_only_pose_region_bbox_estimate")
    if _preflight_enabled(opts) and _candidate_count_threshold_exceeded(count, opts) and not opts.allow_large_search:
        return {
            **_large_search_block(opts, capability, count),
            "candidate_count": count,
            "candidate_count_estimate": count,
            "would_run": False,
            "would_exceed_threshold": True,
        }
    params.extend([opts.limit, opts.offset])
    rows = db.fetch_all(
        f"""
        SELECT pr.*, f.path, f.root_name, f.relative_path, f.parent_folder, f.filename,
               f.width, f.height, f.missing
        FROM pose_derived_regions pr
        JOIN files f ON f.file_id = pr.file_id
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(pr.anchor_confidence, 0) DESC, pr.file_id
        LIMIT ? OFFSET ?
        """,
        params,
    )
    results = [
        _result_payload(
            row,
            score=_coalesce_float(row, "anchor_confidence"),
            reason="Stored pose_derived_regions bounding box is available.",
            metadata=_region_metadata(row),
        )
        for row in rows
    ]
    return _complete(opts, capability, results, scanned=len(rows), method="read_only_pose_region_bbox")


def _tag_seed_files(db: ReadOnlySQLite, seed_tag: str, source: dict[str, str], *, limit: int) -> list[dict[str, Any]]:
    alias = source["alias"]
    params: list[Any] = [seed_tag, seed_tag, limit]
    return db.fetch_all(
        _embedding_sql(
            source,
            [
                f"{alias}.embedding IS NOT NULL",
                "f.file_id IN (SELECT file_id FROM image_tags WHERE tag_norm = ? OR tag = ?)",
            ],
            limit_sql="LIMIT ?",
        ),
        params,
    )


def _append_file_filters(where: list[str], params: list[Any], opts: SearchExecutionOptions, file_alias: str) -> None:
    if opts.root_ids:
        placeholders = ",".join("?" for _ in opts.database_root_names)
        where.append(f"{file_alias}.root_name IN ({placeholders})")
        params.extend(opts.database_root_names)
    if opts.path_filter:
        where.append(f"{file_alias}.relative_path LIKE ?")
        params.append(f"%{opts.path_filter}%")
    if opts.folder_filter:
        where.append(f"{file_alias}.parent_folder LIKE ?")
        params.append(f"%{opts.folder_filter}%")
    if opts.require_file_exists:
        where.append(f"{file_alias}.path IS NOT NULL")
        where.append(f"{file_alias}.path != ''")
        where.append(f"COALESCE({file_alias}.missing, 0) = 0")
    elif not opts.include_missing_files:
        where.append(f"COALESCE({file_alias}.missing, 0) = 0")
    _append_tag_filters(where, params, opts, file_alias)


def _append_tag_filters(where: list[str], params: list[Any], opts: SearchExecutionOptions, file_alias: str) -> None:
    terms = _tag_filter_terms(opts)
    include_all = terms["include_all"]
    include_any = terms["include_any"]
    exclude = terms["exclude"]
    for tag in include_all:
        where.append(
            f"""EXISTS (
                SELECT 1
                FROM image_tags it
                WHERE it.file_id = {file_alias}.file_id
                  AND LOWER(COALESCE(it.tag_norm, it.tag)) = ?
            )"""
        )
        params.append(tag)
    if include_any:
        placeholders = ",".join("?" for _ in include_any)
        where.append(
            f"""EXISTS (
                SELECT 1
                FROM image_tags it
                WHERE it.file_id = {file_alias}.file_id
                  AND LOWER(COALESCE(it.tag_norm, it.tag)) IN ({placeholders})
            )"""
        )
        params.extend(include_any)
    if exclude:
        placeholders = ",".join("?" for _ in exclude)
        where.append(
            f"""NOT EXISTS (
                SELECT 1
                FROM image_tags it
                WHERE it.file_id = {file_alias}.file_id
                  AND LOWER(COALESCE(it.tag_norm, it.tag)) IN ({placeholders})
            )"""
        )
        params.extend(exclude)


def _diversify(
    scored: Sequence[tuple[float, dict[str, Any]]],
    opts: SearchExecutionOptions,
    *,
    target_limit: int | None = None,
) -> list[tuple[float, dict[str, Any]]]:
    if not (opts.diversify_by_folder or opts.diversify_by_person):
        return list(scored)
    limit = target_limit or opts.limit
    if opts.diversify_by_person:
        return _diversify_by_authoritative_person(scored, limit=limit)

    selected: list[tuple[float, dict[str, Any]]] = []
    seen: set[tuple[Any, ...]] = set()
    for score, row in scored:
        group = ("folder", row.get("root_name"), row.get("parent_folder"))
        if group in seen:
            continue
        seen.add(group)
        selected.append((score, row))
        if len(selected) >= limit:
            return selected
    if len(selected) < limit:
        selected_ids = {int(row.get("file_id") or -1) for _, row in selected}
        for item in scored:
            file_id = int(item[1].get("file_id") or -1)
            if file_id not in selected_ids:
                selected.append(item)
            if len(selected) >= limit:
                break
    return selected


def _diversify_by_authoritative_person(
    scored: Sequence[tuple[float, dict[str, Any]]],
    *,
    limit: int,
) -> list[tuple[float, dict[str, Any]]]:
    selected: list[tuple[float, dict[str, Any]]] = []
    seen_identity_ids: set[int] = set()
    uncertain_selected = False
    for item in scored:
        identity_id = _assigned_person_identity_id(item[1])
        if identity_id is not None:
            if identity_id in seen_identity_ids:
                continue
            seen_identity_ids.add(identity_id)
        elif uncertain_selected:
            continue
        else:
            uncertain_selected = True
        selected.append(item)
        if len(selected) >= limit:
            break
    return selected


def _window_scored(
    scored: Sequence[tuple[float, dict[str, Any]]],
    opts: SearchExecutionOptions,
) -> list[tuple[float, dict[str, Any]]]:
    diversified = _diversify(scored, opts, target_limit=opts.offset + opts.limit)
    return diversified[opts.offset : opts.offset + opts.limit]


def _sort_scored(scored: list[tuple[float, dict[str, Any]]]) -> None:
    scored.sort(
        key=lambda item: (
            -float(item[0]),
            _stable_int(item[1].get("file_id")),
            _stable_int(item[1].get("region_id")),
            _stable_int(item[1].get("derived_region_id")),
        )
    )


def _stable_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 2**63 - 1


def _attach_authoritative_person_identity_evidence(
    db: ReadOnlySQLite,
    rows: Sequence[dict[str, Any]],
) -> str | None:
    file_ids = sorted({int(row["file_id"]) for row in rows if row.get("file_id") is not None})
    try:
        evidence = authoritative_person_evidence_for_files(db, file_ids)
    except Exception:
        return "Authoritative canonical person identity evidence could not be read safely."

    for row in rows:
        linked = evidence.get(int(row.get("file_id") or -1), {})
        row["_authoritative_person_identity_ids"] = tuple(sorted(linked))
        row["_authoritative_person_identity_labels"] = tuple(
            linked[identity_id] for identity_id in sorted(linked)
        )
    return None


def _authoritative_person_identity_ids(row: dict[str, Any]) -> tuple[int, ...]:
    values = row.get("_authoritative_person_identity_ids") or ()
    return tuple(int(value) for value in values)


def _assigned_person_identity_id(row: dict[str, Any]) -> int | None:
    identity_ids = _authoritative_person_identity_ids(row)
    return identity_ids[0] if len(identity_ids) == 1 else None


def _person_identity_status(row: dict[str, Any]) -> str:
    identity_count = len(_authoritative_person_identity_ids(row))
    if identity_count == 1:
        return "authoritative"
    if identity_count > 1:
        return "ambiguous"
    return "unassigned"


def _person_identity_metadata(row: dict[str, Any], opts: SearchExecutionOptions) -> dict[str, Any]:
    if not opts.diversify_by_person:
        return {}
    status = _person_identity_status(row)
    identity_ids = list(_authoritative_person_identity_ids(row)) if status == "authoritative" else []
    labels = list(row.get("_authoritative_person_identity_labels") or ()) if status == "authoritative" else []
    return {
        "person_identity_status": status,
        "person_identity_ids": identity_ids,
        "person_identity_labels": labels,
        "person_identity_candidate_count": len(_authoritative_person_identity_ids(row)),
        "person_identity_evidence": "authoritative_file_identity_link" if status == "authoritative" else status,
    }


def _apply_person_diversification_outcome(
    payload: dict[str, Any],
    selected: Sequence[tuple[float, dict[str, Any]]],
    opts: SearchExecutionOptions,
) -> None:
    if not opts.diversify_by_person:
        return
    unknown_count = sum(1 for _, row in selected if _person_identity_status(row) == "unassigned")
    ambiguous_count = sum(1 for _, row in selected if _person_identity_status(row) == "ambiguous")
    known_identity_ids = {
        identity_id
        for _, row in selected
        if (identity_id := _assigned_person_identity_id(row)) is not None
    }
    if ambiguous_count:
        diversification_status = "partial_ambiguous"
    elif unknown_count:
        diversification_status = "partial_unknown"
    else:
        diversification_status = "complete"
    payload["person_diversification_status"] = diversification_status
    payload["person_diversification_unknown_count"] = unknown_count
    payload["person_diversification_ambiguous_count"] = ambiguous_count
    payload["person_diversification_known_identity_count"] = len(known_identity_ids)
    if ambiguous_count or unknown_count:
        payload["status"] = "partially_available"
        if ambiguous_count:
            warning = (
                "At most one ambiguous file was retained; multiple authoritative person links exist for that file, "
                "so distinct-person behavior cannot be guaranteed for that result."
            )
        else:
            warning = (
                "At most one unassigned file was retained; distinct-person behavior cannot be guaranteed for that result."
            )
        payload.setdefault("warnings", []).append(warning)


def _has_table(db: ReadOnlySQLite, name: str) -> bool:
    return db.table_exists(name)


def _has_populated_embedding(db: ReadOnlySQLite, table: str, embedding_col: str, status_col: str) -> bool:
    if not db.table_exists(table):
        return False
    row = db.fetch_one(
        f"""
        SELECT 1 AS present
        FROM {quote_identifier(table)}
        WHERE {quote_identifier(embedding_col)} IS NOT NULL
          AND COALESCE({quote_identifier(status_col)}, 'ready') NOT IN ('read_error', 'error', 'failed', 'missing')
        LIMIT 1
        """
    )
    return row is not None


def _result_payload(row: dict[str, Any], *, score: float | None, reason: str, metadata: dict[str, Any]) -> dict[str, Any]:
    file_id = row.get("file_id")
    return {
        "file_id": int(file_id) if file_id is not None else None,
        "path": row.get("path"),
        "root_id": row.get("root_name"),
        "root_name": row.get("root_name"),
        "relative_path": row.get("relative_path"),
        "parent_folder": row.get("parent_folder"),
        "filename": row.get("filename"),
        "display_path": display_path(row.get("root_name"), row.get("relative_path"), row.get("path")),
        "width": row.get("width"),
        "height": row.get("height"),
        "missing": row.get("missing"),
        "score": score,
        "similarity": score,
        "reason": reason,
        "metadata": {key: value for key, value in metadata.items() if value is not None},
    }


def _complete(
    opts: SearchExecutionOptions,
    capability: dict[str, Any],
    results: list[dict[str, Any]],
    *,
    scanned: int,
    method: str,
) -> dict[str, Any]:
    payload = {
        "search_id": opts.search_id,
        "status": "ok",
        "capability_status": capability.get("status"),
        "method": method,
        "read_only": True,
        "database_written": False,
        "writes_to": [],
        "limit": opts.limit,
        "offset": opts.offset,
        "candidate_limit": opts.candidate_limit,
        "scanned": scanned,
        "returned": len(results),
        "would_run": True,
        "would_exceed_threshold": False,
        "parameters": _public_options(opts),
        "criteria": _search_criteria(opts),
        "results": results,
        "blocked_reasons": [],
        "warnings": [],
        "suggestions": [],
    }
    if opts.search_id in BOUNDED_RESULT_WINDOW_MODES:
        _add_result_window_details(payload, opts)
    return payload


def _blocked(opts: SearchExecutionOptions, capability: dict[str, Any] | None, reasons: Sequence[str]) -> dict[str, Any]:
    payload = {
        "search_id": opts.search_id,
        "status": "blocked",
        "capability_status": capability.get("status") if capability else "unknown",
        "method": None,
        "read_only": True,
        "database_written": False,
        "writes_to": [],
        "limit": opts.limit,
        "offset": opts.offset,
        "candidate_limit": opts.candidate_limit,
        "scanned": 0,
        "returned": 0,
        "would_run": False,
        "would_exceed_threshold": False,
        "parameters": _public_options(opts),
        "criteria": _search_criteria(opts),
        "results": [],
        "blocked_reasons": list(reasons),
        "warnings": [],
        "suggestions": [],
        "capability": capability,
    }
    if opts.search_id in BOUNDED_RESULT_WINDOW_MODES:
        _add_result_window_details(payload, opts)
    return payload


def _validation_block(
    opts: SearchExecutionOptions,
    capability: dict[str, Any] | None,
    errors: Sequence[dict[str, str]],
) -> dict[str, Any]:
    payload = _blocked(opts, capability, [error["message"] for error in errors])
    payload["validation_errors"] = [dict(error) for error in errors]
    if capability is not None and not capability.get("execution_supported"):
        payload["execution_state"] = capability.get("execution_state") or "not_implemented"
        payload["execution_reason"] = capability.get("execution_reason")
        payload["request_contract"] = capability.get("request_contract") or {}
    if opts.search_id in BOUNDED_RESULT_WINDOW_MODES:
        _add_result_window_details(payload, opts)
        if not payload["result_window_within_cap"]:
            payload["suggestions"] = [_result_window_suggestion()]
    return payload


def _public_options(opts: SearchExecutionOptions) -> dict[str, Any]:
    payload = asdict(opts)
    payload.pop("database_root_names", None)
    payload.pop("root_identity_map", None)
    payload["root_ids"] = list(opts.root_ids)
    return payload


def _apply_root_identity(result: dict[str, Any], opts: SearchExecutionOptions) -> None:
    root_map = dict(opts.root_identity_map)
    rows = list(result.get("results") or [])
    anchor = result.get("anchor")
    if isinstance(anchor, dict):
        rows.append(anchor)
    for row in rows:
        if not isinstance(row, dict):
            continue
        database_root_name = str(row.get("root_name") or "").strip() or None
        logical_root_id = root_map.get(database_root_name or "")
        row["database_root_name"] = database_root_name
        row["logical_root_id"] = logical_root_id
        row["root_id"] = logical_root_id


def _ensure_response_defaults(result: dict[str, Any]) -> dict[str, Any]:
    result.setdefault("warnings", [])
    result.setdefault("suggestions", [])
    result.setdefault("blocked_reasons", [])
    return result


def _body_metadata(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "person_instance_id": row.get("person_instance_id"),
        "candidate_id": row.get("candidate_id"),
        "bbox": _bbox(row, "person_box_x1", "person_box_y1", "person_box_x2", "person_box_y2"),
        "person_box_area_ratio": row.get("person_box_area_ratio"),
        "pose_label": row.get("pose_label"),
        "viewpoint_label": row.get("viewpoint_label"),
        "coverage_label": row.get("coverage_label"),
        "pose_usable": row.get("pose_usable"),
        "usable_for_full_person": row.get("usable_for_full_person"),
        "visible_body_coverage": row.get("visible_body_coverage"),
        "overall_confidence": row.get("overall_confidence"),
    }


def _image_region_metadata(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "region_id": row.get("region_id"),
        "region_type": row.get("region_type"),
        "region_index": row.get("region_index"),
        "detector_model": row.get("detector_model"),
        "confidence": row.get("confidence"),
        "bbox": _bbox(row, "bbox_x1", "bbox_y1", "bbox_x2", "bbox_y2"),
        "bbox_coordinate_type": row.get("bbox_coordinate_type"),
        "source_width": row.get("source_width"),
        "source_height": row.get("source_height"),
    }


def _region_metadata(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "region_id": row.get("region_id") or row.get("derived_region_id"),
        "region_type": row.get("region_type"),
        "region_confidence": row.get("region_confidence"),
        "bbox": _bbox(row, "x1", "y1", "x2", "y2") or _bbox(row, "bbox_x1", "bbox_y1", "bbox_x2", "bbox_y2"),
        "crop_width": row.get("crop_width"),
        "crop_height": row.get("crop_height"),
        "source_width": row.get("source_width"),
        "source_height": row.get("source_height"),
        "region_visible": row.get("region_visible"),
        "region_truncated": row.get("region_truncated"),
        "region_usable": row.get("region_usable"),
        "usable_for_embedding": row.get("usable_for_embedding"),
        "anchor_confidence": row.get("anchor_confidence"),
        "body_crop_area": row.get("body_crop_area"),
        "body_crop_region_priority": row.get("body_crop_region_priority"),
        "body_crop_score": row.get("body_crop_score"),
    }


def _coalesce_float(row: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = row.get(key)
        if value is not None:
            return float(value)
    return None


def _bbox(row: dict[str, Any], x1: str, y1: str, x2: str, y2: str) -> dict[str, Any] | None:
    values = [row.get(x1), row.get(y1), row.get(x2), row.get(y2)]
    if all(value is None for value in values):
        return None
    return {"x1": values[0], "y1": values[1], "x2": values[2], "y2": values[3]}


def _html_row(row: dict[str, Any]) -> str:
    return (
        "<tr>"
        f"<td>{_esc(row.get('score'))}</td>"
        f"<td><strong>{_esc(row.get('display_path'))}</strong><br><span class='muted'>{_esc(row.get('path'))}</span></td>"
        f"<td>{_esc(row.get('reason'))}</td>"
        f"<td><code>{_json(row.get('metadata'))}</code></td>"
        "</tr>"
    )


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def _json(value: Any) -> str:
    return html.escape(json.dumps(value or {}, ensure_ascii=True, sort_keys=True, default=str))
