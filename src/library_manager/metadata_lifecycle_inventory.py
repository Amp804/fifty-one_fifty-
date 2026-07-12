from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .db.readonly import ReadOnlySQLite
from .db.schema_catalog import describe_object, find_columns, schema_summary

DEFAULT_REPORT_BASENAME = "metadata_lifecycle_inventory"
DEFAULT_REPO_SCAN_DIRS = ("src", "tools", "tests", "docs")
IG_FOLDER_INDEX_ENV_VAR = "LIBRARY_MANAGER_IG_FOLDER_INDEX"


@dataclass(frozen=True)
class InventoryOptions:
    db_path: Path
    output_root: Path
    repo_root: Path
    ig_folder_index_path: Path | None = None
    report_basename: str = DEFAULT_REPORT_BASENAME


@dataclass(frozen=True)
class InventoryReportPaths:
    json_path: Path
    markdown_path: Path

    def to_dict(self) -> dict[str, str]:
        return {"json": str(self.json_path), "markdown": str(self.markdown_path)}


RELEVANT_OBJECTS = (
    "roots",
    "files",
    "aliases",
    "scan_runs",
    "tombstones",
    "asset_hashes",
    "perceptual_hashes",
    "asset_families",
    "asset_family_members",
    "perceptual_duplicate_candidates",
    "identities",
    "identity_aliases",
    "identity_centroids",
    "file_identity_links",
    "face_identity_matches",
    "candidate_identity_evidence",
    "identity_profile_tags",
    "image_tags",
    "path_role_rules",
    "file_container_roles",
    "watermark_annotations",
    "label_runs",
    "label_sources",
    "label_type_registry",
    "pose_label_policies",
    "person_label_assertions",
    "v_person_label_overrides_core_wide",
    "v_person_label_history",
    "v_person_labels_resolved",
    "v_search_files",
    "v_search_file_identities",
    "v_search_people",
    "v_search_identities",
    "v_search_processing_gaps",
    "v_search_identity_region_inventory",
)

MISSING_LIFECYCLE_OBJECTS = (
    "assets",
    "asset_versions",
    "asset_locations",
    "asset_location_events",
    "root_locations",
    "relocation_operations",
    "relocation_conflicts",
    "metadata_observations",
    "metadata_fingerprints",
    "canonical_tags",
    "tag_aliases",
    "tag_assertions",
    "tag_normalization_batches",
    "identity_exclusions",
    "folder_person_priors",
    "identity_merge_history",
    "identity_split_history",
    "source_events",
    "datasets",
    "dataset_versions",
    "dataset_memberships",
    "dataset_renditions",
    "caption_versions",
    "dataset_archives",
    "training_runs",
)


def collect_inventory(
    db: ReadOnlySQLite,
    *,
    repo_root: str | Path,
    ig_folder_index_path: str | Path | None = None,
) -> dict[str, Any]:
    repo_root_path = Path(repo_root)
    ig_index_path = Path(ig_folder_index_path) if ig_folder_index_path else None
    schema = schema_summary(db)
    objects = {name: _snapshot_object(db, name) for name in RELEVANT_OBJECTS}
    image_tag_provenance = _image_tag_provenance_summary(db, objects)
    identity_link_provenance = _identity_link_provenance_summary(db, objects)
    hash_coverage = _hash_coverage(db, objects)
    inventory = {
        "inventory_type": "metadata_lifecycle_inventory",
        "generated_at": _utc_now(),
        "database": {
            "db_path": str(db.db_path),
            "query_only": db.is_query_only(),
            "schema_counts": schema["counts"],
        },
        "objects": objects,
        "metadata_source_map": _metadata_source_map(objects),
        "tag_storage_map": _tag_storage_map(objects),
        "source_identifier_map": _source_identifier_map(objects),
        "image_tag_provenance": image_tag_provenance,
        "identity_link_provenance": identity_link_provenance,
        "hash_coverage": hash_coverage,
        "relocation_readiness": _relocation_readiness(objects, db, hash_coverage),
        "lifecycle_state_report": _lifecycle_state_report(objects),
        "lifecycle_gap_report": _lifecycle_gap_report(objects),
        "folder_manifest_draft": _folder_manifest_draft(),
        "draft_sqlite_table_options": _draft_sqlite_table_options(objects),
        "code_path_dependencies": _code_path_dependencies(repo_root_path),
        "ig_folder_index": _ig_folder_index_summary(ig_index_path),
        "sqlite_schema_hits": _sqlite_schema_hits(db),
    }
    return inventory


def write_inventory_reports(inventory: dict[str, Any], output_root: str | Path, *, report_basename: str = DEFAULT_REPORT_BASENAME) -> InventoryReportPaths:
    output_dir = Path(output_root)
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / f"{report_basename}.json"
    markdown_path = output_dir / f"{report_basename}.md"
    json_path.write_text(json.dumps(inventory, indent=2, sort_keys=True, ensure_ascii=True, default=str) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(inventory), encoding="utf-8")
    return InventoryReportPaths(json_path=json_path, markdown_path=markdown_path)


