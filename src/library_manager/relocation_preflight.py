from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import time
from typing import Any, Iterable, Mapping, Sequence

from library_manager.config import AppConfig, LibraryRootConfig, load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import LibraryRepository, display_path
from library_manager.file_location import (
    CurrentFileLocationError,
    CurrentFileLocationResolver,
)
from library_manager.root_config import normalize_path_key
from library_manager.root_inventory import RootInventoryService
from library_manager.root_resolution import LibraryRootResolutionError, LibraryRootResolver


DEFAULT_REPORT_BASENAME = "relocation_preflight"
DEFAULT_SAMPLE_LIMIT = 25
DEFAULT_FILESYSTEM_CHECK_LIMIT = 25
DEFAULT_HASH_SAMPLE_LIMIT = 25
DEFAULT_LARGE_VALIDATION_THRESHOLD = 50_000
MAX_SAMPLE_LIMIT = 100
MAX_FILESYSTEM_CHECK_LIMIT = 250
MAX_HASH_SAMPLE_LIMIT = 250


@dataclass(frozen=True)
class RelocationPreviewRequest:
    new_base_path: str
    destination_files: list[str] = field(default_factory=list)
    destination_collisions: list[str] = field(default_factory=list)
    max_samples: int = DEFAULT_SAMPLE_LIMIT
    requested_root_ids: list[str] = field(default_factory=list)
    proposed_root_paths: dict[str, str] = field(default_factory=dict)
    filesystem_check_limit: int = DEFAULT_FILESYSTEM_CHECK_LIMIT
    hash_sample_limit: int = DEFAULT_HASH_SAMPLE_LIMIT
    verify_hashes: bool = False
    verify_all_hashes: bool = False
    large_validation_threshold: int = DEFAULT_LARGE_VALIDATION_THRESHOLD
    allow_large_validation: bool = False
    mode: str = "plan"


