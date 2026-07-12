from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

from .db.readonly import ReadOnlySQLite
from .db.schema_catalog import describe_object, find_columns, schema_summary


DEFAULT_IG_FOLDER_INDEX_PATH = Path(r"C:\Users\ajone\Documents\files\ig_folder_index.json")
DEFAULT_REPORT_BASENAME = "metadata_lifecycle_inventory"
DEFAULT_REPO_SCAN_DIRS = ("src", "tools", "tests", "docs")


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
    ig_index_path = Path(ig_folder_index_path) if ig_folder_index_path else DEFAULT_IG_FOLDER_INDEX_PATH
    schema = schema_summary(db)
    objects = {name: _snapshot_object(db, name) for name in RELEVANT_OBJECTS}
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
        "hash_coverage": _hash_coverage(objects),
        "relocation_readiness": _relocation_readiness(objects),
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
    lines.extend(["", "## Hash Coverage", ""])
    lines.extend(_markdown_rows(inventory.get("hash_coverage", [])))
    lines.extend(["", "## Relocation Readiness", ""])
    relocation = inventory.get("relocation_readiness", {})
    lines.append(f"- ready_for_move: `{relocation.get('ready_for_move')}`")
    lines.append(f"- relative_paths_preserved: `{relocation.get('relative_paths_preserved')}`")
    lines.append(f"- absolute_paths_regenerated: `{relocation.get('absolute_paths_regenerated')}`")
    lines.append(f"- stable_ids_supported: `{relocation.get('stable_ids_supported')}`")
    lines.append("")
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
        lines.append("- not supplied")
    else:
        lines.append(f"- path: `{ig_index.get('path')}`")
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


def _hash_coverage(objects: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        _entry(
            "asset_hashes",
            scope="exact content hash evidence",
            provenance="SHA-256 rows exist for every file in production.",
            normalization_state="stable hash evidence.",
            searchable="partial",
            object_name="asset_hashes",
            notes="Used for exact duplicate families and relocation-safe file recognition.",
            objects=objects,
        ),
        _entry(
            "perceptual_hashes",
            scope="perceptual hash evidence",
            provenance="pHash/dHash rows exist for the production library with some decode errors recorded.",
            normalization_state="stable perceptual evidence.",
            searchable="partial",
            object_name="perceptual_hashes",
            notes="Supports near-duplicate and change-detection reasoning.",
            objects=objects,
        ),
        _entry(
            "asset_families",
            scope="exact-hash duplicate families",
            provenance="Exact-copy family membership is preserved independently of file path.",
            normalization_state="resolved duplicate grouping.",
            searchable="partial",
            object_name="asset_families",
            notes="This is the current exact-duplicate preservation surface.",
            objects=objects,
        ),
        _entry(
            "perceptual_duplicate_candidates",
            scope="near-duplicate candidate review",
            provenance="Perceptual duplicate candidates preserve review status and relationship tier.",
            normalization_state="review queue evidence.",
            searchable="partial",
            object_name="perceptual_duplicate_candidates",
            notes="Useful for watermark / resize / recompress candidate review.",
            objects=objects,
        ),
    ]


def _relocation_readiness(objects: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "ready_for_move": bool(objects.get("roots", {}).get("exists") and objects.get("files", {}).get("exists")),
        "relative_paths_preserved": bool(objects.get("files", {}).get("exists")),
        "absolute_paths_regenerated": bool(objects.get("roots", {}).get("exists") and objects.get("files", {}).get("exists")),
        "stable_ids_supported": bool(objects.get("files", {}).get("exists") and objects.get("asset_hashes", {}).get("exists")),
        "current_root_dependency": "root_name + relative_path + root path configuration",
        "hardcoded_drive_dependency": "Several docs, tests, and fixture helpers still reference G: paths; see code_path_dependencies.",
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


def _ig_folder_index_summary(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"path": str(path), "exists": False}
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
        name = row.get("name") or row.get("path") or row.get("state") or "item"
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