def render_markdown(inventory: dict[str, Any]) -> str:
    lines: list[str] = [
        "# Metadata and Lifecycle Inventory",
        "",
        f"- generated_at: `{inventory.get('generated_at')}`",
        f"- database: `{inventory.get('database', {}).get('db_path', '')}`",
        f"- query_only: `{inventory.get('database', {}).get('query_only', False)}`",
        "",
        "## Metadata Sources",
        "",
    ]
    lines.extend(_markdown_rows(inventory.get("metadata_source_map", [])))
    lines.extend(["", "## Tag Storage", ""])
    lines.extend(_markdown_rows(inventory.get("tag_storage_map", [])))
    lines.extend(["", "## Source Identifiers", ""])
    lines.extend(_markdown_rows(inventory.get("source_identifier_map", [])))
    lines.extend(["", "## Tag Provenance", ""])
    lines.extend(_markdown_rows(inventory.get("image_tag_provenance", [])))
    lines.extend(["", "## Identity-Link Provenance", ""])
    lines.extend(_markdown_rows(inventory.get("identity_link_provenance", [])))
    lines.extend(["", "## Hash Coverage", ""])
    hash_coverage = inventory.get("hash_coverage", {})
    lines.append(f"- total_files: `{hash_coverage.get('total_files')}`")
    lines.append(f"- distinct_files_with_exact_hashes: `{hash_coverage.get('distinct_files_with_exact_hashes')}`")
    lines.append(f"- coverage_percent: `{hash_coverage.get('coverage_percent')}`")
    lines.append(f"- missing_or_blank_hash_rows: `{hash_coverage.get('missing_or_blank_hash_rows')}`")
    lines.append(f"- invalid_hash_rows: `{hash_coverage.get('invalid_hash_rows')}`")
    lines.append(f"- duplicate_hash_groups: `{hash_coverage.get('duplicate_hash_groups')}`")
    lines.append(f"- files_in_duplicate_hash_groups: `{hash_coverage.get('files_in_duplicate_hash_groups')}`")
    lines.extend(["", "### Hash Algorithms", ""])
    lines.extend(_markdown_rows(hash_coverage.get("algorithm_counts", [])))
    lines.extend(["", "## Relocation Readiness", ""])
    relocation = inventory.get("relocation_readiness", {})
    lines.append(f"- assessment: `{relocation.get('assessment')}`")
    lines.append(f"- total_files: `{relocation.get('total_files')}`")
    lines.append(f"- files_with_root_name: `{relocation.get('files_with_root_name')}`")
    lines.append(f"- files_with_relative_path: `{relocation.get('files_with_relative_path')}`")
    lines.append(f"- absolute_path_only_files: `{relocation.get('absolute_path_only_files')}`")
    lines.append(f"- missing_root_references: `{relocation.get('missing_root_references')}`")
    lines.append(f"- duplicate_root_relative_collision_keys: `{relocation.get('duplicate_root_relative_collision_keys')}`")
    lines.append(f"- duplicate_root_relative_collision_rows: `{relocation.get('duplicate_root_relative_collision_rows')}`")
    lines.append(f"- files_with_stable_exact_hashes: `{relocation.get('files_with_stable_exact_hashes')}`")
    lines.extend(["", "### Blockers", ""])
    blockers = relocation.get("blockers", []) or []
    if blockers:
        lines.extend(f"- {item}" for item in blockers)
    else:
        lines.append("- none")
    lines.extend(["", "### Warnings", ""])
    warnings = relocation.get("warnings", []) or []
    if warnings:
        lines.extend(f"- {item}" for item in warnings)
    else:
        lines.append("- none")
    lines.append("## Lifecycle Gaps")
    lines.extend(f"- {item}" for item in inventory.get("lifecycle_gap_report", []))
    lines.extend(["", "## Folder Manifest Draft", ""])
    lines.append("```json")
    lines.append(json.dumps(inventory.get("folder_manifest_draft", {}), indent=2, sort_keys=True, ensure_ascii=True, default=str))
    lines.append("```")
    lines.extend(["", "## Draft SQLite Table/View Options", ""])
    lines.extend(_markdown_rows(inventory.get("draft_sqlite_table_options", [])))
    lines.extend(["", "## Code Path Dependencies", ""])
    lines.extend(_markdown_rows(inventory.get("code_path_dependencies", [])))
    lines.extend(["", "## IG Folder Index", ""])
    ig_index = inventory.get("ig_folder_index", {})
    if not ig_index:
        lines.append("- status: `not_supplied`")
    else:
        lines.append(f"- path: `{ig_index.get('path')}`")
        lines.append(f"- status: `{ig_index.get('status')}`")
        lines.append(f"- schema_version: `{ig_index.get('schema_version')}`")
        lines.append(f"- folder_count: `{ig_index.get('folder_count')}`")
        lines.append(f"- supported_image_count: `{ig_index.get('supported_image_count')}`")
        lines.append(f"- metadata_rows: `{ig_index.get('metadata_rows')}`")
        lines.append(f"- metadata_field_keys: `{', '.join(ig_index.get('metadata_field_keys', []))}`")
    lines.extend(["", "## Notes", ""])
    lines.append("- Searchable metadata presently lives in `image_tags`, `identity_aliases`, `file_identity_links`, and the label-resolution views; Windows Properties / EXIF-style observations are only present in the IG folder index export, not as a production SQLite observation table.")
    lines.append("- Folder-level proposals remain browser-side / report-side evidence until an importer and write contract exist.")
    lines.append("- Race / ethnicity fields are user-provided metadata proposals, not pixel inference.")
    return "\n".join(lines) + "\n"


def _snapshot_object(db: ReadOnlySQLite, name: str) -> dict[str, Any]:
    descriptor = describe_object(db, name)
    if not descriptor.get("exists"):
        return {"name": name, "exists": False}
    object_info = descriptor["object"]
    object_type = str(object_info["type"])
    columns = [str(item["name"]) for item in descriptor["columns"]]
    snapshot: dict[str, Any] = {
        "name": name,
        "exists": True,
        "object_type": object_type,
        "columns": columns,
    }
    if object_type == "table":
        snapshot["row_count"] = _count(db, name)
    else:
        snapshot["row_count"] = _count(db, name)
    return snapshot


