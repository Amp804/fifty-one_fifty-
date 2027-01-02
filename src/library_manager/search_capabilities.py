from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.schema_catalog import quote_identifier
from library_manager.person_identity_evidence import (
    AUTHORITATIVE_PERSON_LINK_COMBINATIONS,
    PersonEvidenceAvailability,
    authoritative_person_evidence_availability,
)


STATUS_AVAILABLE = "available"
STATUS_PARTIAL = "partially_available"
STATUS_BLOCKED = "blocked"

COMMON_SEARCH_CRITERIA = (
    "root_id",
    "root_ids",
    "path_filter",
    "folder_filter",
    "include_tags",
    "include_all_tags",
    "include_any_tags",
    "exclude_tags",
    "estimate_only",
    "large_search_threshold",
    "allow_large_search",
)

COMMON_REQUEST_OPTIONS = (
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
    "estimate_only",
    "large_search_threshold",
    "allow_large_search",
    "export_manifest",
)

SEARCH_HARD_CAPS = {
    "limit": 100,
    "candidate_limit": 10_000,
    "large_search_threshold_default": 50_000,
}

BOUNDED_RESULT_WINDOW_CONTRACT = {
    "requested_window": "offset + limit",
    "effective_candidate_cap": "candidate_limit when supplied, otherwise hard_caps.candidate_limit",
    "impossible_window_behavior": "blocked before candidate scoring or result-row fetching",
    "estimate_only_behavior": "candidate sizing only; impossible windows report would_run=false",
}

BODY_CROP_RESULT_WINDOW_CONTRACT = dict(BOUNDED_RESULT_WINDOW_CONTRACT)

EXECUTION_MODES = (
    "global_image_similarity_search",
    "outfit_similarity_search",
    "setting_similarity_search",
    "body_framing_search",
    "person_bbox_search",
    "full_body_candidate_search",
    "body_crop_candidate_search",
    "watermark_filter",
    "label_propagation_queue",
)

EXECUTION_MODE_SET = frozenset(EXECUTION_MODES)

ESTIMATABLE_EXECUTION_MODES = frozenset(
    {
        "global_image_similarity_search",
        "outfit_similarity_search",
        "setting_similarity_search",
        "body_framing_search",
        "person_bbox_search",
        "full_body_candidate_search",
        "body_crop_candidate_search",
        "watermark_filter",
        "label_propagation_queue",
    }
)

SIMILARITY_EXECUTION_MODES = frozenset(
    {
        "global_image_similarity_search",
        "outfit_similarity_search",
        "setting_similarity_search",
    }
)

BOUNDED_RESULT_WINDOW_MODES = frozenset(
    {
        *SIMILARITY_EXECUTION_MODES,
        "body_crop_candidate_search",
        "label_propagation_queue",
    }
)

PERSON_DIVERSIFICATION_MODES = frozenset(
    {
        *SIMILARITY_EXECUTION_MODES,
        "body_crop_candidate_search",
        "label_propagation_queue",
    }
)

DEFERRED_EXECUTION_MODES = frozenset({"pose_similarity_search"})


@dataclass(frozen=True)
class ObjectRequirement:
    name: str
    columns: tuple[str, ...] = ()
    object_types: tuple[str, ...] = ("table", "view")
    min_rows: int | None = None


@dataclass(frozen=True)
class CapabilitySpec:
    id: str
    name: str
    category: str
    description: str
    requirements: tuple[tuple[ObjectRequirement, ...], ...]
    optional_fields: tuple[ObjectRequirement, ...] = ()
    required_indexes: tuple[str, ...] = ()
    read_only: bool = True
    writes_to: tuple[str, ...] = ()
    safety_notes: tuple[str, ...] = ()
    example_api_usage: str | None = None
    example_query: str | None = None
    recommended_next_data_run: str | None = None
    partial_if_optional_missing: bool = False


@dataclass(frozen=True)
class SchemaObject:
    name: str
    object_type: str
    columns: frozenset[str] = field(default_factory=frozenset)
    indexes: frozenset[str] = field(default_factory=frozenset)
    row_count: int | None = None


@dataclass(frozen=True)
class SchemaInventory:
    db_path: str
    query_only: bool
    objects: dict[str, SchemaObject]
    object_counts: dict[str, int]

    def get(self, name: str) -> SchemaObject | None:
        return self.objects.get(name)


def search_capability_registry(db: ReadOnlySQLite) -> dict[str, Any]:
    inventory = inspect_search_schema(db)
    person_evidence = authoritative_person_evidence_availability(db)
    capabilities = [evaluate_capability(spec, inventory, person_evidence) for spec in CAPABILITY_SPECS]
    by_status: dict[str, int] = {}
    by_category: dict[str, dict[str, int]] = {}
    by_execution_state: dict[str, int] = {}
    execution_modes = list(EXECUTION_MODES)
    for item in capabilities:
        status = item["status"]
        category = item["category"]
        execution_state = item["execution_state"]
        by_status[status] = by_status.get(status, 0) + 1
        by_category.setdefault(category, {})
        by_category[category][status] = by_category[category].get(status, 0) + 1
        by_execution_state[execution_state] = by_execution_state.get(execution_state, 0) + 1
    return {
        "db_path": inventory.db_path,
        "query_only": inventory.query_only,
        "request_contract": search_request_contract(),
        "schema": schema_snapshot(inventory),
        "registry_capability_count": len(capabilities),
        "execution_mode_count": len(EXECUTION_MODES),
        "execution_modes": execution_modes,
        "summary": {
            "capability_count": len(capabilities),
            "registry_capability_count": len(capabilities),
            "execution_mode_count": len(EXECUTION_MODES),
            "by_status": by_status,
            "by_category": by_category,
            "by_execution_state": by_execution_state,
        },
        "capabilities": capabilities,
    }


def get_search_capability(db: ReadOnlySQLite, search_id: str) -> dict[str, Any] | None:
    registry = search_capability_registry(db)
    for item in registry["capabilities"]:
        if item["id"] == search_id:
            return item
    return None