class RelocationService:
    def __init__(self, db: ReadOnlySQLite, config: AppConfig | None = None):
        self.db = db
        self.config = config or load_config()
        self.repo = LibraryRepository(db)
        self.root_inventory = RootInventoryService(self.repo, self.config)
        self.root_resolver = LibraryRootResolver(db, self.config)
        self.file_location_resolver = CurrentFileLocationResolver(db, self.config)

    def root_locations(self, root_id: str) -> dict[str, Any]:
        try:
            location_contract = self._root_location_contract(root_id)
        except LibraryRootResolutionError as exc:
            return self._blocked_root_location_contract(root_id, exc, locations=[])
        logical_root_id = str(location_contract["logical_root_id"])
        if self.db.table_exists("root_locations"):
            rows = self.db.fetch_all(
                """
                SELECT root_location_id, root_id, path, location_status, first_seen,
                       last_seen, notes
                FROM root_locations
                WHERE root_id = ?
                ORDER BY first_seen, root_location_id
                """,
                (logical_root_id,),
            )
        else:
            rows = []
        recorded_locations = [
            {
                **row,
                "recorded_location_status": row.get("location_status"),
                "path_role": "recorded_relocation_evidence",
                "authoritative_current": False,
            }
            for row in rows
        ]
        return {
            **location_contract,
            "locations": recorded_locations,
            "authoritative": False,
            "note": (
                "Recorded location rows and SQLite root paths are legacy, candidate, or diagnostic evidence. "
                "Only the proven configured root supplies the current physical path; production relocation is not implemented."
            ),
        }

    def relocation_readiness(self, root_id: str) -> dict[str, Any]:
        try:
            location_contract = self._root_location_contract(root_id)
        except LibraryRootResolutionError as exc:
            return self._blocked_root_location_contract(root_id, exc, exists=False)
        logical_root_id = str(location_contract["logical_root_id"])
        database_root_name = str(location_contract["database_root_name"])
        root = self._inventory_root(logical_root_id)
        if root is None:
            return {
                **location_contract,
                "exists": False,
                "status": "blocked",
                "ready_for_preview": False,
                "ready_for_apply": False,
                "blocked_reasons": ["Resolved root inventory evidence is unavailable."],
            }
        stable_checks = self._stable_id_checks(database_root_name)
        return {
            **location_contract,
            "exists": True,
            "file_counts": {
                "file_count": int(root.get("registered_file_count") or 0),
                "missing_count": int(root.get("relative_path_missing_count") or 0),
            },
            "stable_id_checks": stable_checks,
            "overlapping_root_relationships": self._overlap_relationships(),
            "ready_for_preview": True,
            "ready_for_apply": False,
            "notes": [
                "Preview resolves current paths from proven configuration + database root identity + relative_path.",
                "SQLite root paths and recorded location statuses remain non-authoritative evidence.",
                "Apply, rollback, production path updates, and filesystem moves are intentionally unavailable.",
            ],
        }

    def _root_location_contract(self, root_id: str) -> dict[str, Any]:
        resolved = self.root_resolver.resolve(
            root_id,
            require_database=True,
            require_enabled=False,
        )
        database_root_name = str(resolved.database_root_name or "")
        observed = next(
            (
                row
                for row in self.root_resolver.observed_database_roots()
                if str(row.get("database_root_name") or "") == database_root_name
            ),
            None,
        )
        configured_current_path = str(resolved.filesystem_root)
        database_root_path_evidence = (
            str(observed.get("path") or "").strip() or None
            if observed is not None
            else None
        )
        database_path_matches_configured_current = (
            normalize_path_key(database_root_path_evidence) == normalize_path_key(configured_current_path)
            if database_root_path_evidence is not None
            else None
        )
        warnings = list(resolved.warnings)
        if database_path_matches_configured_current is False:
            warnings.append(
                "SQLite root path evidence differs from the configured current physical root; "
                "the configured path remains authoritative after root-name identity proof."
            )
        return {
            "root_id": resolved.logical_root_id,
            "logical_root_id": resolved.logical_root_id,
            "display_name": resolved.display_name,
            "configured_database_root_name": resolved.configured_database_root_name,
            "database_root_name": resolved.database_root_name,
            "root_identity_proven": bool(resolved.database_mapping_proven),
            "database_mapping_proven": bool(resolved.database_mapping_proven),
            "current_resolution_available": True,
            "configured_current_path": configured_current_path,
            "current_filesystem_root": configured_current_path,
            "current_path": configured_current_path,
            "current_path_source": "configuration",
            "current_path_authoritative": True,
            "database_root_path_evidence": database_root_path_evidence,
            "database_path_evidence_role": "legacy_root_identity_evidence",
            "database_path_matches_configured_current": database_path_matches_configured_current,
            "database_root_evidence": (
                {
                    **dict(observed),
                    "path_role": "legacy_root_identity_evidence",
                    "authoritative_current": False,
                }
                if observed is not None
                else None
            ),
            "resolution_source": resolved.resolution_source,
            "status": "ok",
            "blocked_reasons": [],
            "validation_errors": [],
            "warnings": warnings,
        }

    def _blocked_root_location_contract(
        self,
        root_id: str,
        exc: LibraryRootResolutionError,
        **extra: Any,
    ) -> dict[str, Any]:
        return {
            "root_id": root_id,
            "logical_root_id": None,
            "display_name": None,
            "configured_database_root_name": None,
            "database_root_name": None,
            "root_identity_proven": False,
            "database_mapping_proven": False,
            "current_resolution_available": False,
            "configured_current_path": None,
            "current_filesystem_root": None,
            "current_path": None,
            "current_path_source": None,
            "current_path_authoritative": False,
            "database_root_path_evidence": None,
            "database_path_evidence_role": "legacy_root_identity_evidence",
            "database_path_matches_configured_current": None,
            "database_root_evidence": None,
            "resolution_source": None,
            "status": "blocked",
            "blocked_reasons": [str(exc)],
            "validation_errors": [exc.operator_dict()],
            "warnings": [],
            "authoritative": False,
            **extra,
        }

    def relocation_preview(self, root_id: str, request: RelocationPreviewRequest) -> dict[str, Any]:
        try:
            resolved = self.root_resolver.resolve(root_id, require_database=True, require_enabled=False)
        except LibraryRootResolutionError as exc:
            return {
                "root_id": root_id,
                "status": "blocked",
                "read_only": True,
                "database_written": False,
                "source_files_written": False,
                "blocked_reasons": [str(exc)],
                "validation_errors": [exc.operator_dict()],
                "samples": [],
            }
        logical_root_id = resolved.logical_root_id
        inventory = self.inventory(
            root_ids=[logical_root_id],
            proposed_root_paths={logical_root_id: request.new_base_path},
            sample_limit=request.max_samples,
            filesystem_check_limit=request.filesystem_check_limit,
            hash_sample_limit=request.hash_sample_limit,
            verify_hashes=request.verify_hashes,
            verify_all_hashes=request.verify_all_hashes,
            large_validation_threshold=request.large_validation_threshold,
            allow_large_validation=request.allow_large_validation,
            destination_path=None,
            mode=request.mode or "plan",
        )
        root = self._inventory_root(logical_root_id) or {}
        preview_samples = self._sample_locations(
            str(resolved.database_root_name),
            max(1, min(int(request.max_samples), MAX_SAMPLE_LIMIT)),
        )
        destination_set = {self._normalize_destination_text(item) for item in request.destination_files}
        collision_set = {self._normalize_destination_text(item) for item in request.destination_collisions}
        missing = 0
        collisions = 0
        samples: list[dict[str, Any]] = []
        for row in preview_samples:
            relative_path = str(row.get("relative_path") or "")
            proposed_absolute = str(PureWindowsPath(request.new_base_path) / relative_path)
            destination_key = self._normalize_destination_text(relative_path)
            destination_exists = destination_key in destination_set if destination_set else None
            destination_collision = destination_key in collision_set
            if destination_exists is False:
                missing += 1
            if destination_collision:
                collisions += 1
            samples.append(
                {
                    "file_id": row.get("file_id"),
                    "asset_id": row.get("asset_id"),
                    "old_absolute_path": row.get("absolute_path"),
                    "new_absolute_path": proposed_absolute,
                    "root_id": logical_root_id,
                    "logical_root_id": logical_root_id,
                    "database_root_name": resolved.database_root_name,
                    "root_name": resolved.database_root_name,
                    "relative_path": relative_path,
                    "display_path": display_path(logical_root_id, relative_path, proposed_absolute),
                    "destination_exists": destination_exists,
                    "destination_collision": destination_collision,
                }
            )
        warnings = list(inventory.get("warnings") or [])
        stable_checks = self._stable_id_checks(str(resolved.database_root_name))
        if destination_set:
            warnings.append("Destination existence was evaluated from supplied preview inventory only.")
        if collisions:
            warnings.append("Destination collisions were found in the supplied preview inventory.")
        if missing:
            warnings.append("Some sampled destination files were marked missing.")
        inventory.update(
            {
                "root_id": logical_root_id,
                "logical_root_id": logical_root_id,
                "database_root_name": resolved.database_root_name,
                "display_name": resolved.display_name,
                "exists": bool(root),
                "operation_type": "relocation_preview",
                "apply_enabled": False,
                "old_base_path": str(resolved.filesystem_root),
                "new_base_path": request.new_base_path,
                "sample_count": len(samples),
                "missing_destination_count": missing,
                "collision_count": collisions,
                "samples": samples,
                "stable_id_checks": stable_checks,
                "regenerates_absolute_paths": True,
                "preserves_relative_paths": True,
                "warnings": warnings,
            }
        )
        return inventory

    def validate_destination(self, root_id: str, request: RelocationPreviewRequest) -> dict[str, Any]:
        try:
            resolved = self.root_resolver.resolve(root_id, require_database=True, require_enabled=False)
        except LibraryRootResolutionError as exc:
            return {
                "root_id": root_id,
                "status": "blocked",
                "read_only": True,
                "database_written": False,
                "source_files_written": False,
                "blocked_reasons": [str(exc)],
                "validation_errors": [exc.operator_dict()],
            }
        logical_root_id = resolved.logical_root_id
        inventory = self.inventory(
            root_ids=[logical_root_id],
            proposed_root_paths={logical_root_id: request.new_base_path},
            sample_limit=request.max_samples,
            filesystem_check_limit=request.filesystem_check_limit,
            hash_sample_limit=request.hash_sample_limit,
            verify_hashes=request.verify_hashes,
            verify_all_hashes=request.verify_all_hashes,
            large_validation_threshold=request.large_validation_threshold,
            allow_large_validation=request.allow_large_validation,
            destination_path=request.new_base_path,
            mode="validate_destination",
        )
        inventory.update({
            "root_id": logical_root_id,
            "logical_root_id": logical_root_id,
            "database_root_name": resolved.database_root_name,
            "new_base_path": request.new_base_path,
            "valid_for_preview": True,
            "valid_for_apply": False,
            "missing_destination_count": inventory.get("destination_missing_count", 0),
            "collision_count": inventory.get("proposed_path_collision_count", 0),
            "warnings": inventory.get("warnings", []),
            "destination_exists": inventory.get("destination_exists"),
            "destination_validation_complete": inventory.get("destination_validation_complete"),
        })
        return inventory

    def inventory(
        self,
        *,
        root_ids: Sequence[str] | None = None,
        proposed_root_paths: Mapping[str, str] | None = None,
        sample_limit: int = DEFAULT_SAMPLE_LIMIT,
        filesystem_check_limit: int = DEFAULT_FILESYSTEM_CHECK_LIMIT,
        hash_sample_limit: int = DEFAULT_HASH_SAMPLE_LIMIT,
        verify_hashes: bool = False,
        verify_all_hashes: bool = False,
        large_validation_threshold: int = DEFAULT_LARGE_VALIDATION_THRESHOLD,
        allow_large_validation: bool = False,
        destination_path: str | None = None,
        mode: str = "plan",
    ) -> dict[str, Any]:
        generated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        sample_limit = max(1, min(int(sample_limit), MAX_SAMPLE_LIMIT))
        filesystem_check_limit = max(1, min(int(filesystem_check_limit), MAX_FILESYSTEM_CHECK_LIMIT))
        hash_sample_limit = max(1, min(int(hash_sample_limit), MAX_HASH_SAMPLE_LIMIT))
        requested_root_ids = _unique_text(root_ids or [])
        query_start = len(self.db.query_log)
        phase_timings: dict[str, float] = {}
        query_counts: dict[str, int] = {}

        phase_start = self._now()
        all_roots = self.root_inventory.list_roots()
        phase_timings["root_schema_inspection"] = self._elapsed_ms(phase_start)
        query_counts["root_schema_inspection"] = len(self.db.query_log) - query_start

        root_resolution_errors: list[str] = []
        root_resolution_validation_errors: list[dict[str, str]] = []
        if requested_root_ids:
            resolved_ids: list[str] = []
            for requested_root_id in requested_root_ids:
                try:
                    resolved_ids.append(
                        self.root_resolver.resolve(
                            requested_root_id,
                            require_database=True,
                            require_enabled=False,
                        ).logical_root_id
                    )
                except LibraryRootResolutionError as exc:
                    root_resolution_errors.append(str(exc))
                    root_resolution_validation_errors.append(exc.operator_dict())
            selected_roots = self._selected_roots(all_roots, resolved_ids)
        else:
            selected_roots = list(all_roots)
        root_ids_for_queries = [
            str(row.get("database_root_name"))
            for row in selected_roots
            if row.get("database_root_name")
        ]
        if requested_root_ids and (root_resolution_errors or not selected_roots):
            root_ids_for_queries = ["__no_such_root__"]

        phase_start = self._now()
        file_stats = self._file_stats(root_ids_for_queries)
        phase_timings["file_inventory"] = self._elapsed_ms(phase_start)
        query_counts["file_inventory"] = file_stats.pop("query_count", 0)

        phase_start = self._now()
        hash_stats = self._hash_stats(root_ids_for_queries)
        phase_timings["hash_inventory"] = self._elapsed_ms(phase_start)
        query_counts["hash_inventory"] = hash_stats.pop("query_count", 0)

        phase_start = self._now()
        overlap_relationships = self._overlap_relationships(selected_roots or None)
        phase_timings["overlap_analysis"] = self._elapsed_ms(phase_start)
        query_counts["overlap_analysis"] = 0

        phase_start = self._now()
        proposed_stats = self._proposed_paths(
            selected_roots,
            proposed_root_paths or {},
            sample_limit=sample_limit,
            filesystem_check_limit=filesystem_check_limit,
        )
        phase_timings["proposed_path_generation"] = self._elapsed_ms(phase_start)
        query_counts["proposed_path_generation"] = proposed_stats.pop("query_count", 0)

        phase_start = self._now()
        source_stats = self._source_checks(selected_roots, filesystem_check_limit)
        phase_timings["source_files_checks"] = self._elapsed_ms(phase_start)
        query_counts["source_files_checks"] = source_stats.pop("query_count", 0)
        validation_roots = []
        for root in selected_roots:
            root_key = str(root.get("database_root_name") or "")
            validation_roots.append({**root, **file_stats["per_root"].get(root_key, {}), **hash_stats["per_root"].get(root_key, {})})

        destination_stats = {
            "destination_exists": None,
            "destination_validation_requested": bool(destination_path),
            "destination_validation_complete": False,
            "destination_assessment_complete": False,
            "destination_assessment_is_sampled": False,
            "destination_checked_count": 0,
            "destination_missing_count": None,
            "destination_size_mismatch_count": None,
            "destination_unreadable_count": None,
            "destination_hash_checked_count": 0,
            "destination_hash_match_count": None,
            "destination_hash_mismatch_count": None,
            "destination_hash_unavailable_count": None,
            "validation_is_sampled": False,
            "processing_capped": False,
            "sample_rows": [],
            "sampled_missing_count": 0,
            "sampled_size_mismatch_count": 0,
            "sampled_unreadable_count": 0,
            "sampled_hash_checked_count": 0,
            "sampled_hash_match_count": 0,
            "sampled_hash_mismatch_count": 0,
            "sampled_hash_unavailable_count": 0,
            "query_count": 0,
            "destination_database_lookup_queries": 0,
            "destination_filesystem_checks_queries": 0,
            "destination_hash_lookup_queries": 0,
        }
        phase_timings["destination_database_lookup"] = 0.0
        phase_timings["destination_filesystem_checks"] = 0.0
        phase_timings["destination_hashing"] = 0.0
        phase_timings["destination_files_checks"] = 0.0
        query_counts["destination_database_lookup"] = 0
        query_counts["destination_filesystem_checks"] = 0
        query_counts["destination_hashing"] = 0
        query_counts["destination_files_checks"] = 0
        query_counts["destination_total"] = 0
        total_files = int(file_stats["registered_file_count"])
        full_validation_blocked = bool(destination_path and verify_all_hashes and total_files > large_validation_threshold and not allow_large_validation)
        invalid_hash_validation_combo = bool(verify_all_hashes and not verify_hashes)
        if invalid_hash_validation_combo:
            destination_stats = {
                **destination_stats,
                "blocked_reasons": [
                    "verify_all_hashes requires verify_hashes. Pass verify_hashes=true or --verify-hashes before requesting full hash validation."
                ],
            }
        elif destination_path:
            if full_validation_blocked:
                destination_stats = {
                    **destination_stats,
                    "blocked_reasons": [
                        f"Full validation would exceed the large_validation_threshold of {large_validation_threshold}; pass allow_large_validation to continue."
                    ],
                    "destination_validation_requested": True,
                }
            elif mode == "validate_destination" and len(selected_roots) != 1:
                destination_stats = {
                    **destination_stats,
                    "blocked_reasons": [
                        "Destination validation accepts exactly one logical root. Use plan mode for multi-root inventories."
                    ],
                    "destination_validation_requested": True,
                }
            else:
                phase_start = self._now()
                destination_stats = self._destination_validation(
                    validation_roots,
                    destination_path,
                    filesystem_check_limit=filesystem_check_limit,
                    hash_sample_limit=hash_sample_limit,
                    verify_hashes=verify_hashes,
                    verify_all_hashes=verify_all_hashes,
                    large_validation_threshold=large_validation_threshold,
                    allow_large_validation=allow_large_validation,
                )
                phase_timings["destination_database_lookup"] = float(destination_stats.pop("destination_database_lookup_ms", 0.0))
                phase_timings["destination_filesystem_checks"] = float(destination_stats.pop("destination_filesystem_checks_ms", 0.0))
                phase_timings["destination_hashing"] = float(destination_stats.pop("destination_hashing_ms", 0.0))
                phase_timings["destination_files_checks"] = phase_timings["destination_filesystem_checks"]
                query_counts["destination_database_lookup"] = int(destination_stats.pop("destination_database_lookup_queries", 0))
                query_counts["destination_filesystem_checks"] = int(destination_stats.pop("destination_filesystem_checks_queries", 0))
                query_counts["destination_hashing"] = int(destination_stats.pop("destination_hash_lookup_queries", 0))
                query_counts["destination_files_checks"] = query_counts["destination_filesystem_checks"]
                query_counts["destination_total"] = int(destination_stats.get("query_count") or 0)

        total_query_count = len(self.db.query_log) - query_start
        phase_timings["total"] = sum(phase_timings.values())

        exact_hash_valid_count = int(hash_stats["exact_hash_valid_count"])
        exact_hash_invalid_count = int(hash_stats["exact_hash_invalid_count"])
        exact_hash_missing_count = max(total_files - exact_hash_valid_count, 0)

        root_summaries: list[dict[str, Any]] = []
        for root in selected_roots:
            root_key = str(root.get("database_root_name") or "")
            logical_root_id = str(root.get("root_id") or "") or None
            proposed_location = (proposed_root_paths or {}).get(str(logical_root_id or ""))
            configured_current_path = root.get("configured_path")
            database_root_path_evidence = root.get("sqlite_path")
            root_identity_proven = bool(root.get("database_mapping_proven"))
            current_resolution_available = bool(root_identity_proven and configured_current_path)
            database_path_matches_configured_current = (
                normalize_path_key(str(database_root_path_evidence))
                == normalize_path_key(str(configured_current_path))
                if database_root_path_evidence and configured_current_path
                else None
            )
            root_summary = {
                **root,
                **file_stats["per_root"].get(root_key, {}),
                **hash_stats["per_root"].get(root_key, {}),
                **source_stats["per_root"].get(str(logical_root_id or ""), {}),
                **proposed_stats["per_root"].get(str(logical_root_id or ""), {}),
                "sample_rows": proposed_stats["sample_rows"].get(str(logical_root_id or ""), []),
                "source_samples": source_stats["sample_rows"].get(str(logical_root_id or ""), []),
                **self._stable_id_counts(root_key),
                "logical_root_id": logical_root_id,
                "database_root_name": root.get("database_root_name"),
                "root_identity_proven": root_identity_proven,
                "current_resolution_available": current_resolution_available,
                "configured_current_path": configured_current_path,
                "current_filesystem_root": configured_current_path if current_resolution_available else None,
                "current_path_source": "configuration" if current_resolution_available else None,
                "current_path_authoritative": current_resolution_available,
                "database_root_path_evidence": database_root_path_evidence,
                "database_path_evidence_role": "legacy_root_identity_evidence",
                "database_path_matches_configured_current": database_path_matches_configured_current,
                "proposed_filesystem_root": proposed_location,
                "identity_stable": bool(logical_root_id),
                "location_change_only": bool(logical_root_id and proposed_location),
            }
            root_summary.setdefault("root_id", logical_root_id)
            root_summary.setdefault("root_name", str(root.get("root_name") or ""))
            root_summary.setdefault("configured_path", root.get("configured_path"))
            root_summary.setdefault("sqlite_path", root.get("sqlite_path"))
            root_summary["proposed_path_count"] = int(root_summary.get("registered_file_count") or 0)
            root_summaries.append(root_summary)

        blocked_reasons: list[str] = []
        warnings: list[str] = []
        suggestions: list[str] = []
        if root_resolution_errors:
            blocked_reasons.extend(root_resolution_errors)
        elif requested_root_ids and not selected_roots:
            blocked_reasons.append("No matching logical roots were found for the requested root IDs.")
        unresolved_inventory_roots = [
            str(root.get("root_id") or root.get("database_root_name") or "unknown")
            for root in selected_roots
            if not root.get("database_root_name")
        ]
        if unresolved_inventory_roots:
            warnings.append(
                "Some configured roots have no unambiguous SQLite mapping and are reported without database-scoped evidence: "
                + ", ".join(unresolved_inventory_roots)
            )
        if file_stats["missing_relative_paths"]:
            warnings.append(f"{file_stats['missing_relative_paths']} registered files are missing relative_path values.")
        if file_stats["missing_root_names"]:
            warnings.append(f"{file_stats['missing_root_names']} registered files are missing root_name values.")
        if hash_stats["orphan_hash_rows"]:
            warnings.append(f"{hash_stats['orphan_hash_rows']} asset_hash rows are orphans.")
        if exact_hash_invalid_count:
            warnings.append(f"{exact_hash_invalid_count} asset_hash rows were invalid or failed validation.")
        if overlap_relationships:
            warnings.append("Nested configured roots may double count files unless the more specific child root is preferred.")
            suggestions.append("Use the most specific configured child root as the relocation unit whenever a parent contains it.")
        if destination_stats.get("destination_validation_requested") and not destination_stats.get("destination_exists"):
            blocked_reasons.append("Destination validation was requested but the destination path does not exist.")
        if destination_stats.get("blocked_reasons"):
            blocked_reasons.extend([str(reason) for reason in destination_stats.get("blocked_reasons") or []])
        if proposed_stats["inconsistent_mapping_count"]:
            warnings.append("At least one proposed child mapping does not preserve configured nesting.")

        status = "blocked" if blocked_reasons else "partially_available" if unresolved_inventory_roots else "ok"
        inventory = {
            "inventory_type": "relocation_preflight",
            "generated_at": generated_at,
            "mode": mode,
            "status": status,
            "read_only": True,
            "database_written": False,
            "source_files_written": False,
            "source_files_modified": False,
            "configured_root_count": len(self.config.library_roots),
            "observed_root_count": len([row for row in all_roots if row.get("observed_in_sqlite")]),
            "requested_root_ids": requested_root_ids or [str(row.get("root_id") or "") for row in all_roots if row.get("root_id")],
            "registered_file_count": total_files,
            "recorded_size_bytes": int(file_stats["recorded_size_bytes"]),
            "relative_path_present_count": int(file_stats["relative_path_present_count"]),
            "relative_path_missing_count": int(file_stats["missing_relative_paths"]),
            "exact_hash_valid_count": exact_hash_valid_count,
            "exact_hash_missing_count": exact_hash_missing_count,
            "exact_hash_invalid_count": exact_hash_invalid_count,
            "orphan_hash_rows": int(hash_stats["orphan_hash_rows"]),
            "exact_hash_algorithm_counts": hash_stats["algorithm_counts"],
            "source_assessment_complete": bool(source_stats["source_assessment_complete"]),
            "source_assessment_is_sampled": bool(source_stats["source_assessment_is_sampled"]),
            "source_checked_count": int(source_stats["source_checked_count"]),
            "source_check_count": int(source_stats["source_checked_count"]),
            "source_missing_count": source_stats["source_missing_count"],
            "sampled_source_missing_count": int(source_stats["sampled_source_missing_count"]),
            "source_unreadable_count": source_stats["source_unreadable_count"],
            "sampled_source_unreadable_count": int(source_stats["sampled_source_unreadable_count"]),
            "proposed_path_count": total_files,
            "collision_assessment_complete": bool(proposed_stats["collision_assessment_complete"]),
            "collision_assessment_is_sampled": bool(proposed_stats["collision_assessment_is_sampled"]),
            "collision_checked_count": int(proposed_stats["collision_checked_count"]),
            "proposed_path_collision_count": proposed_stats["proposed_path_collision_count"],
            "sampled_collision_count": proposed_stats["sampled_collision_count"],
            "case_collision_count": proposed_stats["case_collision_count"],
            "sampled_case_collision_count": proposed_stats["sampled_case_collision_count"],
            "containment_failure_count": int(proposed_stats["containment_failure_count"]),
            "overlapping_root_relationships": overlap_relationships,
            "overlapping_root_relationship_scope": proposed_stats.get("overlap_scope", "global"),
            "inconsistent_mapping_count": int(proposed_stats["inconsistent_mapping_count"]),
            "destination_exists": destination_stats.get("destination_exists"),
            "destination_validation_requested": destination_stats.get("destination_validation_requested"),
            "destination_validation_complete": destination_stats.get("destination_validation_complete"),
            "destination_assessment_complete": bool(destination_stats.get("destination_assessment_complete")),
            "destination_assessment_is_sampled": bool(destination_stats.get("destination_assessment_is_sampled")),
            "destination_checked_count": int(destination_stats.get("destination_checked_count") or 0),
            "destination_missing_count": destination_stats.get("destination_missing_count"),
            "destination_size_mismatch_count": destination_stats.get("destination_size_mismatch_count"),
            "destination_unreadable_count": destination_stats.get("destination_unreadable_count"),
            "destination_hash_checked_count": int(destination_stats.get("destination_hash_checked_count") or 0),
            "destination_hash_match_count": destination_stats.get("destination_hash_match_count"),
            "destination_hash_mismatch_count": destination_stats.get("destination_hash_mismatch_count"),
            "destination_hash_unavailable_count": destination_stats.get("destination_hash_unavailable_count"),
            "validation_is_sampled": bool(destination_stats.get("validation_is_sampled")),
            "processing_capped": bool(proposed_stats["processing_capped"] or source_stats["processing_capped"] or destination_stats.get("processing_capped")),
            "query_counts": {
                **query_counts,
                "total_preflight_queries": total_query_count,
                "total": total_query_count,
            },
            "timing_ms": phase_timings,
            "root_summaries": root_summaries,
            "sample_rows": proposed_stats["sample_rows"].get("global", [])[:sample_limit],
            "source_sample_rows": source_stats["sample_rows"].get("global", [])[:sample_limit],
            "destination_sample_rows": destination_stats.get("sample_rows", [])[:sample_limit],
            "blocked_reasons": blocked_reasons,
            "validation_errors": root_resolution_validation_errors,
            "warnings": warnings,
            "suggestions": suggestions,
            "schema_compatible": True,
            "file_id_generation_supported": True,
            "apply_enabled": False,
            "file_counts": {
                "registered": total_files,
                "with_relative_path": int(file_stats["relative_path_present_count"]),
                "missing_relative_path": int(file_stats["missing_relative_paths"]),
            },
            "stable_id_checks": {
                "file_ids_preserved": True,
                "relative_paths_preserved": True,
                "absolute_paths_regenerated": True,
                "ann_keys_by_stable_id": True,
                "face_embeddings_rows_for_root": sum(int(row.get("face_embeddings_rows_for_root") or 0) for row in root_summaries),
                "image_tags_rows_for_root": sum(int(row.get("image_tags_rows_for_root") or 0) for row in root_summaries),
                "asset_family_members_rows_for_root": sum(int(row.get("asset_family_members_rows_for_root") or 0) for row in root_summaries),
                "dataset_memberships_rows": sum(int(row.get("dataset_memberships_rows") or 0) for row in root_summaries),
                "tombstones_rows": sum(int(row.get("tombstones_rows") or 0) for row in root_summaries),
            },
            "destination_validation_complete": bool(destination_stats.get("destination_validation_complete")),
        }
        inventory.update(destination_stats)
        if inventory.get("blocked_reasons"):
            inventory["status"] = "blocked"
            inventory["destination_validation_complete"] = False
        return inventory

    def _root_row(self, root_id: str) -> dict[str, Any] | None:
        return self.root_inventory.get_root(root_id)

    def _inventory_root(self, root_id: str) -> dict[str, Any] | None:
        inventory = self.inventory(root_ids=[root_id], sample_limit=1, filesystem_check_limit=1)
        for row in inventory.get("root_summaries", []):
            if row.get("root_id") == root_id:
                return row
        return None

    def _selected_roots(self, roots: Sequence[dict[str, Any]], requested_root_ids: Sequence[str]) -> list[dict[str, Any]]:
        if not requested_root_ids:
            return list(roots)
        return [row for row in roots if str(row.get("root_id") or "") in requested_root_ids]

    def _file_stats(self, root_ids: Sequence[str]) -> dict[str, Any]:
        if not self.db.table_exists("files"):
            return {
                "registered_file_count": 0,
                "recorded_size_bytes": 0,
                "relative_path_present_count": 0,
                "missing_relative_paths": 0,
                "missing_root_names": 0,
                "per_root": {},
                "query_count": 0,
            }
        query_start = len(self.db.query_log)
        if root_ids:
            placeholders = ",".join("?" for _ in root_ids)
            rows = self.db.fetch_all(
                f"""
                SELECT root_name,
                       COUNT(*) AS file_count,
                       COALESCE(SUM(COALESCE(size_bytes, 0)), 0) AS recorded_size_bytes,
                       SUM(CASE WHEN relative_path IS NOT NULL AND TRIM(relative_path) <> '' THEN 1 ELSE 0 END) AS relative_path_present_count,
                       SUM(CASE WHEN relative_path IS NULL OR TRIM(relative_path) = '' THEN 1 ELSE 0 END) AS missing_relative_paths,
                       SUM(CASE WHEN root_name IS NULL OR TRIM(root_name) = '' THEN 1 ELSE 0 END) AS missing_root_names
                FROM files
                WHERE root_name IN ({placeholders})
                GROUP BY root_name
                ORDER BY root_name
                """,
                root_ids,
            )
        else:
            rows = self.db.fetch_all(
                """
                SELECT root_name,
                       COUNT(*) AS file_count,
                       COALESCE(SUM(COALESCE(size_bytes, 0)), 0) AS recorded_size_bytes,
                       SUM(CASE WHEN relative_path IS NOT NULL AND TRIM(relative_path) <> '' THEN 1 ELSE 0 END) AS relative_path_present_count,
                       SUM(CASE WHEN relative_path IS NULL OR TRIM(relative_path) = '' THEN 1 ELSE 0 END) AS missing_relative_paths,
                       SUM(CASE WHEN root_name IS NULL OR TRIM(root_name) = '' THEN 1 ELSE 0 END) AS missing_root_names
                FROM files
                GROUP BY root_name
                ORDER BY root_name
                """
            )
        per_root: dict[str, dict[str, Any]] = {}
        totals = {
            "registered_file_count": 0,
            "recorded_size_bytes": 0,
            "relative_path_present_count": 0,
            "missing_relative_paths": 0,
            "missing_root_names": 0,
            "per_root": per_root,
            "query_count": len(self.db.query_log) - query_start,
        }
        for row in rows:
            root_name = str(row.get("root_name") or "")
            payload = {
                "registered_file_count": int(row.get("file_count") or 0),
                "recorded_size_bytes": int(row.get("recorded_size_bytes") or 0),
                "relative_path_present_count": int(row.get("relative_path_present_count") or 0),
                "missing_relative_paths": int(row.get("missing_relative_paths") or 0),
                "missing_root_names": int(row.get("missing_root_names") or 0),
            }
            per_root[root_name] = payload
            totals["registered_file_count"] += payload["registered_file_count"]
            totals["recorded_size_bytes"] += payload["recorded_size_bytes"]
            totals["relative_path_present_count"] += payload["relative_path_present_count"]
            totals["missing_relative_paths"] += payload["missing_relative_paths"]
            totals["missing_root_names"] += payload["missing_root_names"]
        return totals

    def _hash_stats(self, root_ids: Sequence[str]) -> dict[str, Any]:
        if not self.db.object_exists("asset_hashes", ("table", "view")):
            return {
                "exact_hash_valid_count": 0,
                "exact_hash_invalid_count": 0,
                "orphan_hash_rows": 0,
                "algorithm_counts": [],
                "per_root": {},
                "query_count": 0,
            }
        query_start = len(self.db.query_log)
        root_clause = ""
        params: list[Any] = []
        if root_ids:
            placeholders = ",".join("?" for _ in root_ids)
            root_clause = f"AND (f.root_name IN ({placeholders}) OR f.file_id IS NULL)"
            params.extend(root_ids)
        valid_condition = self._valid_hash_sql("ah")
        summary_rows = self.db.fetch_all(
            f"""
            SELECT COALESCE(f.root_name, '<orphan>') AS root_name,
                   COUNT(*) AS hash_rows,
                   SUM(CASE WHEN {valid_condition} THEN 1 ELSE 0 END) AS valid_rows,
                   COUNT(DISTINCT CASE WHEN {valid_condition} THEN f.file_id END) AS valid_files,
                   SUM(CASE WHEN f.file_id IS NULL THEN 1 ELSE 0 END) AS orphan_rows,
                   SUM(CASE WHEN f.file_id IS NOT NULL AND NOT ({valid_condition}) THEN 1 ELSE 0 END) AS invalid_rows
            FROM asset_hashes ah
            LEFT JOIN files f ON f.file_id = ah.file_id
            WHERE 1=1 {root_clause}
            GROUP BY COALESCE(f.root_name, '<orphan>')
            ORDER BY root_name
            """,
            params,
        )
        algorithm_rows = self.db.fetch_all(
            f"""
            SELECT LOWER(ah.hash_algorithm) AS hash_algorithm,
                   COUNT(*) AS row_count,
                   COUNT(DISTINCT ah.file_id) AS distinct_files
            FROM asset_hashes ah
            LEFT JOIN files f ON f.file_id = ah.file_id
            WHERE {valid_condition} {root_clause}
            GROUP BY LOWER(ah.hash_algorithm)
            ORDER BY hash_algorithm
            """,
            params,
        )
        per_root: dict[str, dict[str, Any]] = {}
        exact_hash_valid_count = 0
        exact_hash_invalid_count = 0
        orphan_hash_rows = 0
        for row in summary_rows:
            root_name = str(row.get("root_name") or "")
            payload = {
                "exact_hash_rows": int(row.get("hash_rows") or 0),
                "exact_hash_valid_rows": int(row.get("valid_rows") or 0),
                "exact_hash_valid_count": int(row.get("valid_files") or 0),
                "exact_hash_invalid_count": int(row.get("invalid_rows") or 0),
                "orphan_hash_rows": int(row.get("orphan_rows") or 0),
            }
            per_root[root_name] = payload
            exact_hash_valid_count += payload["exact_hash_valid_count"]
            exact_hash_invalid_count += payload["exact_hash_invalid_count"]
            orphan_hash_rows += payload["orphan_hash_rows"]
        algorithm_counts = [dict(row) for row in algorithm_rows]
        return {
            "exact_hash_valid_count": exact_hash_valid_count,
            "exact_hash_invalid_count": exact_hash_invalid_count,
            "orphan_hash_rows": orphan_hash_rows,
            "algorithm_counts": algorithm_counts,
            "per_root": per_root,
            "query_count": len(self.db.query_log) - query_start,
        }

    def _overlap_relationships(self, roots: Sequence[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        relationships: list[dict[str, Any]] = []
        root_items = list(roots) if roots else [row for row in self.config.library_roots if row.enabled]
        for parent in root_items:
            parent_root_id = str(_mapping_get(parent, "root_id") or _mapping_get(parent, "root_name") or "")
            parent_root_name = str(_mapping_get(parent, "root_name") or parent_root_id)
            parent_path = str(_mapping_get(parent, "configured_path") or _mapping_get(parent, "sqlite_path") or _mapping_get(parent, "path") or "")
            parent_key = normalize_path_key(parent_path)
            for child in root_items:
                child_root_id = str(_mapping_get(child, "root_id") or _mapping_get(child, "root_name") or "")
                child_root_name = str(_mapping_get(child, "root_name") or child_root_id)
                child_path = str(_mapping_get(child, "configured_path") or _mapping_get(child, "sqlite_path") or _mapping_get(child, "path") or "")
                if child_root_id == parent_root_id:
                    continue
                child_key = normalize_path_key(child_path)
                if child_key == parent_key or child_key.startswith(parent_key.rstrip("\\/") + "\\"):
                    relationships.append(
                        {
                            "parent_root_id": parent_root_id,
                            "parent_root_name": parent_root_name,
                            "parent_path": parent_path,
                            "child_root_id": child_root_id,
                            "child_root_name": child_root_name,
                            "child_path": child_path,
                            "double_count_risk": True,
                            "nesting_preserved": True,
                            "canonical_relocation_unit": child_root_id,
                            "recommendation": f"Prefer {child_root_id!r} over {parent_root_id!r} when scanning this subtree.",
                        }
                    )
        return relationships

    def _proposed_paths(
        self,
        roots: Sequence[dict[str, Any]],
        proposed_root_paths: Mapping[str, str],
        *,
        sample_limit: int,
        filesystem_check_limit: int,
    ) -> dict[str, Any]:
        if not self.db.table_exists("files") or not roots:
            return {
                "proposed_path_count": 0,
                "proposed_path_collision_count": 0,
                "case_collision_count": 0,
                "sampled_collision_count": None,
                "sampled_case_collision_count": None,
                "containment_failure_count": 0,
                "inconsistent_mapping_count": 0,
                "collision_assessment_complete": True,
                "collision_assessment_is_sampled": False,
                "collision_checked_count": 0,
                "processing_capped": False,
                "sample_rows": {"global": []},
                "per_root": {},
                "query_count": 0,
                "overlap_scope": "global",
            }
        query_start = len(self.db.query_log)
        selected_roots = [
            (str(root.get("root_id") or ""), str(root.get("database_root_name") or ""), root)
            for root in roots
            if root.get("root_id") and root.get("database_root_name")
        ]
        proposed_bases = {
            root_id: str(proposed_root_paths.get(root_id) or root.get("configured_path") or "")
            for root_id, _database_root_name, root in selected_roots
        }
        per_root_samples: dict[str, list[dict[str, Any]]] = defaultdict(list)
        global_samples: list[dict[str, Any]] = []
        per_root_counts: dict[str, dict[str, Any]] = defaultdict(lambda: {"proposed_path_count": 0})
        containment_failure_count = 0
        collision_checked_count = 0
        processing_capped = False
        row_limit = max(1, min(int(sample_limit), int(filesystem_check_limit), MAX_SAMPLE_LIMIT))
        exact_counts: Counter[str] = Counter()
        exact_examples: dict[str, list[dict[str, Any]]] = defaultdict(list)
        case_groups: dict[str, set[str]] = defaultdict(set)
        case_examples: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for root_id, database_root_name, _root in selected_roots:
            rows = self.db.iter_all(
                """
                SELECT file_id, path AS absolute_path, root_name, relative_path, parent_folder, filename,
                       size_bytes, mtime_ns
                FROM files
                WHERE root_name = ?
                ORDER BY file_id
                """,
                (database_root_name,),
                batch_size=2048,
            )
            for row in rows:
                collision_checked_count += 1
                per_root_counts[root_id]["proposed_path_count"] += 1
                relative_path = str(row.get("relative_path") or "")
                if not self._is_safe_relative_path(relative_path):
                    containment_failure_count += 1
                    sample = {
                        "file_id": row.get("file_id"),
                        "root_id": root_id,
                        "logical_root_id": root_id,
                        "database_root_name": database_root_name,
                        "root_name": row.get("root_name") or database_root_name,
                        "relative_path": relative_path,
                        "absolute_path": row.get("absolute_path"),
                        "proposed_absolute_path": None,
                        "display_path": display_path(row.get("root_name"), relative_path, row.get("absolute_path")),
                        "containment_safe": False,
                    }
                    if len(global_samples) < sample_limit:
                        global_samples.append(sample)
                    if len(per_root_samples[root_id]) < sample_limit:
                        per_root_samples[root_id].append(sample)
                    continue
                base = proposed_bases.get(root_id, "")
                proposed_path = str(PureWindowsPath(base) / relative_path) if base else str(row.get("absolute_path") or "")
                exact_key = self._exact_destination_key(proposed_path)
                case_key = self._case_destination_key(proposed_path)
                exact_counts[exact_key] += 1
                case_groups[case_key].add(exact_key)
                sample = {
                    "file_id": row.get("file_id"),
                    "root_id": root_id,
                    "logical_root_id": root_id,
                    "database_root_name": database_root_name,
                    "root_name": row.get("root_name") or database_root_name,
                    "relative_path": relative_path,
                    "absolute_path": row.get("absolute_path"),
                    "proposed_absolute_path": proposed_path,
                    "display_path": display_path(row.get("root_name"), relative_path, proposed_path),
                    "exact_path_key": exact_key,
                    "case_path_key": case_key,
                }
                if len(global_samples) < sample_limit:
                    global_samples.append(sample)
                if len(per_root_samples[root_id]) < sample_limit:
                    per_root_samples[root_id].append(sample)
        exact_collision_count = sum(1 for value in exact_counts.values() if value > 1)
        case_collision_count = sum(1 for value in case_groups.values() if len(value) > 1)
        return {
            "proposed_path_count": sum(item["proposed_path_count"] for item in per_root_counts.values()),
            "proposed_path_collision_count": exact_collision_count,
            "sampled_collision_count": None,
            "case_collision_count": case_collision_count,
            "sampled_case_collision_count": None,
            "containment_failure_count": containment_failure_count,
            "inconsistent_mapping_count": self._inconsistent_mapping_count(proposed_bases),
            "processing_capped": processing_capped,
            "collision_assessment_complete": True,
            "collision_assessment_is_sampled": False,
            "collision_checked_count": collision_checked_count,
            "sample_rows": {"global": global_samples, **dict(per_root_samples)},
            "per_root": per_root_counts,
            "query_count": len(self.db.query_log) - query_start,
            "overlap_scope": "selected" if roots else "global",
        }

    def _source_checks(self, roots: Sequence[dict[str, Any]], filesystem_check_limit: int) -> dict[str, Any]:
        if not self.db.table_exists("files") or not roots:
            return {
                "source_assessment_complete": True,
                "source_assessment_is_sampled": False,
                "source_checked_count": 0,
                "source_missing_count": 0,
                "sampled_source_missing_count": 0,
                "source_unreadable_count": 0,
                "sampled_source_unreadable_count": 0,
                "processing_capped": False,
                "sample_rows": {"global": []},
                "per_root": {},
                "query_count": 0,
            }
        query_start = len(self.db.query_log)
        row_limit = max(1, min(int(filesystem_check_limit), MAX_FILESYSTEM_CHECK_LIMIT))
        per_root_samples: dict[str, list[dict[str, Any]]] = defaultdict(list)
        global_samples: list[dict[str, Any]] = []
        per_root_counts: dict[str, dict[str, Any]] = defaultdict(lambda: {"source_check_count": 0})
        source_check_count = 0
        source_missing_count = 0
        source_unreadable_count = 0
        processing_capped = False
        for root in roots:
            root_id = str(root.get("root_id") or "")
            database_root_name = str(root.get("database_root_name") or "")
            if not root_id or not database_root_name:
                continue
            rows = self.db.fetch_all(
                """
                SELECT file_id, path AS absolute_path, root_name, relative_path, parent_folder, filename,
                       size_bytes, mtime_ns
                FROM files
                WHERE root_name = ?
                ORDER BY file_id
                LIMIT ?
                """,
                (database_root_name, row_limit + 1),
            )
            if len(rows) > row_limit:
                processing_capped = True
                rows = rows[:row_limit]
            location_batch = self.file_location_resolver.resolve_file_ids_with_errors(
                [int(row["file_id"]) for row in rows]
            )
            for row in rows:
                filesystem_path: Path | None = None
                resolution_error: dict[str, str] | None = None
                file_id = int(row["file_id"])
                current = location_batch.locations.get(file_id)
                current_error = location_batch.errors.get(file_id)
                try:
                    if current_error is not None:
                        raise current_error
                    if current is None:
                        raise CurrentFileLocationError(
                            "unknown_file_id",
                            f"No registered file exists for file_id {file_id}.",
                        )
                    filesystem_path = current.path
                    with self.file_location_resolver.open_resolved(current):
                        readable = bool(os.access(filesystem_path, os.R_OK))
                    exists = True
                except CurrentFileLocationError as exc:
                    exists = False
                    readable = False
                    resolution_error = exc.operator_dict()
                if resolution_error and resolution_error["code"] == "missing_file":
                    source_missing_count += 1
                elif resolution_error or not readable:
                    source_unreadable_count += 1
                source_check_count += 1
                per_root_counts[root_id]["source_check_count"] += 1
                sample = {
                    "file_id": row.get("file_id"),
                    "root_id": root_id,
                    "logical_root_id": root_id,
                    "database_root_name": database_root_name,
                    "root_name": row.get("root_name") or database_root_name,
                    "relative_path": row.get("relative_path"),
                    "absolute_path": row.get("absolute_path"),
                    "filesystem_checked_path": str(filesystem_path) if filesystem_path else None,
                    "location_resolution_error": resolution_error,
                    "exists": exists,
                    "readable": readable,
                    "display_path": display_path(row.get("root_name"), row.get("relative_path"), row.get("absolute_path")),
                }
                per_root_samples[root_id].append(sample)
                if len(global_samples) < row_limit:
                    global_samples.append(sample)
        return {
            "source_assessment_complete": not processing_capped,
            "source_assessment_is_sampled": processing_capped,
            "source_checked_count": source_check_count,
            "source_missing_count": None if processing_capped else source_missing_count,
            "sampled_source_missing_count": source_missing_count,
            "source_unreadable_count": None if processing_capped else source_unreadable_count,
            "sampled_source_unreadable_count": source_unreadable_count,
            "processing_capped": processing_capped,
            "sample_rows": {"global": global_samples, **per_root_samples},
            "per_root": per_root_counts,
            "query_count": len(self.db.query_log) - query_start,
        }

    def _destination_validation(
        self,
        roots: Sequence[dict[str, Any]],
        destination_path: str,
        *,
        filesystem_check_limit: int,
        hash_sample_limit: int,
        verify_hashes: bool,
        verify_all_hashes: bool,
        large_validation_threshold: int,
        allow_large_validation: bool,
    ) -> dict[str, Any]:
        query_start = len(self.db.query_log)
        candidate_count = sum(int(root.get("registered_file_count") or 0) for root in roots)
        destination_root = Path(destination_path)
        destination_exists = destination_root.exists()
        verify_hashes = bool(verify_hashes or verify_all_hashes)
        row_limit = candidate_count if verify_all_hashes else max(1, min(int(filesystem_check_limit), MAX_FILESYSTEM_CHECK_LIMIT))
        hash_sample_limit = max(1, min(int(hash_sample_limit), MAX_HASH_SAMPLE_LIMIT))
        if verify_all_hashes and candidate_count > large_validation_threshold and not allow_large_validation:
            return {
                "destination_exists": destination_exists,
                "destination_validation_requested": True,
                "destination_validation_complete": False,
                "destination_assessment_complete": False,
                "destination_assessment_is_sampled": False,
                "destination_checked_count": 0,
                "destination_missing_count": None,
                "destination_size_mismatch_count": None,
                "destination_unreadable_count": None,
                "destination_containment_failure_count": 0,
                "destination_hash_checked_count": 0,
                "destination_hash_match_count": None,
                "destination_hash_mismatch_count": None,
                "destination_hash_unavailable_count": None,
                "validation_is_sampled": False,
                "processing_capped": True,
                "sample_rows": [],
                "sampled_missing_count": 0,
                "sampled_size_mismatch_count": 0,
                "sampled_unreadable_count": 0,
                "sampled_containment_failure_count": 0,
                "sampled_hash_checked_count": 0,
                "sampled_hash_match_count": 0,
                "sampled_hash_mismatch_count": 0,
                "sampled_hash_unavailable_count": 0,
                "query_count": len(self.db.query_log) - query_start,
                "destination_database_lookup_ms": 0.0,
                "destination_filesystem_checks_ms": 0.0,
                "destination_hashing_ms": 0.0,
                "destination_database_lookup_queries": 0,
                "destination_filesystem_checks_queries": 0,
                "destination_hash_lookup_queries": 0,
                "blocked_reasons": [
                    f"Full validation would exceed the large_validation_threshold of {large_validation_threshold}; pass allow_large_validation to continue."
                ],
            }
        if not destination_exists:
            return {
                "destination_exists": False,
                "destination_validation_requested": True,
                "destination_validation_complete": False,
                "destination_assessment_complete": False,
                "destination_assessment_is_sampled": False,
                "destination_checked_count": 0,
                "destination_missing_count": None,
                "destination_size_mismatch_count": None,
                "destination_unreadable_count": None,
                "destination_containment_failure_count": 0,
                "destination_hash_checked_count": 0,
                "destination_hash_match_count": None,
                "destination_hash_mismatch_count": None,
                "destination_hash_unavailable_count": None,
                "validation_is_sampled": False,
                "processing_capped": False,
                "sample_rows": [],
                "sampled_missing_count": 0,
                "sampled_size_mismatch_count": 0,
                "sampled_unreadable_count": 0,
                "sampled_containment_failure_count": 0,
                "sampled_hash_checked_count": 0,
                "sampled_hash_match_count": 0,
                "sampled_hash_mismatch_count": 0,
                "sampled_hash_unavailable_count": 0,
                "query_count": len(self.db.query_log) - query_start,
                "destination_database_lookup_ms": 0.0,
                "destination_filesystem_checks_ms": 0.0,
                "destination_hashing_ms": 0.0,
                "destination_database_lookup_queries": 0,
                "destination_filesystem_checks_queries": 0,
                "destination_hash_lookup_queries": 0,
            }

        if len(roots) != 1:
            return {
                "destination_exists": destination_exists,
                "destination_validation_requested": True,
                "destination_validation_complete": False,
                "destination_assessment_complete": False,
                "destination_assessment_is_sampled": False,
                "destination_checked_count": 0,
                "destination_missing_count": None,
                "destination_size_mismatch_count": None,
                "destination_unreadable_count": None,
                "destination_containment_failure_count": 0,
                "destination_hash_checked_count": 0,
                "destination_hash_match_count": None,
                "destination_hash_mismatch_count": None,
                "destination_hash_unavailable_count": None,
                "validation_is_sampled": False,
                "processing_capped": False,
                "sample_rows": [],
                "sampled_missing_count": 0,
                "sampled_size_mismatch_count": 0,
                "sampled_unreadable_count": 0,
                "sampled_containment_failure_count": 0,
                "sampled_hash_checked_count": 0,
                "sampled_hash_match_count": 0,
                "sampled_hash_mismatch_count": 0,
                "sampled_hash_unavailable_count": 0,
                "query_count": len(self.db.query_log) - query_start,
                "destination_database_lookup_ms": 0.0,
                "destination_filesystem_checks_ms": 0.0,
                "destination_hashing_ms": 0.0,
                "destination_database_lookup_queries": 0,
                "destination_filesystem_checks_queries": 0,
                "destination_hash_lookup_queries": 0,
                "blocked_reasons": [
                    "Destination validation accepts exactly one logical root. Use plan mode for multi-root inventories."
                ],
            }

        root = roots[0]
        root_id = str(root.get("root_id") or "")
        database_root_name = str(root.get("database_root_name") or "")
        sample_limit = max(1, min(int(filesystem_check_limit), MAX_SAMPLE_LIMIT))
        file_sql = """
            SELECT file_id, path AS absolute_path, root_name, relative_path, parent_folder, filename,
                   size_bytes, mtime_ns
            FROM files
            WHERE root_name = ?
            ORDER BY file_id
        """
        offset = 0
        destination_database_lookup_queries = 0
        destination_filesystem_checks_queries = 0
        destination_hash_lookup_queries = 0
        destination_database_lookup_ms = 0.0
        destination_filesystem_checks_ms = 0.0
        destination_hashing_ms = 0.0
        destination_checked_count = 0
        destination_missing_count = 0
        destination_size_mismatch_count = 0
        destination_unreadable_count = 0
        destination_containment_failure_count = 0
        hash_checked_count = 0
        hash_match_count = 0
        hash_mismatch_count = 0
        hash_unavailable_count = 0
        processing_capped = False
        sample_rows: list[dict[str, Any]] = []
        global_samples: list[dict[str, Any]] = []
        per_root_samples: dict[str, list[dict[str, Any]]] = defaultdict(list)
        hash_budget = hash_sample_limit if verify_hashes and not verify_all_hashes else None
        complete_rows = True

        while True:
            batch_limit = row_limit + 1 if not verify_all_hashes else max(1, min(512, row_limit))
            phase = self._now()
            rows = self.db.fetch_all(f"{file_sql} LIMIT ? OFFSET ?", (database_root_name, batch_limit, offset))
            destination_database_lookup_ms += self._elapsed_ms(phase)
            destination_database_lookup_queries += 1
            if not rows:
                break
            if not verify_all_hashes and len(rows) > row_limit:
                processing_capped = True
                complete_rows = False
                rows = rows[:row_limit]
            if verify_all_hashes and len(rows) < batch_limit:
                complete_rows = True
            hash_candidates: list[dict[str, Any]] = []
            for row in rows:
                relative_path = str(row.get("relative_path") or "")
                sample = {
                    "file_id": row.get("file_id"),
                    "root_id": root_id,
                    "logical_root_id": root_id,
                    "database_root_name": database_root_name,
                    "root_name": row.get("root_name") or database_root_name,
                    "relative_path": relative_path,
                    "source_absolute_path": row.get("absolute_path"),
                    "destination_absolute_path": None,
                    "exists": False,
                    "readable": False,
                    "size_matches": False,
                    "containment_safe": False,
                    "display_path": display_path(row.get("root_name"), relative_path, None),
                }
                if not self._is_safe_relative_path(relative_path):
                    destination_containment_failure_count += 1
                    destination_unreadable_count += 1
                    hash_unavailable_count += 1 if verify_hashes else 0
                    sample_rows.append(sample)
                    if len(global_samples) < sample_limit:
                        global_samples.append(sample)
                    if len(per_root_samples[root_id]) < sample_limit:
                        per_root_samples[root_id].append(sample)
                    destination_checked_count += 1
                    continue

                destination_file = destination_root / relative_path
                fs_phase = self._now()
                try:
                    exists = destination_file.exists()
                    is_regular = destination_file.is_file() if exists else False
                    readable = bool(exists and is_regular and os.access(destination_file, os.R_OK))
                    stat_info = destination_file.stat() if readable else None
                except OSError:
                    exists = False
                    is_regular = False
                    readable = False
                    stat_info = None
                destination_filesystem_checks_ms += self._elapsed_ms(fs_phase)
                size_matches = bool(readable and stat_info and int(row.get("size_bytes") or 0) == stat_info.st_size)
                if not exists:
                    destination_missing_count += 1
                elif not readable:
                    destination_unreadable_count += 1
                elif not size_matches:
                    destination_size_mismatch_count += 1
                destination_checked_count += 1
                sample.update(
                    {
                        "destination_absolute_path": str(destination_file),
                        "exists": exists,
                        "readable": readable,
                        "size_matches": size_matches,
                        "containment_safe": True,
                        "display_path": display_path(row.get("root_name"), relative_path, str(destination_file)),
                    }
                )
                sample_rows.append(sample)
                if len(global_samples) < sample_limit:
                    global_samples.append(sample)
                if len(per_root_samples[root_id]) < sample_limit:
                    per_root_samples[root_id].append(sample)

                if verify_hashes:
                    if readable and size_matches:
                        hash_candidates.append(
                            {
                                "file_id": row.get("file_id"),
                                "destination_file": destination_file,
                            }
                        )
                    else:
                        hash_unavailable_count += 1

            if verify_hashes and hash_candidates:
                if hash_budget is not None and hash_budget <= 0:
                    processing_capped = True
                    complete_rows = False
                    hash_unavailable_count += len(hash_candidates)
                else:
                    candidate_ids = [int(item["file_id"]) for item in hash_candidates]
                    query_phase = self._now()
                    query_before = len(self.db.query_log)
                    expected_rows = self._expected_sha256_rows(candidate_ids)
                    destination_database_lookup_ms += self._elapsed_ms(query_phase)
                    query_delta = len(self.db.query_log) - query_before
                    destination_hash_lookup_queries += query_delta
                    destination_database_lookup_queries += query_delta
                    for candidate in hash_candidates:
                        if hash_budget is not None and hash_budget <= 0:
                            processing_capped = True
                            complete_rows = False
                            hash_unavailable_count += 1
                            continue
                        expected = expected_rows.get(int(candidate["file_id"]))
                        if expected is None:
                            hash_unavailable_count += 1
                            continue
                        expected_hash = _normalize_text(expected.get("content_hash"))
                        if not _is_valid_sha256(expected_hash):
                            hash_unavailable_count += 1
                            continue
                        try:
                            hash_phase = self._now()
                            actual_hash = _sha256_file(Path(str(candidate["destination_file"])))
                            destination_hashing_ms += self._elapsed_ms(hash_phase)
                        except (FileNotFoundError, PermissionError, OSError):
                            hash_unavailable_count += 1
                            continue
                        hash_checked_count += 1
                        if hash_budget is not None:
                            hash_budget -= 1
                        if actual_hash.lower() == expected_hash.lower():
                            hash_match_count += 1
                        else:
                            hash_mismatch_count += 1

            if not verify_all_hashes:
                break
            offset += len(rows)
            if len(rows) < batch_limit:
                break

        destination_assessment_complete = complete_rows and destination_checked_count == candidate_count
        hash_validation_complete = (not verify_hashes) or verify_all_hashes
        destination_validation_complete = destination_assessment_complete and hash_validation_complete

        return {
            "destination_exists": True,
            "destination_validation_requested": True,
            "destination_validation_complete": destination_validation_complete,
            "destination_assessment_complete": destination_assessment_complete,
            "destination_assessment_is_sampled": not destination_assessment_complete,
            "destination_checked_count": destination_checked_count,
            "destination_missing_count": destination_missing_count if destination_assessment_complete else None,
            "destination_size_mismatch_count": destination_size_mismatch_count if destination_assessment_complete else None,
            "destination_unreadable_count": destination_unreadable_count if destination_assessment_complete else None,
            "destination_containment_failure_count": destination_containment_failure_count,
            "destination_hash_checked_count": hash_checked_count,
            "destination_hash_match_count": hash_match_count if destination_validation_complete else None,
            "destination_hash_mismatch_count": hash_mismatch_count if destination_validation_complete else None,
            "destination_hash_unavailable_count": hash_unavailable_count if destination_validation_complete else None,
            "validation_is_sampled": not destination_validation_complete,
            "processing_capped": processing_capped,
            "sample_rows": global_samples,
            "sampled_missing_count": destination_missing_count,
            "sampled_size_mismatch_count": destination_size_mismatch_count,
            "sampled_unreadable_count": destination_unreadable_count,
            "sampled_containment_failure_count": destination_containment_failure_count,
            "sampled_hash_checked_count": hash_checked_count,
            "sampled_hash_match_count": hash_match_count,
            "sampled_hash_mismatch_count": hash_mismatch_count,
            "sampled_hash_unavailable_count": hash_unavailable_count,
            "query_count": len(self.db.query_log) - query_start,
            "destination_database_lookup_ms": destination_database_lookup_ms,
            "destination_filesystem_checks_ms": destination_filesystem_checks_ms,
            "destination_hashing_ms": destination_hashing_ms,
            "destination_database_lookup_queries": destination_database_lookup_queries,
            "destination_filesystem_checks_queries": destination_filesystem_checks_queries,
            "destination_hash_lookup_queries": destination_hash_lookup_queries,
        }

    def _stable_id_checks(self, root_id: str) -> dict[str, Any]:
        checks: dict[str, Any] = {
            "file_ids_preserved": True,
            "relative_paths_preserved": True,
            "absolute_paths_regenerated": True,
            "ann_keys_by_stable_id": True,
        }
        tables = {
            "face_embeddings": "file_id",
            "image_tags": "file_id",
            "asset_family_members": "file_id",
            "dataset_memberships": None,
            "tombstones": None,
        }
        for table, column in tables.items():
            if not self.db.table_exists(table):
                checks[f"{table}_available"] = False
                continue
            if column == "file_id" and self.db.table_exists("files"):
                row = self.db.fetch_one(
                    f"""
                    SELECT COUNT(*) AS count
                    FROM {table} t
                    JOIN files f ON f.file_id = t.file_id
                    WHERE f.root_name = ?
                    """,
                    (root_id,),
                )
                checks[f"{table}_rows_for_root"] = int(row["count"] or 0)
            else:
                row = self.db.fetch_one(f"SELECT COUNT(*) AS count FROM {table}")
                checks[f"{table}_rows"] = int(row["count"] or 0)
        return checks

    def _stable_id_counts(self, root_id: str) -> dict[str, Any]:
        return self._stable_id_checks(root_id)

    def _sample_locations(self, root_id: str, limit: int) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), MAX_SAMPLE_LIMIT))
        if not self.db.table_exists("files"):
            return []
        return self.db.fetch_all(
            """
            SELECT file_id, NULL AS asset_id, path AS absolute_path, relative_path
            FROM files
            WHERE root_name = ?
            ORDER BY file_id
            LIMIT ?
            """,
            (root_id, limit),
        )

    def _inconsistent_mapping_count(self, proposed_bases: Mapping[str, str]) -> int:
        count = 0
        roots = {root.root_id: root for root in self.config.library_roots}
        for parent in roots.values():
            parent_key = normalize_path_key(parent.path)
            parent_base = proposed_bases.get(parent.root_id)
            for child in roots.values():
                if child.root_id == parent.root_id:
                    continue
                child_key = normalize_path_key(child.path)
                if not (child_key == parent_key or child_key.startswith(parent_key.rstrip("\\/") + "\\")):
                    continue
                child_base = proposed_bases.get(child.root_id)
                if not parent_base or not child_base:
                    continue
                if not self._path_contains(parent_base, child_base):
                    count += 1
        return count

    def _path_contains(self, parent_path: str, child_path: str) -> bool:
        parent_key = normalize_path_key(parent_path)
        child_key = normalize_path_key(child_path)
        return child_key == parent_key or child_key.startswith(parent_key.rstrip("\\/") + "\\")

    def _selected_destination_key(self, value: str) -> str:
        return normalize_path_key(value)

    def _normalize_destination_text(self, value: str) -> str:
        return normalize_path_key(value)

    def _root_row(self, root_id: str) -> dict[str, Any] | None:
        return self.root_inventory.get_root(root_id)

    def _inventory_root(self, root_id: str) -> dict[str, Any] | None:
        inventory = self.inventory(root_ids=[root_id], sample_limit=1, filesystem_check_limit=1)
        for row in inventory.get("root_summaries", []):
            if row.get("root_id") == root_id:
                return row
        return None

    def _now(self) -> float:
        return time.perf_counter()

    def _elapsed_ms(self, start: float) -> float:
        return (time.perf_counter() - start) * 1000.0

    def _valid_hash_sql(self, alias: str) -> str:
        text = f"TRIM({alias}.content_hash)"
        return (
            f"{alias}.hash_algorithm IS NOT NULL AND LOWER({alias}.hash_algorithm) = 'sha256' AND "
            f"{alias}.content_hash IS NOT NULL AND {text} <> '' AND length({text}) = 64 AND "
            f"{text} NOT GLOB '*[^0-9A-Fa-f]*' AND LOWER(COALESCE({alias}.status, '')) = 'ok'"
        )

    def _is_safe_relative_path(self, relative_path: str) -> bool:
        text = str(relative_path or "").strip()
        if not text:
            return False
        path = PureWindowsPath(text)
        if path.is_absolute() or path.drive or path.root:
            return False
        return all(part != ".." for part in path.parts)

    def _exact_destination_key(self, value: str) -> str:
        return os.path.normpath(str(PureWindowsPath(str(value))))

    def _case_destination_key(self, value: str) -> str:
        return normalize_path_key(value)

    def _expected_sha256_rows(self, file_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        if not file_ids or not self.db.object_exists("asset_hashes", ("table", "view")):
            return {}
        rows_by_file: dict[int, dict[str, Any]] = {}
        unique_ids = [int(file_id) for file_id in dict.fromkeys(int(file_id) for file_id in file_ids)]
        chunk_size = 250
        for start in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[start : start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.db.fetch_all(
                f"""
                SELECT file_id, hash_algorithm, content_hash, size_bytes, source_mtime_ns, processed_at, status, error
                FROM asset_hashes
                WHERE file_id IN ({placeholders})
                  AND LOWER(hash_algorithm) = 'sha256'
                  AND LOWER(COALESCE(status, '')) = 'ok'
                  AND content_hash IS NOT NULL
                  AND TRIM(content_hash) <> ''
                  AND length(TRIM(content_hash)) = 64
                  AND TRIM(content_hash) NOT GLOB '*[^0-9A-Fa-f]*'
                ORDER BY file_id
                """,
                chunk,
            )
            for row in rows:
                rows_by_file[int(row["file_id"])] = row
        return rows_by_file


def collect_inventory(
    db: ReadOnlySQLite,
    *,
    config: AppConfig | None = None,
    root_ids: Sequence[str] | None = None,
    proposed_root_paths: Mapping[str, str] | None = None,
    sample_limit: int = DEFAULT_SAMPLE_LIMIT,
    filesystem_check_limit: int = DEFAULT_FILESYSTEM_CHECK_LIMIT,
    hash_sample_limit: int = DEFAULT_HASH_SAMPLE_LIMIT,
    verify_hashes: bool = False,
    verify_all_hashes: bool = False,
    large_validation_threshold: int = DEFAULT_LARGE_VALIDATION_THRESHOLD,
    allow_large_validation: bool = False,
    destination_path: str | None = None,
    mode: str = "plan",
) -> dict[str, Any]:
    service = RelocationService(db, config=config)
    return service.inventory(
        root_ids=root_ids,
        proposed_root_paths=proposed_root_paths,
        sample_limit=sample_limit,
        filesystem_check_limit=filesystem_check_limit,
        hash_sample_limit=hash_sample_limit,
        verify_hashes=verify_hashes,
        verify_all_hashes=verify_all_hashes,
        large_validation_threshold=large_validation_threshold,
        allow_large_validation=allow_large_validation,
        destination_path=destination_path,
        mode=mode,
    )


def render_markdown(inventory: dict[str, Any]) -> str:
    lines = ["# Relocation Preflight", ""]
    lines.append("## Summary")
    lines.append("")
    for key in (
        "status",
        "mode",
        "configured_root_count",
        "observed_root_count",
        "registered_file_count",
        "recorded_size_bytes",
        "exact_hash_valid_count",
        "exact_hash_missing_count",
        "exact_hash_invalid_count",
        "proposed_path_count",
        "collision_assessment_complete",
        "collision_assessment_is_sampled",
        "proposed_path_collision_count",
        "sampled_collision_count",
        "case_collision_count",
        "sampled_case_collision_count",
        "containment_failure_count",
        "source_assessment_complete",
        "source_assessment_is_sampled",
        "source_checked_count",
        "sampled_source_missing_count",
        "sampled_source_unreadable_count",
        "destination_assessment_complete",
        "destination_assessment_is_sampled",
        "destination_checked_count",
        "destination_missing_count",
        "destination_size_mismatch_count",
        "destination_unreadable_count",
        "destination_containment_failure_count",
        "destination_hash_checked_count",
        "destination_hash_unavailable_count",
    ):
        if key in inventory:
            lines.append(f"- {key}: `{inventory.get(key)}`")
    for section in ("blocked_reasons", "warnings", "suggestions"):
        items = inventory.get(section) or []
        if items:
            lines.append("")
            lines.append(f"## {section.replace('_', ' ').title()}")
            for item in items:
                lines.append(f"- {item}")
    if inventory.get("overlapping_root_relationships"):
        lines.append("")
        lines.append("## Overlapping Roots")
        lines.append("| parent | child | risk |")
        lines.append("| --- | --- | --- |")
        for row in inventory.get("overlapping_root_relationships", []):
            lines.append(f"| `{row.get('parent_root_id')}` | `{row.get('child_root_id')}` | `{row.get('double_count_risk')}` |")
    if inventory.get("root_summaries"):
        lines.append("")
        lines.append("## Root Summaries")
        lines.append("| root | files | bytes | rel paths | hashes |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for row in inventory.get("root_summaries", []):
            lines.append(
                f"| `{row.get('root_id')}` | `{row.get('registered_file_count', 0)}` | `{row.get('recorded_size_bytes', 0)}` | `{row.get('relative_path_present_count', 0)}` | `{row.get('exact_hash_valid_count', 0)}` |"
            )
    if inventory.get("sample_rows"):
        lines.append("")
        lines.append("## Sample Proposed Paths")
        lines.append("| file_id | root | relative_path | proposed_path |")
        lines.append("| --- | --- | --- | --- |")
        for row in inventory.get("sample_rows", [])[:10]:
            lines.append(
                f"| `{row.get('file_id')}` | `{row.get('root_id')}` | `{row.get('relative_path')}` | `{row.get('proposed_absolute_path')}` |"
            )
    return "\n".join(lines).rstrip() + "\n"


def write_report(inventory: dict[str, Any], output_path: str | os.PathLike[str], output_format: str = "md") -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if output_format == "json":
        path.write_text(json.dumps(inventory, indent=2, sort_keys=True, ensure_ascii=True, default=str) + "\n", encoding="utf-8")
    else:
        path.write_text(render_markdown(inventory), encoding="utf-8")
    return path


def infer_report_format(output_path: str | os.PathLike[str], explicit_format: str | None = None) -> str:
    if explicit_format:
        return explicit_format
    if Path(output_path).suffix.lower() == ".json":
        return "json"
    return "md"


def _unique_text(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))


def _is_valid_sha256(content_hash: str) -> bool:
    text = _normalize_text(content_hash)
    return len(text) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in text)


def _sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_text(value: Any) -> str:
    return str(value).strip() if value not in (None, "") else ""


def _mapping_get(value: Any, key: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(key)
    return getattr(value, key, None)