def _metadata_source_map(objects: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        _entry(
            "image_tags",
            scope="file-level source-folder tag evidence",
            provenance="Current production rows are source-folder tags sourced from folder_path and marked is_manual=0.",
            normalization_state="provisional source-folder tag store with tag_norm available; no canonical tag tables exist in production.",
            searchable="yes",
            object_name="image_tags",
            notes="This is the only production tag store. It is searchable through the read-only tag search surface.",
            objects=objects,
        ),
        _entry(
            "identity_aliases",
            scope="identity-level aliases and handles",
            provenance="Identity aliases capture folder names and IG handles for People/identity evidence.",
            normalization_state="provisional evidence; alias governance is limited and no alias review history table exists in production.",
            searchable="partial",
            object_name="identity_aliases",
            notes="This is the current alias evidence surface for identities.",
            objects=objects,
        ),
        _entry(
            "file_identity_links",
            scope="file-to-identity links",
            provenance="Current production rows are home_folder_member links sourced from ig_parent_folder evidence.",
            normalization_state="provisional review evidence, not final truth.",
            searchable="partial",
            object_name="file_identity_links",
            notes="Used by People and face-search evidence surfaces.",
            objects=objects,
        ),
        _entry(
            "candidate_identity_evidence",
            scope="folder/group identity evidence",
            provenance="Folder/group candidate evidence summarizes face-match support for identity candidates.",
            normalization_state="provisional review evidence.",
            searchable="partial",
            object_name="candidate_identity_evidence",
            notes="Useful for folder priors; no dedicated folder-person prior table exists in production.",
            objects=objects,
        ),
        _entry(
            "face_identity_matches",
            scope="file-level identity candidate evidence",
            provenance="Face-match candidates and review status capture unreviewed model evidence.",
            normalization_state="provisional model evidence.",
            searchable="partial",
            object_name="face_identity_matches",
            notes="Review status is mostly unreviewed in production.",
            objects=objects,
        ),
        _entry(
            "v_person_label_overrides_core_wide",
            scope="per-file / per-instance label overrides",
            provenance="Resolved override view exposes posture/orientation/crop/arm-position overrides and review source fields.",
            normalization_state="resolved view over underlying label history / assertions.",
            searchable="yes",
            object_name="v_person_label_overrides_core_wide",
            notes="This is the strongest current example of per-file override resolution in production.",
            objects=objects,
        ),
        _entry(
            "v_person_label_history",
            scope="label history / provenance",
            provenance="History view retains origin, source, review status, and evidence JSON for labels.",
            normalization_state="resolved history view.",
            searchable="yes",
            object_name="v_person_label_history",
            notes="Useful as the existing provenance pattern for future metadata manifests.",
            objects=objects,
        ),
        _entry(
            "v_person_labels_resolved",
            scope="resolved per-instance labels",
            provenance="Resolved label view merges sources and overrides into the current label state.",
            normalization_state="resolved current state view.",
            searchable="yes",
            object_name="v_person_labels_resolved",
            notes="This is the current pattern to reuse for future effective-metadata views.",
            objects=objects,
        ),
        _entry(
            "path_role_rules",
            scope="root/folder path-role hints",
            provenance="Path-role rules carry project, container role, and optional identity linkage hints.",
            normalization_state="provisional hints, not authoritative truth.",
            searchable="partial",
            object_name="path_role_rules",
            notes="This is the clearest current root/folder-level metadata hint table.",
            objects=objects,
        ),
        _entry(
            "file_container_roles",
            scope="file-level project/container assignments",
            provenance="File container roles capture path-role/project membership derived from existing rules.",
            normalization_state="provisional derived evidence.",
            searchable="partial",
            object_name="file_container_roles",
            notes="Use this when a group-level assertion needs to stay file-aware.",
            objects=objects,
        ),
        _entry(
            "watermark_annotations",
            scope="file-level watermark evidence",
            provenance="Set-level and per-file watermark evidence are tracked as review inputs.",
            normalization_state="provisional review evidence.",
            searchable="partial",
            object_name="watermark_annotations",
            notes="The `wm` / `nc` folder semantics remain set-level evidence until each file is individually inspected.",
            objects=objects,
        ),
        _entry(
            "tombstones",
            scope="rejected / intentionally removed evidence",
            provenance="Tombstones reserve rejected-file records with file-hash and reason evidence.",
            normalization_state="reserved lifecycle table, currently empty in production.",
            searchable="yes",
            object_name="tombstones",
            notes="This is the closest current lifecycle evidence for rejected files, but production rows are absent.",
            objects=objects,
        ),
    ]


def _tag_storage_map(objects: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        _entry(
            "image_tags",
            scope="current production tag store",
            provenance="Rows are folder_path-derived source-folder tags with a normalized tag column and manual flag.",
            normalization_state="provisional source evidence; no canonical tag registry exists in production.",
            searchable="yes",
            object_name="image_tags",
            notes="Searchable by tag_norm/tag and existing read surfaces.",
            objects=objects,
        ),
        _gap_entry(
            "canonical_tags",
            scope="planned canonical tag registry",
            provenance="Not present in production SQLite.",
            normalization_state="missing in production; present only in fixture/planning layers.",
            searchable="no",
            notes="Would be the canonical searchable tag layer if introduced later.",
            objects=objects,
        ),
        _gap_entry(
            "tag_aliases",
            scope="planned tag alias registry",
            provenance="Not present in production SQLite.",
            normalization_state="missing in production; present only in fixture/planning layers.",
            searchable="no",
            notes="Would capture misspellings / aliases / ambiguity state.",
            objects=objects,
        ),
        _gap_entry(
            "tag_assertions",
            scope="planned tag assertions",
            provenance="Not present in production SQLite.",
            normalization_state="missing in production; present only in fixture/planning layers.",
            searchable="no",
            notes="Would separate observation, proposal, and manual decision layers.",
            objects=objects,
        ),
        _gap_entry(
            "metadata_observations",
            scope="planned observation layer for EXIF / Windows Properties / scraper metadata",
            provenance="Windows Properties / EXIF-style fields currently live in ig_folder_index.json, not in production SQLite.",
            normalization_state="missing in production; JSON export exists outside SQLite.",
            searchable="no",
            notes="This is the key gap for ingesting original metadata without conflating it with normalized tags.",
            objects=objects,
        ),
        _gap_entry(
            "tag_normalization_batches",
            scope="planned reversible normalization batches",
            provenance="Not present in production SQLite.",
            normalization_state="missing in production; no batch normalization history exists.",
            searchable="no",
            notes="Would support reversible normalization workflows later.",
            objects=objects,
        ),
    ]