def inspect_search_schema(db: ReadOnlySQLite) -> SchemaInventory:
    object_rows = db.fetch_all(
        """
        SELECT type, name
        FROM sqlite_schema
        WHERE name NOT LIKE 'sqlite_%'
        ORDER BY type, name
        """
    )
    object_counts: dict[str, int] = {}
    object_types: dict[str, str] = {}
    for row in object_rows:
        object_type = str(row["type"])
        name = str(row["name"])
        object_counts[object_type] = object_counts.get(object_type, 0) + 1
        object_types[name] = object_type

    relevant = referenced_objects()
    objects: dict[str, SchemaObject] = {}
    for name in sorted(relevant):
        object_type = object_types.get(name)
        if object_type not in {"table", "view"}:
            continue
        columns = frozenset(str(row["name"]) for row in db.fetch_all(f"PRAGMA table_info({quote_identifier(name)})"))
        indexes = frozenset(
            str(row["name"])
            for row in db.fetch_all(f"PRAGMA index_list({quote_identifier(name)})")
            if row.get("name")
        )
        row_count = None
        if object_type == "table":
            try:
                row = db.fetch_one(f"SELECT COUNT(*) AS row_count FROM {quote_identifier(name)}")
                row_count = int(row["row_count"]) if row is not None else None
            except Exception:
                row_count = None
        objects[name] = SchemaObject(name=name, object_type=object_type, columns=columns, indexes=indexes, row_count=row_count)

    return SchemaInventory(
        db_path=str(db.db_path),
        query_only=db.is_query_only(),
        objects=objects,
        object_counts=object_counts,
    )


def evaluate_capability(
    spec: CapabilitySpec,
    inventory: SchemaInventory,
    person_evidence: PersonEvidenceAvailability | None = None,
) -> dict[str, Any]:
    alternatives = list(spec.requirements or ((),))
    evaluated = [_evaluate_requirements(group, inventory) for group in alternatives]
    best = min(evaluated, key=lambda item: (len(item["missing"]), -len(item["available_fields"])))
    optional = _evaluate_requirements(spec.optional_fields, inventory, check_row_counts=False)
    missing_indexes = [index for index in spec.required_indexes if not _index_exists(index, inventory)]

    missing_requirements = [*best["missing"], *[f"missing index: {index}" for index in missing_indexes]]
    optional_missing = optional["missing"]
    if missing_requirements:
        status = STATUS_BLOCKED
    elif optional_missing and spec.partial_if_optional_missing:
        status = STATUS_PARTIAL
    else:
        status = STATUS_AVAILABLE

    available_fields = _merge_available_fields(best["available_fields"], optional["available_fields"])
    required_columns = _requirements_to_column_map(best["requirements"])
    optional_fields = _requirements_to_column_map(spec.optional_fields)
    row_counts = {
        name: inventory.objects[name].row_count
        for name in sorted({req.name for req in (*best["requirements"], *spec.optional_fields)})
        if name in inventory.objects
    }
    return {
        "id": spec.id,
        "name": spec.name,
        "category": spec.category,
        "description": spec.description,
        "status": status,
        "execution_supported": spec.id in EXECUTION_MODE_SET,
        "execution_state": _execution_state(spec.id, status),
        "execution_reason": _execution_reason(spec, status),
        "required_tables": sorted({req.name for req in best["requirements"]}),
        "required_columns": required_columns,
        "required_indexes": list(spec.required_indexes),
        "optional_fields": optional_fields,
        "available_fields": available_fields,
        "missing_requirements": missing_requirements,
        "optional_missing": optional_missing,
        "row_counts": row_counts,
        "read_only": spec.read_only,
        "writes_to": list(spec.writes_to),
        "safety_notes": list(spec.safety_notes),
        "example_api_usage": spec.example_api_usage,
        "example_query": spec.example_query,
        "request_contract": capability_request_contract(spec, inventory, person_evidence),
        "recommended_next_data_run": spec.recommended_next_data_run if missing_requirements or status == STATUS_PARTIAL else None,
    }


def schema_snapshot(inventory: SchemaInventory) -> dict[str, Any]:
    return {
        "object_counts": inventory.object_counts,
        "inspected_object_count": len(inventory.objects),
        "objects": {
            name: {
                "type": obj.object_type,
                "columns": sorted(obj.columns),
                "indexes": sorted(obj.indexes),
                "row_count": obj.row_count,
            }
            for name, obj in sorted(inventory.objects.items())
        },
    }


def referenced_objects() -> set[str]:
    names: set[str] = set()
    for spec in CAPABILITY_SPECS:
        for group in spec.requirements:
            names.update(req.name for req in group)
        names.update(req.name for req in spec.optional_fields)
    return names


SIMILARITY_REQUEST_OPTIONS = (
    "anchor_file_id",
    "anchor_path",
    "candidate_limit",
    "min_similarity",
    "max_similarity",
    "require_file_exists",
    "include_missing_files",
    "diversify_by_folder",
    "diversify_by_person",
    "unassigned_only",
    "embedding_model_identity",
    "embedding_model_revision",
    "embedding_preprocessing_identity",
    "embedding_processor_config_identity",
    "embedding_normalization_policy",
    "legacy_siglip2",
)

BODY_REGION_REQUEST_OPTIONS = (
    "candidate_limit",
    "region_type",
    "region_types",
    "diversify_by_folder",
    "diversify_by_person",
    "exclude_truncated",
    "usable_for_embedding_only",
    "min_crop_width",
    "min_crop_height",
    "distinct_files",
)

QUALITY_REQUEST_OPTIONS = (
    "min_score",
    "max_score",
)

LABEL_QUEUE_REQUEST_OPTIONS = (
    "seed_tag",
    "candidate_limit",
    "min_similarity",
    "diversify_by_folder",
    "diversify_by_person",
    "unassigned_only",
)

COMMON_FILTER_REQUEST_OPTIONS = (
    "root_id",
    "root_ids",
    "path_filter",
    "folder_filter",
    "include_tags",
    "include_all_tags",
    "include_any_tags",
    "exclude_tags",
    "estimate_only",
    "large_search_threshold",
    "allow_large_search",
)

MODE_REQUEST_OPTIONS: dict[str, tuple[str, ...]] = {
    "global_image_similarity_search": SIMILARITY_REQUEST_OPTIONS,
    "outfit_similarity_search": SIMILARITY_REQUEST_OPTIONS,
    "setting_similarity_search": SIMILARITY_REQUEST_OPTIONS,
    "pose_similarity_search": (),
    "body_framing_search": QUALITY_REQUEST_OPTIONS,
    "person_bbox_search": (),
    "full_body_candidate_search": QUALITY_REQUEST_OPTIONS,
    "body_crop_candidate_search": BODY_REGION_REQUEST_OPTIONS,
    "watermark_filter": QUALITY_REQUEST_OPTIONS,
    "label_propagation_queue": LABEL_QUEUE_REQUEST_OPTIONS,
}


def search_request_contract() -> dict[str, Any]:
    return {
        "registry_capability_count": len(CAPABILITY_SPECS),
        "execution_mode_count": len(EXECUTION_MODES),
        "execution_modes": list(EXECUTION_MODES),
        "common_criteria": list(COMMON_FILTER_REQUEST_OPTIONS),
        "common_request_options": list(COMMON_REQUEST_OPTIONS),
        "hard_caps": dict(SEARCH_HARD_CAPS),
        "large_search_preflight": {
            "estimate_only_supported": True,
            "effective_default_large_search_threshold": SEARCH_HARD_CAPS["large_search_threshold_default"],
            "allow_large_search_is_explicit": True,
            "candidate_limit_is_separate": True,
        },
        "body_crop_result_window": dict(BODY_CROP_RESULT_WINDOW_CONTRACT),
        "bounded_result_window": dict(BOUNDED_RESULT_WINDOW_CONTRACT),
        "read_only": True,
        "database_written": False,
        "criteria_notes": [
            "Race, ethnicity, age, identity, NSFW, watermark, and style filters are metadata/path/tag/model-evidence only; no pixel inference is performed here.",
            "Use execution_modes and each mode's request_contract to discover callable search endpoints; the broader registry includes historical, deferred, and not-implemented capabilities.",
        ],
    }


def capability_request_contract(
    spec: CapabilitySpec,
    inventory: SchemaInventory | None = None,
    person_evidence: PersonEvidenceAvailability | None = None,
) -> dict[str, Any]:
    mode_options = tuple(dict.fromkeys((*COMMON_REQUEST_OPTIONS, *MODE_REQUEST_OPTIONS.get(spec.id, ()))))
    anchor_required = spec.id in SIMILARITY_EXECUTION_MODES
    execution_supported = spec.id in EXECUTION_MODE_SET
    contract = {
        "supported_criteria": list(COMMON_SEARCH_CRITERIA),
        "common_request_options": list(COMMON_REQUEST_OPTIONS),
        "mode_specific_options": list(MODE_REQUEST_OPTIONS.get(spec.id, ())),
        "request_options": list(mode_options),
        "required_request_options": ["seed_tag"] if spec.id == "label_propagation_queue" else [],
        "anchor_input": {
            "required": anchor_required,
            "one_of": ["anchor_file_id", "anchor_path"] if anchor_required else [],
        },
        "execution_supported": execution_supported,
        "can_estimate_without_scoring": spec.id in ESTIMATABLE_EXECUTION_MODES,
        "supports_offset": spec.id in EXECUTION_MODE_SET,
        "supports_large_search_preflight": spec.id in EXECUTION_MODE_SET,
        "requires_candidate_limit": spec.id in SIMILARITY_EXECUTION_MODES or spec.id == "label_propagation_queue",
        "hard_caps": dict(SEARCH_HARD_CAPS),
        "read_only": True,
    }
    if spec.id in BOUNDED_RESULT_WINDOW_MODES:
        contract["bounded_result_window"] = dict(BOUNDED_RESULT_WINDOW_CONTRACT)
    if spec.id == "body_crop_candidate_search":
        contract["body_crop_result_window"] = dict(BODY_CROP_RESULT_WINDOW_CONTRACT)
    if spec.id in PERSON_DIVERSIFICATION_MODES:
        contract["person_diversification"] = _person_diversification_contract(inventory, person_evidence)
    return contract


def _person_diversification_contract(
    inventory: SchemaInventory | None,
    person_evidence: PersonEvidenceAvailability | None,
) -> dict[str, Any]:
    required = {
        "identities": {"identity_id", "identity_type", "canonical_label"},
        "file_identity_links": {"file_id", "identity_id", "link_type", "source"},
    }
    missing: list[str] = []
    if inventory is not None:
        for name, columns in required.items():
            obj = inventory.get(name)
            if obj is None:
                missing.append(f"missing object: {name}")
                continue
            missing.extend(f"missing column: {name}.{column}" for column in sorted(columns - set(obj.columns)))
    if missing:
        availability = "unavailable"
        unavailable_reason = "Canonical person identity tables or required identity-link fields are unavailable in this profile."
    elif person_evidence is None:
        availability = "profile_evidence_dependent"
        unavailable_reason = None
    elif person_evidence.available:
        availability = "available"
        unavailable_reason = None
    else:
        availability = "unavailable"
        unavailable_reason = person_evidence.reason or "Authoritative canonical person identity evidence is unavailable."
    return {
        "supported": True,
        "availability": availability,
        "required_evidence": "Recognized authoritative file-to-canonical-person identity links already stored by the library.",
        "authoritative_combinations": [
            {"source": source, "link_type": link_type}
            for source, link_type in AUTHORITATIVE_PERSON_LINK_COMBINATIONS
        ],
        "authoritative_link_policy": (
            "Source and link_type are normalized with trim/lower and must exactly match a reviewed combination."
        ),
        "unknown_policy": (
            "At most one unassigned or ambiguous result may be returned, with partial status and a warning."
        ),
        "ambiguous_policy": (
            "A file with multiple qualifying canonical person identities is ambiguous and consumes no known-person slot."
        ),
        "unavailable_reason": unavailable_reason,
    }