def _source_identifier_map(objects: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        _entry(
            "roots",
            scope="logical root identity",
            provenance="root_name serves as the current stable root identifier in production.",
            normalization_state="configured/current root identity.",
            searchable="yes",
            object_name="roots",
            notes="Absolute paths are operational configuration only; root-relative paths are the stable identity boundary.",
            objects=objects,
        ),
        _entry(
            "files",
            scope="file identity and location",
            provenance="Files retain root_name, relative_path, parent_folder, top_folder, filename, and absolute path evidence.",
            normalization_state="current location inventory.",
            searchable="yes",
            object_name="files",
            notes="This is the main relocation-safe file inventory surface in production.",
            objects=objects,
        ),
        _entry(
            "aliases",
            scope="file alias / source identifier tokens",
            provenance="Aliases store file-level tokens extracted by the scanner.",
            normalization_state="source evidence only.",
            searchable="partial",
            object_name="aliases",
            notes="Useful for source ID recovery, but not a separate asset model.",
            objects=objects,
        ),
        _entry(
            "scan_runs",
            scope="scan lifecycle",
            provenance="Scan-run rows preserve scan status and checkpoint evidence.",
            normalization_state="lifecycle evidence.",
            searchable="partial",
            object_name="scan_runs",
            notes="This is the current durable source of scan discovery / refresh state.",
            objects=objects,
        ),
        _entry(
            "identity_aliases",
            scope="IG handle and folder-name alias evidence",
            provenance="Alias types include ig_handle and folder_name in production.",
            normalization_state="provisional evidence.",
            searchable="partial",
            object_name="identity_aliases",
            notes="This is the production source for IG handle-style identity evidence.",
            objects=objects,
        ),
        _gap_entry(
            "Instagram post/media identifiers",
            scope="source post / media / URL identity",
            provenance="No production table was found for IG post IDs, media IDs, URLs, or snapshots.",
            normalization_state="missing in production SQLite.",
            searchable="no",
            notes="Only folder/alias evidence is present in the current schema.",
            objects=objects,
        ),
        _gap_entry(
            "EroMe page / source identifiers",
            scope="source page / HTML intake identity",
            provenance="No production table was found for EroMe source-page identity or HTML intake history.",
            normalization_state="missing in production SQLite.",
            searchable="no",
            notes="Production currently carries only root / phase / path evidence for those files.",
            objects=objects,
        ),
    ]