def _execution_state(search_id: str, status: str) -> str:
    if search_id in DEFERRED_EXECUTION_MODES:
        return "deferred"
    if search_id in EXECUTION_MODE_SET:
        return "available" if status == STATUS_AVAILABLE else "profile_dependent"
    return "not_implemented"


def _execution_reason(spec: CapabilitySpec, status: str) -> str | None:
    if spec.id in DEFERRED_EXECUTION_MODES:
        return "Pose similarity is historically inventoried only; Track A has no persisted pose similarity source and does not schedule pose processing."
    if spec.id not in EXECUTION_MODE_SET:
        return "This registry capability is historical or informational only and has no Track A execution route."
    if status == STATUS_AVAILABLE:
        return None
    return spec.recommended_next_data_run or "Execution is profile-dependent and may be blocked by missing schema or data in the selected profile."


def _evaluate_requirements(
    requirements: Sequence[ObjectRequirement],
    inventory: SchemaInventory,
    *,
    check_row_counts: bool = True,
) -> dict[str, Any]:
    missing: list[str] = []
    available_fields: dict[str, list[str]] = {}
    for requirement in requirements:
        obj = inventory.get(requirement.name)
        if obj is None:
            missing.append(f"missing object: {requirement.name}")
            continue
        if obj.object_type not in requirement.object_types:
            missing.append(f"{requirement.name} has type {obj.object_type}, expected one of {list(requirement.object_types)}")
            continue
        present = sorted(column for column in requirement.columns if column in obj.columns)
        if present:
            available_fields[requirement.name] = present
        for column in requirement.columns:
            if column not in obj.columns:
                missing.append(f"missing column: {requirement.name}.{column}")
        if check_row_counts and requirement.min_rows is not None and obj.row_count is not None and obj.row_count < requirement.min_rows:
            missing.append(f"insufficient rows: {requirement.name} has {obj.row_count}, needs at least {requirement.min_rows}")
    return {"requirements": tuple(requirements), "missing": missing, "available_fields": available_fields}


def _merge_available_fields(left: dict[str, list[str]], right: dict[str, list[str]]) -> dict[str, list[str]]:
    merged: dict[str, set[str]] = {}
    for source in (left, right):
        for table, columns in source.items():
            merged.setdefault(table, set()).update(columns)
    return {table: sorted(columns) for table, columns in sorted(merged.items())}


def _requirements_to_column_map(requirements: Sequence[ObjectRequirement]) -> dict[str, list[str]]:
    out: dict[str, set[str]] = {}
    for requirement in requirements:
        out.setdefault(requirement.name, set()).update(requirement.columns)
    return {name: sorted(columns) for name, columns in sorted(out.items())}


def _index_exists(index_name: str, inventory: SchemaInventory) -> bool:
    return any(index_name in obj.indexes for obj in inventory.objects.values())


def req(name: str, *columns: str, min_rows: int | None = None) -> ObjectRequirement:
    return ObjectRequirement(name=name, columns=tuple(columns), min_rows=min_rows)


def cap(
    search_id: str,
    name: str,
    category: str,
    description: str,
    requirements: Sequence[ObjectRequirement] | Sequence[Sequence[ObjectRequirement]],
    *,
    optional_fields: Sequence[ObjectRequirement] = (),
    safety_notes: Sequence[str] = (),
    example_api_usage: str | None = None,
    example_query: str | None = None,
    recommended_next_data_run: str | None = None,
    partial_if_optional_missing: bool = False,
) -> CapabilitySpec:
    normalized: list[tuple[ObjectRequirement, ...]]
    if requirements and isinstance(next(iter(requirements)), ObjectRequirement):  # type: ignore[arg-type]
        normalized = [tuple(requirements)]  # type: ignore[list-item]
    else:
        normalized = [tuple(group) for group in requirements]  # type: ignore[assignment]
    return CapabilitySpec(
        id=search_id,
        name=name,
        category=category,
        description=description,
        requirements=tuple(normalized),
        optional_fields=tuple(optional_fields),
        safety_notes=tuple(safety_notes or DEFAULT_SAFETY_NOTES),
        example_api_usage=example_api_usage,
        example_query=example_query,
        recommended_next_data_run=recommended_next_data_run,
        partial_if_optional_missing=partial_if_optional_missing,
    )


DEFAULT_SAFETY_NOTES = (
    "Read-only inventory entry; no source media, metadata sidecars, captions, identity decisions, tags, or SQLite rows are modified.",
)


FACE_EMBEDDING = req("face_embeddings", "file_id", "model", "embedding", "embedding_dim", "status", min_rows=1)
FACE_QUALITY = req("face_embeddings", "primary_face_score", "primary_face_area_ratio", "face_count", "extra_face_count")
FILES_BASIC = req("files", "file_id", "path", "root_name", "relative_path", "parent_folder", "filename", min_rows=1)
FILES_TIMES = req("files", "first_seen", "last_seen", "last_changed")
FILES_FLAGS = req("files", "missing", "needs_metadata", "needs_face_embedding", "needs_image_embedding", "read_error", "face_status")
IDENTITIES = req("identities", "identity_id", "canonical_label", "home_root", "home_folder", "status")
IDENTITY_LINKS = req("file_identity_links", "file_id", "identity_id", "link_type", "source", "confidence")
FACE_MATCHES = req("face_identity_matches", "file_id", "identity_id", "similarity", "match_rank", "review_status")
IDENTITY_CENTROIDS = req("identity_centroids", "identity_id", "centroid", "embedding_dim", "source_face_count")
IMAGE_TAGS = req("image_tags", "file_id", "tag", "tag_norm", "tag_type", "source")
CANONICAL_TAGS = req("canonical_tags", "tag_id", "tag_norm", "tag_type", "status")
ALIASES = req("aliases", "alias_id", "alias_text")
CAPTIONS = req("caption_versions", "caption_text", "source")
ASSET_FAMILIES = req("asset_families", "asset_family_id", "family_type", "family_key", "representative_file_id")
ASSET_FAMILY_MEMBERS = req("asset_family_members", "asset_family_id", "file_id", "member_role")
DUP_FAMILIES = req("duplicate_families", "duplicate_family_id", "family_type", "preservation_policy")
DUP_FAMILY_MEMBERS = req("duplicate_family_members", "duplicate_family_id", "asset_id", "relationship_type")
PERCEPTUAL = req("perceptual_duplicate_candidates", "file_id_a", "file_id_b", "relationship_tier", "confidence")
PHASHES = req("perceptual_hashes", "file_id", "algorithm", "hash_hex", "status")
DATASETS = req("datasets", "dataset_id", "name", "purpose", "status")
DATASET_VERSIONS = req("dataset_versions", "dataset_version_id", "dataset_id", "manifest_path", "summary_path", "status")
DATASET_MEMBERS = req("dataset_memberships", "dataset_version_id", "rendition_id", "selection_reason", "inclusion_status")
FILE_VISUAL_EMBEDDINGS = req("file_visual_embeddings", "file_id", "target_type", "model_name", "embedding", "embedding_dim", "status")
IMAGE_EMBEDDINGS = req("image_embeddings", "file_id", "model", "embedding", "embedding_dim", "status")
SIGLIP2_CURRENT_RECEIPTS = req(
    "siglip2_current_embedding_receipts",
    "file_id",
    "asset_id",
    "content_sha256",
    "model_identity",
    "model_revision",
    "preprocessing_identity",
    "processor_config_identity",
    "normalization_policy",
    "output_encoding",
    "embedding",
    "embedding_dim",
)
REGION_EMBEDDINGS = req("region_embeddings", "region_id", "model_name", "embedding", "embedding_dim", "status")
IMAGE_REGIONS = req("image_regions", "region_id", "file_id", "region_type", "confidence", "bbox_x1", "bbox_y1", "bbox_x2", "bbox_y2")
PERSON_METRICS = req("pose_derived_person_metrics", "person_instance_id", "file_id", "person_box_x1", "person_box_y1", "person_box_x2", "person_box_y2", "usable_for_full_person")
POSE_LABELS = req("pose_derived_labels", "file_id", "person_instance_id", "posture_label", "orientation_label", "crop_label")
POSE_REGIONS = req("pose_derived_regions", "file_id", "region_type", "x1", "y1", "x2", "y2", "region_usable")
PERSON_POSE_RUNS = req("person_pose_file_runs", "file_id", "person_count", "status")
WATERMARKS = req("watermark_annotations", "file_id", "tag", "status", "confidence")
TAG_AUDIT_TABLES = (
    req("tag_audit_runs", "tag_audit_run_id", "run_key", "status"),
    req("tag_audit_candidates", "tag_audit_candidate_id", "tag_audit_run_id", "file_id", "status"),
    req("tag_audit_proposals", "tag_audit_proposal_id", "tag_audit_run_id", "file_id", "review_status"),
    req("tag_audit_evidence", "tag_audit_evidence_id", "tag_audit_run_id", "evidence_type"),
)