def _image_tag_provenance_summary(db: ReadOnlySQLite, objects: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    if not objects.get("image_tags", {}).get("exists"):
        return []
    group_columns = ["source", "tag_type", "is_manual"]
    if "evidence_source" in _table_columns(db, "image_tags"):
        group_columns.append("evidence_source")
    select_fields = ", ".join(group_columns)
    order_clause = ", ".join(group_columns)
    rows = db.fetch_all(
        f"""
        SELECT
          {select_fields},
          COUNT(*) AS row_count,
          COUNT(DISTINCT file_id) AS distinct_files,
          COUNT(DISTINCT tag_norm) AS distinct_tags
        FROM image_tags
        GROUP BY {order_clause}
        ORDER BY row_count DESC, {order_clause}
        """
    )
    return [dict(row) for row in rows]


def _identity_link_provenance_summary(db: ReadOnlySQLite, objects: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    if not objects.get("file_identity_links", {}).get("exists"):
        return []
    group_columns = ["source", "link_type"]
    if "evidence_source" in _table_columns(db, "file_identity_links"):
        group_columns.append("evidence_source")
    select_fields = ", ".join(group_columns)
    order_clause = ", ".join(group_columns)
    rows = db.fetch_all(
        f"""
        SELECT
          {select_fields},
          COUNT(*) AS row_count,
          COUNT(DISTINCT file_id) AS distinct_files,
          COUNT(DISTINCT identity_id) AS distinct_identities
        FROM file_identity_links
        GROUP BY {order_clause}
        ORDER BY row_count DESC, {order_clause}
        """
    )
    return [dict(row) for row in rows]


def _hash_coverage(db: ReadOnlySQLite, objects: dict[str, dict[str, Any]]) -> dict[str, Any]:
    total_files = _table_count(db, "files") or 0
    blockers: list[str] = []
    warnings: list[str] = []
    if total_files == 0:
        blockers.append("No files rows were found, so hash coverage cannot be measured.")
    if not db.object_exists("asset_hashes", ("table", "view")):
        blockers.append("asset_hashes table is missing.")
        warnings.append("Hash coverage is unavailable until asset_hashes exists.")
        return {
            "status": "missing_table",
            "total_files": total_files,
            "distinct_files_with_exact_hashes": 0,
            "coverage_percent": 0.0 if total_files else 0.0,
            "missing_or_blank_hash_rows": 0,
            "invalid_hash_rows": 0,
            "orphan_hash_rows": 0,
            "exact_hash_rows": 0,
            "algorithm_counts": [],
            "duplicate_hash_groups": 0,
            "files_in_duplicate_hash_groups": 0,
            "blockers": blockers,
            "warnings": warnings,
            "notes": [
                "Coverage is measured against distinct files with valid exact-hash evidence.",
                "Only hashes with known exact-hash validation are counted as stable exact hashes.",
            ],
        }

    asset_hash_columns = _table_columns(db, "asset_hashes")
    has_source_column = "source" in asset_hash_columns
    algorithm_counts: dict[str, dict[str, Any]] = {}
    distinct_files_with_exact_hashes: set[int] = set()
    duplicate_groups: dict[tuple[str, str], int] = {}
    missing_or_blank_hash_rows = 0
    invalid_hash_rows = 0
    orphan_hash_rows = 0
    exact_hash_rows = 0

    select_columns = ["ah.file_id AS file_id", "ah.hash_algorithm", "ah.content_hash", "ah.status"]
    if has_source_column:
        select_columns.append("ah.source")
    query = f"SELECT {', '.join(select_columns)}, f.file_id AS matched_file_id FROM asset_hashes ah LEFT JOIN files f ON f.file_id = ah.file_id"
    for row in db.iter_all(query):
        matched_file_id = row.get("matched_file_id")
        algorithm = _normalize_text(row.get("hash_algorithm"))
        content_hash = _normalize_text(row.get("content_hash"))
        status = _normalize_text(row.get("status"))
        if matched_file_id is None:
            orphan_hash_rows += 1
        if not content_hash:
            missing_or_blank_hash_rows += 1
            continue
        if not _is_valid_hash_value(algorithm, content_hash):
            invalid_hash_rows += 1
            continue
        if not _is_acceptable_hash_status(status):
            invalid_hash_rows += 1
            continue
        if matched_file_id is None:
            continue
        exact_hash_rows += 1
        distinct_files_with_exact_hashes.add(int(matched_file_id))
        alg_key = algorithm or "unknown"
        alg_payload = algorithm_counts.setdefault(
            alg_key,
            {"hash_algorithm": alg_key, "row_count": 0, "distinct_files": set(), "distinct_hashes": set()},
        )
        alg_payload["row_count"] += 1
        alg_payload["distinct_files"].add(int(matched_file_id))
        alg_payload["distinct_hashes"].add(content_hash)
        duplicate_groups[(alg_key, content_hash)] = duplicate_groups.get((alg_key, content_hash), 0) + 1

    algorithm_rows = [
        {
            "name": item["hash_algorithm"],
            "hash_algorithm": item["hash_algorithm"],
            "row_count": item["row_count"],
            "distinct_files": len(item["distinct_files"]),
            "distinct_hashes": len(item["distinct_hashes"]),
        }
        for item in sorted(algorithm_counts.values(), key=lambda entry: (-entry["row_count"], entry["hash_algorithm"]))
    ]
    duplicate_hash_groups = sum(1 for count in duplicate_groups.values() if count > 1)
    files_in_duplicate_hash_groups = sum(count for count in duplicate_groups.values() if count > 1)
    coverage_percent = round((len(distinct_files_with_exact_hashes) / total_files) * 100.0, 4) if total_files else 0.0
    if missing_or_blank_hash_rows:
        warnings.append(f"{missing_or_blank_hash_rows} hash rows were missing or blank.")
    if invalid_hash_rows:
        warnings.append(f"{invalid_hash_rows} hash rows were malformed or had unsupported status values.")
    if orphan_hash_rows:
        warnings.append(f"{orphan_hash_rows} hash rows were not linked to a file row.")
    return {
        "status": "present",
        "total_files": total_files,
        "distinct_files_with_exact_hashes": len(distinct_files_with_exact_hashes),
        "coverage_percent": coverage_percent,
        "missing_or_blank_hash_rows": missing_or_blank_hash_rows,
        "invalid_hash_rows": invalid_hash_rows,
        "orphan_hash_rows": orphan_hash_rows,
        "exact_hash_rows": exact_hash_rows,
        "algorithm_counts": algorithm_rows,
        "duplicate_hash_groups": duplicate_hash_groups,
        "files_in_duplicate_hash_groups": files_in_duplicate_hash_groups,
        "blockers": blockers,
        "warnings": warnings,
        "notes": [
            "Coverage is measured against distinct files with valid exact-hash evidence.",
            "Only hashes with known exact-hash validation are counted as stable exact hashes.",
        ],
    }


def _relocation_readiness(
    objects: dict[str, dict[str, Any]],
    db: ReadOnlySQLite,
    hash_coverage: dict[str, Any],
) -> dict[str, Any]:
    total_files = _table_count(db, "files") or 0
    files_with_root_name = _count_where(db, "files", "root_name IS NOT NULL AND TRIM(root_name) <> ''")
    files_with_relative_path = _count_where(db, "files", "relative_path IS NOT NULL AND TRIM(relative_path) <> ''")
    absolute_path_only_files = _count_where(
        db,
        "files",
        "(root_name IS NULL OR TRIM(root_name) = '') AND (relative_path IS NULL OR TRIM(relative_path) = '')",
    )
    missing_root_references = _count_missing_root_references(db)
    duplicate_root_relative_collision_keys, duplicate_root_relative_collision_rows = _count_root_relative_collisions(db)
    files_with_stable_exact_hashes = int(hash_coverage.get("distinct_files_with_exact_hashes") or 0)

    blockers: list[str] = []
    warnings: list[str] = []
    if total_files == 0:
        blockers.append("No files rows were found.")
    if absolute_path_only_files:
        blockers.append(f"{absolute_path_only_files} files have only absolute-path evidence and no root-relative identity.")
    if missing_root_references:
        blockers.append(f"{missing_root_references} files reference roots that do not exist in the roots table.")
    if duplicate_root_relative_collision_keys:
        blockers.append(
            f"{duplicate_root_relative_collision_keys} root_name + relative_path collisions were detected across {duplicate_root_relative_collision_rows} rows."
        )
    if files_with_root_name < total_files:
        blockers.append(f"{total_files - files_with_root_name} files are missing root_name values.")
    if files_with_relative_path < total_files:
        blockers.append(f"{total_files - files_with_relative_path} files are missing relative_path values.")
    if total_files and files_with_stable_exact_hashes < total_files:
        warnings.append(f"Only {files_with_stable_exact_hashes} of {total_files} files have stable exact hashes.")
    if objects.get("tombstones", {}).get("exists") and _table_count(db, "tombstones") == 0:
        warnings.append("The tombstones table exists but still has no production rows.")

    assessment = "ready"
    if blockers:
        assessment = "not_ready"
    elif warnings:
        assessment = "caution"

    return {
        "assessment": assessment,
        "total_files": total_files,
        "files_with_root_name": files_with_root_name,
        "files_with_relative_path": files_with_relative_path,
        "absolute_path_only_files": absolute_path_only_files,
        "missing_root_references": missing_root_references,
        "duplicate_root_relative_collision_keys": duplicate_root_relative_collision_keys,
        "duplicate_root_relative_collision_rows": duplicate_root_relative_collision_rows,
        "files_with_stable_exact_hashes": files_with_stable_exact_hashes,
        "blockers": blockers,
        "warnings": warnings,
        "current_root_dependency": "root_name + relative_path + root path configuration",
        "hardcoded_drive_dependency": "Several docs, tests, and fixture helpers still reference drive-specific paths; see code_path_dependencies.",
    }


def _lifecycle_state_report(objects: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "state": "discovered",
            "evidence": "files.first_seen / scan_runs.started_at",
            "present": bool(objects.get("files", {}).get("exists") and objects.get("scan_runs", {}).get("exists")),
        },
        {
            "state": "present",
            "evidence": "files.missing = 0 for production rows",
            "present": bool(objects.get("files", {}).get("exists")),
        },
        {
            "state": "updated",
            "evidence": "files.last_seen / files.last_changed",
            "present": bool(objects.get("files", {}).get("exists")),
        },
        {
            "state": "moved",
            "evidence": "No explicit production move-event table exists; only path regeneration evidence exists.",
            "present": False,
        },
        {
            "state": "replaced",
            "evidence": "No explicit replacement lifecycle table exists in production.",
            "present": False,
        },
        {
            "state": "missing",
            "evidence": "files.missing and v_search_processing_gaps",
            "present": bool(objects.get("files", {}).get("exists") and objects.get("v_search_processing_gaps", {}).get("exists")),
        },
        {
            "state": "rejected",
            "evidence": "tombstones table exists but is empty in production.",
            "present": bool(objects.get("tombstones", {}).get("exists")),
        },
        {
            "state": "duplicate",
            "evidence": "asset_families, asset_family_members, perceptual_duplicate_candidates",
            "present": bool(objects.get("asset_families", {}).get("exists") and objects.get("perceptual_duplicate_candidates", {}).get("exists")),
        },
        {
            "state": "intentionally_removed",
            "evidence": "No explicit production lifecycle table was found.",
            "present": False,
        },
        {
            "state": "restored",
            "evidence": "No explicit production lifecycle table was found.",
            "present": False,
        },
    ]


def _lifecycle_gap_report(objects: dict[str, dict[str, Any]]) -> list[str]:
    gaps = [
        "No production asset/location history tables were found (`assets`, `asset_versions`, `asset_locations`, `asset_location_events`).",
        "No production relocation event tables were found (`root_locations`, `relocation_operations`, `relocation_conflicts`).",
        "No production canonical tag registry or metadata observation layer was found (`canonical_tags`, `tag_aliases`, `tag_assertions`, `metadata_observations`, `tag_normalization_batches`).",
        "No production identity exclusion or merge/split history tables were found (`identity_exclusions`, `folder_person_priors`, `identity_merge_history`, `identity_split_history`).",
        "No production source-event table was found for Instagram post/media/URL snapshots or EroMe intake history.",
        "No production dataset registry tables were found.",
        "The `person_label_assertions` table exists but is still empty; per-file override resolution currently relies on the label history / override views.",
    ]
    if objects.get("tombstones", {}).get("exists"):
        gaps.append("The `tombstones` table exists, but production row count is still zero, so rejected/restored lifecycle evidence is not yet populated.")
    return gaps


def _folder_manifest_draft() -> dict[str, Any]:
    return {
        "schema_version": "metadata.folder_manifest.draft.v1",
        "intent": "Portable, human-editable folder and group metadata proposal manifest.",
        "shape": {
            "root_defaults": {
                "tags_add": [],
                "tags_remove": [],
                "aliases": [],
                "nsfw": None,
                "notes": None,
            },
            "folders": [
                {
                    "folder_path": "root-relative/folder",
                    "apply_to_subfolders": False,
                    "tags_add": [],
                    "tags_remove": [],
                    "aliases": [],
                    "nsfw": None,
                    "notes": None,
                }
            ],
            "group_assertions": [
                {
                    "selection_ref": "search_result|saved_group|manual_selection",
                    "tags_add": [],
                    "tags_remove": [],
                    "aliases": [],
                    "nsfw": None,
                    "notes": None,
                }
            ],
            "file_exceptions": [
                {
                    "file_id": 123,
                    "exceptions": {
                        "tags_remove": [],
                        "aliases": [],
                        "nsfw": None,
                        "notes": None,
                    },
                }
            ],
        },
        "ordering": [
            "root defaults",
            "folder metadata",
            "deeper-folder additions/removals",
            "group assertions",
            "file exceptions",
        ],
        "notes": [
            "Root defaults seed folder metadata; deeper folders add or remove tags and aliases.",
            "Group assertions apply once to a selected folder, saved group, search result, or arbitrary image selection.",
            "Individual file exceptions override group or folder assertions without erasing provenance.",
            "JSON should remain portable and human-editable; SQLite should store resolved searchable metadata plus provenance later.",
        ],
    }


def _draft_sqlite_table_options(objects: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "name": "metadata_observations",
            "purpose": "Capture original EXIF / Windows Properties / filename / scraper observations separately from normalized tags.",
            "evidence": "ig_folder_index.json already stores Windows Properties style metadata fields, but production SQLite does not.",
            "reuse": "Keep as an observation layer; do not duplicate normalized tag state here.",
        },
        {
            "name": "canonical_tags",
            "purpose": "Canonical searchable tag registry.",
            "evidence": "Production `image_tags` already stores normalized tag values; a canonical registry is still missing.",
            "reuse": "Build on `image_tags.tag_norm` rather than replacing it blindly.",
        },
        {
            "name": "tag_aliases",
            "purpose": "Approved misspellings, aliases, and ambiguous tag mappings.",
            "evidence": "No production table exists; current tag evidence is still source-folder derived.",
            "reuse": "Model aliases separately from canonical values and preserve provenance.",
        },
        {
            "name": "tag_assertions",
            "purpose": "Per-file or grouped tag assertions with provenance and review status.",
            "evidence": "Group-level proposals already exist in the Tag Gap Auditor, and per-file review controls already exist in HTML search reports.",
            "reuse": "Reuse the proposal and override patterns instead of inventing a parallel truth table.",
        },
        {
            "name": "folder_metadata_manifests",
            "purpose": "Folder-root defaults plus recursive folder/group/file proposal overlays.",
            "evidence": "Current production has path-role hints, folder identity evidence, and per-file overrides but no folder manifest store.",
            "reuse": "Use root-relative paths and keep per-file exceptions explicit.",
        },
        {
            "name": "identity_exclusions",
            "purpose": "Explicit negative identity evidence.",
            "evidence": "Production has identity links, aliases, and candidate evidence, but no exclusion table.",
            "reuse": "Preserve manual exclusions across future folder or embedding suggestions.",
        },
        {
            "name": "identity_merge_history",
            "purpose": "Identity merge lineage.",
            "evidence": "Production identities and aliases exist, but merge history is absent.",
            "reuse": "Keep merge provenance separate from current resolved identity state.",
        },
        {
            "name": "identity_split_history",
            "purpose": "Identity split lineage.",
            "evidence": "Production identities and aliases exist, but split history is absent.",
            "reuse": "Keep split provenance separate from current resolved identity state.",
        },
        {
            "name": "asset_locations",
            "purpose": "Stable asset / version / location model for relocation-safe history.",
            "evidence": "Production keeps current file inventory and root-relative paths, but no asset-location history exists.",
            "reuse": "Preserve current `root_name` + `relative_path` evidence as the relocation seed.",
        },
        {
            "name": "asset_location_events",
            "purpose": "Move / rename / promotion / replacement / restoration events.",
            "evidence": "Production has file inventory and tombstones, but no explicit move-event table.",
            "reuse": "Model lifecycle transitions explicitly instead of inferring them from current paths alone.",
        },
        {
            "name": "root_locations",
            "purpose": "Historical root path records for drive relocation readiness.",
            "evidence": "Production roots are currently configured as absolute paths in the roots table; no history table exists.",
            "reuse": "Use root_id + current and historical locations together.",
        },
    ]