CAPABILITY_SPECS: tuple[CapabilitySpec, ...] = (
    cap("same_identity_search", "Same Identity Search", "face_embedding_searches", "Find nearest face embeddings for identity review.", (FACE_EMBEDDING, FILES_BASIC), optional_fields=(IDENTITY_LINKS, ASSET_FAMILY_MEMBERS), example_api_usage="POST /face-search/similar"),
    cap("compatible_face_search", "Compatible Face Search", "compatible_face_searches", "Find faces inside a configurable similarity band below likely same-identity matches.", (FACE_EMBEDDING, FILES_BASIC), optional_fields=(IDENTITY_LINKS, ASSET_FAMILY_MEMBERS), example_api_usage="POST /face-search/compatible"),
    cap("likely_same_person_search", "Likely Same Person Search", "face_embedding_searches", "Use high cosine similarity and identity evidence to review probable same-person faces.", (FACE_EMBEDDING, FILES_BASIC), optional_fields=(FACE_MATCHES, IDENTITY_LINKS), example_api_usage="POST /face-search/similar"),
    cap("identity_outlier_search", "Identity Outlier Search", "identity_quality_searches", "Find linked files whose face-match evidence is weak or contradictory.", (IDENTITIES, IDENTITY_LINKS, FACE_MATCHES), recommended_next_data_run="Populate face identity match evidence and reviewed identity links."),
    cap("folder_mixed_identity_search", "Folder Mixed Identity Search", "identity_quality_searches", "Find folders with evidence for multiple identities.", (FILES_BASIC, IDENTITY_LINKS), optional_fields=(FACE_MATCHES,)),
    cap("merge_candidate_search", "Merge Candidate Search", "identity_quality_searches", "Find identities with similar centroids or overlapping aliases.", (IDENTITIES, IDENTITY_CENTROIDS), optional_fields=(req("identity_aliases", "identity_id", "alias_text"),)),
    cap("split_candidate_search", "Split Candidate Search", "identity_quality_searches", "Find identities with internally inconsistent face or folder evidence.", (IDENTITIES, IDENTITY_LINKS, FACE_MATCHES), optional_fields=(IDENTITY_CENTROIDS,)),
    cap("unknown_cluster_search", "Unknown Cluster Search", "face_embedding_searches", "Group unassigned face embeddings for review without making identity claims.", (FACE_EMBEDDING, FILES_BASIC), optional_fields=(IDENTITY_LINKS,), recommended_next_data_run="Run a reviewed clustering/report job if persistent clusters are needed."),
    cap("promote_cluster_to_identity_candidates", "Promote Cluster To Identity Candidates", "identity_quality_searches", "Identify unassigned clusters that may deserve a new People record.", (FACE_EMBEDDING, FILES_BASIC), optional_fields=(IDENTITY_LINKS, IDENTITIES)),
    cap("face_anchor_dataset_picker", "Face Anchor Dataset Picker", "dataset_builder_searches", "Pick strong face anchors using embedding and face quality metadata.", (FACE_EMBEDDING, FILES_BASIC, FACE_QUALITY), optional_fields=(IDENTITY_LINKS,)),
    cap("face_diversity_picker", "Face Diversity Picker", "dataset_builder_searches", "Select visually varied faces while preserving identity evidence.", (FACE_EMBEDDING, FILES_BASIC), optional_fields=(IDENTITY_LINKS,)),
    cap("bad_face_anchor_finder", "Bad Face Anchor Finder", "identity_quality_searches", "Find weak anchors using face count, area, score, and processing status.", (FILES_BASIC, FACE_QUALITY)),
    cap("root_search", "Root Search", "root_path_folder_searches", "Search SQLite-observed logical roots.", (req("roots", "root_name", "path", "role", "enabled"),), example_api_usage="GET /roots"),
    cap("folder_search", "Folder Search", "root_path_folder_searches", "Search by root, parent folder, top folder, and relative path.", (FILES_BASIC, req("files", "top_folder"))),
    cap("source_bucket_search", "Source Bucket Search", "root_path_folder_searches", "Find files by source bucket role, phase, priority, or root.", (FILES_BASIC, req("files", "role", "phase", "priority"))),
    cap("configured_vs_sqlite_root_search", "Configured Vs SQLite Root Search", "root_path_folder_searches", "Compare configured local roots with roots observed in SQLite.", (req("roots", "root_name", "path", "enabled"),), optional_fields=(req("logical_roots", "root_id", "current_path", "enabled"),), example_api_usage="GET /roots"),
    cap("missing_root_search", "Missing Root Search", "root_path_folder_searches", "Find roots or files whose configured/source root is missing or unavailable.", (req("roots", "root_name", "path", "enabled"), FILES_BASIC, req("files", "missing"))),
    cap("new_since_last_scan", "New Since Last Scan", "root_path_folder_searches", "Find files whose first-seen timestamp is newer than a scan checkpoint.", (FILES_BASIC, FILES_TIMES), optional_fields=(req("scan_runs", "started_at", "status"),)),
    cap("stale_since_last_scan", "Stale Since Last Scan", "root_path_folder_searches", "Find files not seen or changed since the last scan window.", (FILES_BASIC, FILES_TIMES), optional_fields=(req("scan_runs", "started_at", "status"),)),
    cap("folder_role_search", "Folder Role Search", "root_path_folder_searches", "Search folder/container role assignments.", ((req("path_role_rules", "root_name", "path_prefix", "container_role"),), (req("file_container_roles", "file_id", "container_role", "project_name"),))),
    cap("raw_incoming_review_queue", "Raw Incoming Review Queue", "root_path_folder_searches", "Find raw/incoming files by phase, root, or role.", (FILES_BASIC, req("files", "role", "phase", "priority"))),
    cap("curated_people_review_queue", "Curated People Review Queue", "root_path_folder_searches", "Find curated People review candidates by folder role and identity evidence.", (FILES_BASIC, req("files", "role", "phase"), IDENTITY_LINKS)),
    cap("identity_registry_review_queue", "Identity Registry Review Queue", "root_path_folder_searches", "Find identity-registry roots and folders ready for review.", (FILES_BASIC, req("files", "role", "phase"), IDENTITIES)),
    cap("tag_search", "Tag Search", "metadata_tag_searches", "Search normalized image and canonical tags.", (IMAGE_TAGS,), optional_fields=(CANONICAL_TAGS,), example_query="SELECT file_id, tag_norm FROM image_tags WHERE tag_norm = ?"),
    cap("missing_tag_search", "Missing Tag Search", "metadata_tag_searches", "Find files that lack normalized tags or need tag normalization.", (FILES_BASIC, req("files", "needs_tag_normalization")), optional_fields=(IMAGE_TAGS,)),
    cap("conflicting_tag_search", "Conflicting Tag Search", "metadata_tag_searches", "Find contradictory tag assertions or normalized tags.", (IMAGE_TAGS,), optional_fields=(CANONICAL_TAGS, req("tag_assertions", "asset_id", "tag_id", "confidence", "status"))),
    cap("tag_gap_candidates", "Tag Gap Candidates", "tag_gap_audit_searches", "Find metadata-only tag gap candidates without applying tag changes.", (FILES_BASIC,), optional_fields=(IMAGE_TAGS, ALIASES, CAPTIONS), example_api_usage="tools/run_tag_gap_audit.py --dry-run"),
    cap("folder_tag_inheritance_candidates", "Folder Tag Inheritance Candidates", "metadata_tag_searches", "Find folders whose names suggest pending tag proposals.", (FILES_BASIC,), optional_fields=(IMAGE_TAGS,)),
    cap("windows_tag_search", "Windows Tag Search", "metadata_tag_searches", "Search observed Windows/EXIF-style metadata observations when present.", (req("metadata_observations", "observation_type", "raw_value", "observed_at"),), recommended_next_data_run="Capture original metadata observations if this table is absent."),
    cap("caption_keyword_search", "Caption Keyword Search", "metadata_tag_searches", "Search caption text observations without rewriting captions.", (CAPTIONS,), safety_notes=("Read-only caption text search; no caption files or caption rows are modified.",)),
    cap("filename_keyword_search", "Filename Keyword Search", "metadata_tag_searches", "Search filename and stem metadata.", (FILES_BASIC, req("files", "stem", "extension"))),
    cap("path_keyword_search", "Path Keyword Search", "metadata_tag_searches", "Search root-relative paths and folders.", (FILES_BASIC,)),
    cap("metadata_based_race_ethnicity_search", "Metadata Based Race/Ethnicity Search", "metadata_tag_searches", "Search only explicit metadata tokens; never infer race or ethnicity from pixels.", (FILES_BASIC,), optional_fields=(IMAGE_TAGS, ALIASES, CAPTIONS), safety_notes=("Metadata-only search; no pixel-based race or ethnicity inference is performed.",)),
    cap("body_type_metadata_search", "Body Type Metadata Search", "metadata_tag_searches", "Search body-type words only when they already exist in tags, paths, aliases, or captions.", (FILES_BASIC,), optional_fields=(IMAGE_TAGS, ALIASES, CAPTIONS), safety_notes=("Metadata-only search; no body-shape inference from pixels is performed.",)),
    cap("nsfw_metadata_search", "NSFW Metadata Search", "metadata_tag_searches", "Search NSFW labels only from existing metadata.", (FILES_BASIC,), optional_fields=(IMAGE_TAGS, CAPTIONS), safety_notes=("Metadata-only search; no nudity classifier is run.",)),
    cap("training_set_tag_filter", "Training Set Tag Filter", "metadata_tag_searches", "Filter training candidates by existing tags and dataset metadata.", (IMAGE_TAGS,), optional_fields=(DATASETS, DATASET_VERSIONS, DATASET_MEMBERS)),
    cap("tag_audit_proposal_search", "Tag Audit Proposal Search", "tag_gap_audit_searches", "Search persisted Tag Gap Auditor runs, candidates, proposals, and evidence.", TAG_AUDIT_TABLES, example_api_usage="GET /tag-audit/runs", recommended_next_data_run="Run tools/setup_tag_audit_tables.py --apply on a reviewed non-production or approved database before searching persisted audit rows."),
    cap("exact_duplicate_search", "Exact Duplicate Search", "duplicate_cleanup_searches", "Search exact-copy duplicate families.", ((ASSET_FAMILIES, ASSET_FAMILY_MEMBERS), (DUP_FAMILIES, DUP_FAMILY_MEMBERS)), example_api_usage="GET /duplicates/exact-families"),
    cap("near_duplicate_search", "Near Duplicate Search", "duplicate_cleanup_searches", "Search perceptual duplicate candidates.", (PERCEPTUAL,), optional_fields=(PHASHES,), example_api_usage="GET /duplicates/perceptual-candidates"),
    cap("same_image_different_crop_search", "Same Image Different Crop Search", "duplicate_cleanup_searches", "Find crop/resize variants when duplicate-family relationship types exist.", ((DUP_FAMILIES, DUP_FAMILY_MEMBERS), (ASSET_FAMILIES, ASSET_FAMILY_MEMBERS))),
    cap("same_shoot_search", "Same Shoot Search", "duplicate_cleanup_searches", "Search same-shoot candidates by folder, timestamp, and path metadata.", (FILES_BASIC, req("files", "ig_timestamp_ms", "first_seen"))),
    cap("repost_search", "Repost Search", "duplicate_cleanup_searches", "Find likely reposts through exact/perceptual duplicate evidence.", ((ASSET_FAMILIES, ASSET_FAMILY_MEMBERS), (PERCEPTUAL,))),
    cap("low_resolution_search", "Low Resolution Search", "duplicate_cleanup_searches", "Find low-resolution files from width, height, and pixel counts.", (FILES_BASIC, req("files", "width", "height", "image_pixels"))),
    cap("bad_decode_search", "Bad Decode Search", "duplicate_cleanup_searches", "Find files with read/decode errors.", (FILES_BASIC, req("files", "read_error", "face_status")), example_api_usage="GET /processing/decode-failures"),
    cap("corrupt_file_search", "Corrupt File Search", "duplicate_cleanup_searches", "Find corrupt or unreadable files from stored read errors.", (FILES_BASIC, req("files", "read_error"))),
    cap("orphan_record_search", "Orphan Record Search", "duplicate_cleanup_searches", "Find records marked missing or disconnected from expected root/path metadata.", (FILES_BASIC, req("files", "missing"))),
    cap("missing_file_search", "Missing File Search", "duplicate_cleanup_searches", "Find records marked missing by the scanner.", (FILES_BASIC, req("files", "missing"))),
    cap("duplicate_identity_folder_search", "Duplicate Identity Folder Search", "duplicate_cleanup_searches", "Find duplicate identity evidence across folders.", (FILES_BASIC, IDENTITY_LINKS), optional_fields=(ASSET_FAMILY_MEMBERS,)),
    cap("best_identity_anchors", "Best Identity Anchors", "dataset_builder_searches", "Pick high-quality identity anchors.", (FACE_EMBEDDING, FACE_QUALITY, IDENTITY_LINKS)),
    cap("best_face_closeups", "Best Face Closeups", "dataset_builder_searches", "Pick close, high-confidence face crops from existing face metadata.", (FACE_EMBEDDING, FACE_QUALITY)),
    cap("best_body_images", "Best Body Images", "dataset_builder_searches", "Pick body images from existing person/body metrics.", ((PERSON_METRICS,), (PERSON_POSE_RUNS,)), partial_if_optional_missing=True, optional_fields=(POSE_REGIONS,), recommended_next_data_run="Run body/pose derived metrics before relying on body-image ranking."),
    cap("balanced_lora_set", "Balanced LoRA Set", "dataset_builder_searches", "Use dataset registry and identity/tag evidence to build balanced LoRA candidates.", (DATASETS, DATASET_VERSIONS, DATASET_MEMBERS), optional_fields=(IDENTITY_LINKS, IMAGE_TAGS)),
    cap("high_quality_no_watermark_set", "High Quality No Watermark Set", "dataset_builder_searches", "Find high-quality candidates with reviewed no-watermark evidence.", (FILES_BASIC, WATERMARKS), optional_fields=(FACE_QUALITY,), recommended_next_data_run="Run or import watermark annotations before filtering no-watermark sets."),
    cap("face_variety_set", "Face Variety Set", "dataset_builder_searches", "Build face-varied candidate sets from face embeddings.", (FACE_EMBEDDING, FILES_BASIC)),
    cap("pose_variety_set", "Pose Variety Set", "dataset_builder_searches", "Build pose-varied sets from derived pose labels.", (POSE_LABELS,), recommended_next_data_run="Run pose label derivation before selecting pose variety."),
    cap("outfit_variety_set", "Outfit Variety Set", "dataset_builder_searches", "Use region embeddings/body regions as future outfit variety evidence.", (REGION_EMBEDDINGS, IMAGE_REGIONS), recommended_next_data_run="Generate reviewed outfit/body-region embeddings before using this search."),
    cap("safe_preview_set", "Safe Preview Set", "dataset_builder_searches", "Build preview candidates from existing metadata and decode status.", (FILES_BASIC, FILES_FLAGS), optional_fields=(IMAGE_TAGS,)),
    cap("nsfw_separate_dataset_candidates", "NSFW Separate Dataset Candidates", "dataset_builder_searches", "Separate NSFW candidates only when existing metadata says so.", (IMAGE_TAGS,), optional_fields=(CAPTIONS,), safety_notes=("Metadata-only NSFW separation; no nudity classifier is run.")),
    cap("bad_training_image_candidates", "Bad Training Image Candidates", "dataset_builder_searches", "Find likely poor training images from decode, resolution, and existing quality flags.", (FILES_BASIC, FILES_FLAGS, req("files", "width", "height"))),
    cap("blur_score_filter", "Blur Score Filter", "quality_score_searches", "Filter by precomputed blur scores.", (req("image_quality_scores", "file_id", "blur_score"),), recommended_next_data_run="Run a reviewed blur-score data job that stores scores in SQLite before enabling this filter."),
    cap("face_sharpness_filter", "Face Sharpness Filter", "quality_score_searches", "Filter by precomputed face sharpness scores.", (req("face_quality_scores", "file_id", "face_sharpness_score"),), recommended_next_data_run="Run a reviewed face-sharpness scoring job before enabling this filter."),
    cap("face_size_filter", "Face Size Filter", "quality_score_searches", "Filter by stored primary face area ratio and face count.", (FACE_QUALITY,)),
    cap("watermark_filter", "Watermark Filter", "quality_score_searches", "Filter by reviewed watermark annotations.", (WATERMARKS,), recommended_next_data_run="Run or import watermark annotations before enabling this filter."),
    cap("text_overlay_filter", "Text Overlay Filter", "quality_score_searches", "Filter by precomputed text-overlay/OCR flags.", (req("image_quality_scores", "file_id", "text_overlay_score"),), recommended_next_data_run="Run a reviewed text-overlay/OCR data job before enabling this filter."),
    cap("nudity_score_filter", "Nudity Score Filter", "quality_score_searches", "Filter by precomputed nudity scores.", (req("image_quality_scores", "file_id", "nudity_score"),), recommended_next_data_run="Run an explicit reviewed nudity scoring job before enabling this filter."),
    cap("beauty_filter_score_filter", "Beauty Filter Score Filter", "quality_score_searches", "Filter by precomputed beauty/filter scores.", (req("image_quality_scores", "file_id", "beauty_filter_score"),), recommended_next_data_run="Run a reviewed beauty/filter scoring job before enabling this filter."),
    cap("compression_artifact_filter", "Compression Artifact Filter", "quality_score_searches", "Filter by precomputed compression artifact scores.", (req("image_quality_scores", "file_id", "compression_artifact_score"),), recommended_next_data_run="Run a reviewed artifact scoring job before enabling this filter."),
    cap("global_image_similarity_search", "Global Image Similarity Search", "global_image_embedding_searches", "Search global image embeddings using exact cosine when embeddings exist.", ((FILE_VISUAL_EMBEDDINGS,), (IMAGE_EMBEDDINGS,), (SIGLIP2_CURRENT_RECEIPTS,)), recommended_next_data_run="Generate global image embeddings if no compatible trusted or legacy global image source is available."),
    cap("outfit_similarity_search", "Outfit Similarity Search", "global_image_embedding_searches", "Search outfit/body-region embeddings when region embeddings exist.", (REGION_EMBEDDINGS, IMAGE_REGIONS), recommended_next_data_run="Generate outfit/body-region crops and embeddings before enabling this search."),
    cap("setting_similarity_search", "Setting Similarity Search", "global_image_embedding_searches", "Search scene/setting similarity from global image embeddings.", ((FILE_VISUAL_EMBEDDINGS,), (IMAGE_EMBEDDINGS,), (SIGLIP2_CURRENT_RECEIPTS,))),
    cap("pose_similarity_search", "Pose Similarity Search", "body_pose_crop_searches", "Search pose similarity from derived pose labels/metrics.", (POSE_LABELS,), optional_fields=(PERSON_METRICS,), recommended_next_data_run="Run pose derivation before enabling pose similarity."),
    cap("body_framing_search", "Body Framing Search", "body_pose_crop_searches", "Search body framing and visible region labels.", (PERSON_METRICS,), optional_fields=(POSE_LABELS,), recommended_next_data_run="Run body/pose derived metrics before enabling body framing search."),
    cap("person_bbox_search", "Person BBox Search", "body_pose_crop_searches", "Search detected person bounding boxes.", ((IMAGE_REGIONS,), (POSE_REGIONS,)), recommended_next_data_run="Run person/body region detection before enabling bbox search."),
    cap("full_body_candidate_search", "Full Body Candidate Search", "body_pose_crop_searches", "Find full-body candidates from derived person metrics.", (PERSON_METRICS,), recommended_next_data_run="Run pose/person metrics before enabling full-body candidate search."),
    cap("body_crop_candidate_search", "Body Crop Candidate Search", "body_pose_crop_searches", "Find usable body crop regions.", (POSE_REGIONS,), recommended_next_data_run="Run derived body crop generation before enabling body crop candidate search."),
    cap("label_propagation_queue", "Label Propagation Queue", "label_propagation_searches", "Build read-only queues for propagating labels from existing assertions and embeddings.", ((IMAGE_TAGS, IMAGE_EMBEDDINGS), (IDENTITY_LINKS, FACE_EMBEDDING), (req("person_label_assertions", "file_id", "label_type", "label_value"),)), safety_notes=("Read-only queue inventory; no labels are propagated or written by this capability.",)),
)