def _code_path_dependencies(repo_root: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for relative in DEFAULT_REPO_SCAN_DIRS:
        base = repo_root / relative
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            if path.suffix.lower() not in {".py", ".md", ".txt", ".bat", ".json", ".toml"}:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for index, line in enumerate(text.splitlines(), start=1):
                if "G:\\" not in line and "G:/" not in line:
                    continue
                rows.append(
                    {
                        "path": str(path.relative_to(repo_root)),
                        "line": index,
                        "snippet": _redact_path_text(line.strip()),
                    }
                )
    return rows


def _ig_folder_index_summary(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {"exists": False, "status": "not_supplied"}
    if not path.exists():
        return {"path": str(path), "exists": False, "status": "missing"}
    payload = json.loads(path.read_text(encoding="utf-8"))
    folders = payload.get("folders") or []
    metadata_field_counts: dict[str, int] = {}
    for folder in folders:
        if not isinstance(folder, dict):
            continue
        meta = folder.get("metadata_fields") or {}
        if isinstance(meta, dict):
            for key in meta:
                metadata_field_counts[key] = metadata_field_counts.get(key, 0) + 1
    statistics = payload.get("statistics") or {}
    return {
        "path": str(path),
        "exists": True,
        "status": "present",
        "schema_version": payload.get("schema_version"),
        "generated_at_utc": payload.get("generated_at_utc"),
        "scan_root": _redact_path_text(str(payload.get("scan_root") or "")),
        "folder_count": len(folders),
        "supported_image_count": statistics.get("supported_image_count"),
        "metadata_rows": statistics.get("metadata_rows"),
        "metadata_matched_images": statistics.get("metadata_matched_images"),
        "folders_with_direct_tags": statistics.get("folders_with_direct_tags"),
        "total_direct_tagged_images": statistics.get("total_direct_tagged_images"),
        "metadata_field_keys": sorted(metadata_field_counts),
        "metadata_field_key_counts": dict(sorted(metadata_field_counts.items())),
        "sample_folder_fields": _sample_folder_fields(folders),
        "notes": [
            "This index is derived from ExifTool and Windows Properties fields, not production SQLite tables.",
            "Observed metadata field keys are the user-visible folder metadata surface for the IG scan export.",
        ],
    }


def resolve_ig_folder_index_path(
    explicit_path: str | Path | None = None,
    *,
    config: Any | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    if explicit_path not in (None, ""):
        return Path(explicit_path)
    config_path = getattr(getattr(config, "paths", None), "ig_folder_index", None)
    if config_path not in (None, ""):
        return Path(config_path)
    env = environ or os.environ
    env_path = str(env.get(IG_FOLDER_INDEX_ENV_VAR) or "").strip()
    if env_path:
        return Path(env_path)
    return None


def _table_columns(db: ReadOnlySQLite, name: str) -> set[str]:
    if not db.object_exists(name, ("table", "view")):
        return set()
    return {str(row["name"]) for row in db.fetch_all(f'PRAGMA table_info("{name}")')}


def _table_count(db: ReadOnlySQLite, name: str) -> int | None:
    if not db.object_exists(name, ("table", "view")):
        return None
    row = db.fetch_one(f'SELECT COUNT(*) AS row_count FROM "{name}"')
    return int(row["row_count"]) if row else None


def _count_where(db: ReadOnlySQLite, table: str, predicate: str) -> int:
    row = db.fetch_one(f'SELECT COUNT(*) AS row_count FROM "{table}" WHERE {predicate}')
    return int(row["row_count"]) if row else 0


def _count_missing_root_references(db: ReadOnlySQLite) -> int:
    row = db.fetch_one(
        """
        SELECT COUNT(*) AS row_count
        FROM files f
        LEFT JOIN roots r ON r.root_name = f.root_name
        WHERE f.root_name IS NOT NULL
          AND TRIM(f.root_name) <> ''
          AND r.root_name IS NULL
        """
    )
    return int(row["row_count"]) if row else 0


def _count_root_relative_collisions(db: ReadOnlySQLite) -> tuple[int, int]:
    row = db.fetch_one(
        """
        WITH keyed AS (
          SELECT root_name, relative_path, COUNT(*) AS row_count
          FROM files
          WHERE root_name IS NOT NULL
            AND TRIM(root_name) <> ''
            AND relative_path IS NOT NULL
            AND TRIM(relative_path) <> ''
          GROUP BY root_name, relative_path
          HAVING COUNT(*) > 1
        )
        SELECT COUNT(*) AS collision_keys, COALESCE(SUM(row_count), 0) AS collision_rows
        FROM keyed
        """
    )
    if not row:
        return 0, 0
    return int(row["collision_keys"]), int(row["collision_rows"])


def _normalize_text(value: Any) -> str:
    return str(value).strip() if value not in (None, "") else ""


def _is_valid_hash_value(algorithm: str, content_hash: str) -> bool:
    if not algorithm or not content_hash:
        return False
    normalized_algorithm = algorithm.lower()
    normalized_hash = content_hash.strip()
    if normalized_algorithm == "sha256":
        return bool(re.fullmatch(r"[0-9a-fA-F]{64}", normalized_hash))
    if normalized_algorithm == "sha1":
        return bool(re.fullmatch(r"[0-9a-fA-F]{40}", normalized_hash))
    if normalized_algorithm == "md5":
        return bool(re.fullmatch(r"[0-9a-fA-F]{32}", normalized_hash))
    return bool(re.fullmatch(r"[0-9a-fA-F]{16,128}", normalized_hash))


def _is_acceptable_hash_status(status: str) -> bool:
    return status.lower() in {"ok"}


def _sample_folder_fields(folders: Sequence[Any]) -> list[str]:
    fields: set[str] = set()
    for folder in folders[:50]:
        if isinstance(folder, dict):
            fields.update(folder.keys())
    return sorted(fields)


def _sqlite_schema_hits(db: ReadOnlySQLite) -> dict[str, list[dict[str, Any]]]:
    patterns = ("tag", "alias", "history", "override", "proposal", "relocat", "lifecycle", "identity", "path")
    return {pattern: find_columns(db, pattern) for pattern in patterns}


def _entry(
    name: str,
    *,
    scope: str,
    provenance: str,
    normalization_state: str,
    searchable: str,
    object_name: str,
    notes: str,
    objects: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    snapshot = objects.get(object_name, {"name": object_name, "exists": False})
    payload = {
        "name": name,
        "exists": bool(snapshot.get("exists")),
        "scope": scope,
        "provenance": provenance,
        "normalization_state": normalization_state,
        "searchable": searchable,
        "notes": notes,
        "object": snapshot,
    }
    return payload


def _gap_entry(
    name: str,
    *,
    scope: str,
    provenance: str,
    normalization_state: str,
    searchable: str,
    notes: str,
    objects: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    return {
        "name": name,
        "exists": False,
        "scope": scope,
        "provenance": provenance,
        "normalization_state": normalization_state,
        "searchable": searchable,
        "notes": notes,
        "object": objects.get(name, {"name": name, "exists": False}),
    }


def _markdown_rows(rows: Sequence[dict[str, Any]]) -> list[str]:
    if not rows:
        return ["- none"]
    lines: list[str] = []
    for row in rows:
        name = row.get("name") or row.get("path") or row.get("state") or row.get("hash_algorithm") or row.get("source") or row.get("link_type") or "item"
        lines.append(f"- **{_redact_path_text(str(name))}**")
        for key in ("scope", "provenance", "normalization_state", "searchable", "notes", "line", "snippet", "path", "exists", "row_count"):
            if key in row and row[key] not in (None, "", [], {}):
                lines.append(f"  - {key}: `{_redact_path_text(str(row[key]))}`")
    return lines


def _count(db: ReadOnlySQLite, name: str) -> int | None:
    if not db.object_exists(name, ("table", "view")):
        return None
    row = db.fetch_one(f'SELECT COUNT(*) AS row_count FROM "{name}"')
    return int(row["row_count"]) if row else None


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _redact_path_text(text: str) -> str:
    replacements = {
        "G:\\photo_data\\working_sets\\": "<working_sets>\\",
        "G:\\Programs\\scripts\\library_index\\library_index.sqlite": "<production_db>",
        "G:\\Programs\\scripts\\library_index": "<scripts_root>",
        "C:\\Users\\ajone\\Documents\\files\\ig_folder_index.json": "<ig_folder_index.json>",
        "C:\\Users\\ajone\\Documents\\files": "<user_files>",
    }
    redacted = text
    for needle, replacement in replacements.items():
        redacted = redacted.replace(needle, replacement)
    redacted = re.sub(r"\b[Gg]:\\", lambda match: "<drive>\\", redacted)
    redacted = re.sub(r"\b[Gg]:/", lambda match: "<drive>/", redacted)
    return redacted
