from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
import hashlib
import os
from pathlib import Path
import stat
from typing import Any, Mapping, Sequence

from library_manager.asset_identity import (
    ASSET_IDENTITY_TABLE,
    inspect_asset_identity_schema,
    plan_asset_identity_backfill,
    read_asset_identities,
    validate_asset_id,
)
from library_manager.config import AppConfig, load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.path_identity import (
    PathIdentityError,
    RelativePathIdentity,
    canonical_absolute_path_key,
    canonicalize_relative_path,
    join_root_relative_exact,
    path_is_equal_or_beneath,
    relative_path_query_variants,
)
from library_manager.relocation_compare import inspect_comparison_root
from library_manager.root_resolution import (
    LibraryRootResolutionError,
    LibraryRootResolver,
    ResolvedLibraryRoot,
)


VALID_HASH_STATUSES = frozenset({"ok", "ready", "verified"})
WINDOWS_REPARSE_ATTRIBUTE = 0x400
HASH_MATCH_SAMPLE_LIMIT = 100


@dataclass(frozen=True)
class LocationSpec:
    root_id: str
    relative_path: str
    physical_root_override: str | None = None
    observed_asset_id: str | None = None
    observed_sha256: str | None = None
    source_identifiers: tuple[tuple[str, str], ...] = ()

    def normalized(self) -> "LocationSpec":
        root_id = str(self.root_id or "").strip()
        if not root_id:
            raise ValueError("Location root_id is required.")
        relative = canonicalize_relative_path(self.relative_path).canonical_path
        physical_override = None
        if self.physical_root_override not in (None, ""):
            candidate = Path(str(self.physical_root_override))
            if not candidate.is_absolute():
                raise ValueError("A physical root override must be an absolute path.")
            physical_override = str(candidate)
        observed_asset_id = None
        if self.observed_asset_id not in (None, ""):
            observed_asset_id = validate_asset_id(self.observed_asset_id)
        observed_sha256 = _normalize_sha256(self.observed_sha256)
        identifiers: list[tuple[str, str]] = []
        for namespace, value in self.source_identifiers:
            namespace_text = str(namespace or "").strip()
            value_text = str(value or "").strip()
            if not namespace_text or not value_text:
                raise ValueError("Source identifiers require nonempty namespace and value.")
            identifiers.append((namespace_text, value_text))
        return LocationSpec(
            root_id=root_id,
            relative_path=relative,
            physical_root_override=physical_override,
            observed_asset_id=observed_asset_id,
            observed_sha256=observed_sha256,
            source_identifiers=tuple(sorted(set(identifiers))),
        )


@dataclass(frozen=True)
class AssetReconciliationRequest:
    destination: LocationSpec
    file_id: int | None = None
    asset_id: str | None = None
    source: LocationSpec | None = None
    verify_sha256: bool = False

    def normalized(self) -> "AssetReconciliationRequest":
        file_id = None
        if self.file_id is not None:
            file_id = int(self.file_id)
            if file_id <= 0:
                raise ValueError("file_id must be greater than zero.")
        asset_id = None
        if self.asset_id not in (None, ""):
            asset_id = validate_asset_id(self.asset_id)
        return AssetReconciliationRequest(
            destination=self.destination.normalized(),
            file_id=file_id,
            asset_id=asset_id,
            source=self.source.normalized() if self.source is not None else None,
            verify_sha256=bool(self.verify_sha256),
        )


class AssetLocationReconciliationService:
    """Classify one observed/proposed asset-location change without mutation."""

    def __init__(self, db: ReadOnlySQLite, config: AppConfig | None = None, *, lookup_only: bool = False):
        self.db = db
        self.lookup_only = lookup_only
        self.config = config or load_config()
        self.root_resolver = LibraryRootResolver(db, self.config)
        self.workflow_resolver = self._load_workflow_resolver()

    def preview(self, request: AssetReconciliationRequest) -> dict[str, Any]:
        query_start = len(self.db.query_log)
        try:
            normalized = request.normalized()
        except (TypeError, ValueError, PathIdentityError) as exc:
            return self._blocked_result(
                "invalid_request",
                str(exc),
                query_start=query_start,
            )

        if not self.db.is_query_only():
            return self._blocked_result(
                "query_only_unproven",
                "SQLite query_only mode could not be proven.",
                query_start=query_start,
            )

        schema = inspect_asset_identity_schema(self.db)
        identity_ready = bool(schema.get("lookup_ready" if self.lookup_only else "schema_ready"))
        warnings: list[str] = []
        conflicts: list[dict[str, Any]] = []
        evidence: list[dict[str, Any]] = []
        possible_matches: list[dict[str, Any]] = []
        possible_match_count = 0
        possible_matches_truncated = False
        classifications: list[str] = []

        if schema.get("table_exists") and not identity_ready:
            plan = plan_asset_identity_backfill(self.db)
            if int(plan.get("duplicate_asset_id_count") or 0):
                classifications.append("duplicate_asset_id")
                conflicts.append(
                    {
                        "code": "duplicate_asset_id",
                        "message": "The database contains duplicate asset-ID evidence.",
                        "count": int(plan["duplicate_asset_id_count"]),
                    }
                )
        else:
            plan = None

        observed_ids = {
            value
            for value in (
                normalized.source.observed_asset_id if normalized.source else None,
                normalized.destination.observed_asset_id,
            )
            if value
        }
        if len(observed_ids) > 1:
            classifications.append("embedded_database_id_mismatch")
            conflicts.append(
                {
                    "code": "observed_asset_id_conflict",
                    "message": "Source and destination observations carry different asset IDs.",
                    "asset_ids": sorted(observed_ids),
                }
            )
        if normalized.asset_id and any(
            observed_id != normalized.asset_id for observed_id in observed_ids
        ):
            classifications.append("embedded_database_id_mismatch")
            conflicts.append(
                {
                    "code": "requested_observed_asset_id_mismatch",
                    "message": "The requested and observed asset IDs differ.",
                    "requested_asset_id": normalized.asset_id,
                    "observed_asset_ids": sorted(observed_ids),
                }
            )

        selected_row, selector_errors = self._select_file(
            normalized,
            schema_ready=identity_ready,
            observed_ids=observed_ids,
        )
        conflicts.extend(selector_errors)
        if selector_errors:
            classifications.append(
                "duplicate_asset_id"
                if any(row.get("code") == "duplicate_asset_id" for row in selector_errors)
                else "embedded_database_id_mismatch"
            )

        selected_file_id = int(selected_row["file_id"]) if selected_row is not None else None
        identities = (
            read_asset_identities(self.db, [selected_file_id], lookup_only=self.lookup_only)
            if selected_file_id is not None and identity_ready
            else {}
        )
        selected_asset_id = identities.get(selected_file_id) if selected_file_id is not None else None
        requested_asset_id = normalized.asset_id
        if (
            requested_asset_id
            and selected_asset_id
            and requested_asset_id != selected_asset_id
        ):
            classifications.append("embedded_database_id_mismatch")
            conflicts.append(
                {
                    "code": "selector_asset_id_mismatch",
                    "message": "The requested asset_id does not belong to the selected file_id.",
                    "requested_asset_id": requested_asset_id,
                    "database_asset_id": selected_asset_id,
                }
            )

        for observed_id in sorted(observed_ids):
            if selected_asset_id and observed_id != selected_asset_id:
                classifications.append("embedded_database_id_mismatch")
                conflicts.append(
                    {
                        "code": "embedded_database_id_mismatch",
                        "message": "Observed and database asset IDs differ.",
                        "observed_asset_id": observed_id,
                        "database_asset_id": selected_asset_id,
                    }
                )

        if selected_row is not None and selected_asset_id is None:
            classifications.append("missing_asset_id")
            warnings.append(
                "The selected legacy file has no usable immutable asset identity; no identity was allocated."
            )
        elif selected_asset_id:
            evidence.append(
                {
                    "kind": "database_asset_id",
                    "strength": "identity",
                    "file_id": selected_file_id,
                    "asset_id": selected_asset_id,
                }
            )

        recorded_spec, recorded_resolution_error = self._recorded_location_spec(selected_row)
        if recorded_resolution_error:
            warnings.append(recorded_resolution_error)
        source_spec = normalized.source or recorded_spec

        source_location = (
            self._resolve_and_inspect_location(source_spec, verify_sha256=normalized.verify_sha256)
            if source_spec is not None
            else self._unavailable_location("No source location was supplied or reconstructable.")
        )
        destination_location = self._resolve_and_inspect_location(
            normalized.destination,
            verify_sha256=normalized.verify_sha256,
        )
        hash_files_read = int(source_location.get("sha256_computed") is True) + int(
            destination_location.get("sha256_computed") is True
        )
        if hash_files_read > 2:
            raise AssertionError("Asset reconciliation may hash at most the source/destination pair.")

        if source_location.get("status") in {"unsafe", "reparse", "special", "unstable", "unreadable"}:
            classifications.append("filesystem_evidence_unavailable")
            conflicts.append(
                {
                    "code": "source_filesystem_evidence_unavailable",
                    "message": str(source_location.get("reason") or "Source filesystem evidence is unsafe."),
                }
            )
        if destination_location.get("status") in {"unsafe", "reparse", "special", "unstable", "unreadable"}:
            classifications.append("filesystem_evidence_unavailable")
            conflicts.append(
                {
                    "code": "destination_filesystem_evidence_unavailable",
                    "message": str(
                        destination_location.get("reason")
                        or "Destination filesystem evidence is unsafe."
                    ),
                }
            )

        destination_occupants: list[dict[str, Any]] = []
        destination_root_name = destination_location.get("database_root_name")
        if destination_root_name:
            destination_identity = canonicalize_relative_path(
                normalized.destination.relative_path
            )
            destination_occupants = self._lookup_files_at_location(
                str(destination_root_name),
                destination_identity,
            )
        elif destination_location.get("status") == "regular_file":
            warnings.append(
                "The destination logical root has no proven SQLite mapping; registered occupancy is unproven."
            )

        occupant_ids = [int(row["file_id"]) for row in destination_occupants]
        occupant_asset_ids = (
            read_asset_identities(self.db, occupant_ids, lookup_only=self.lookup_only)
            if occupant_ids and identity_ready
            else {}
        )
        destination_other_rows = [
            row
            for row in destination_occupants
            if selected_file_id is None or int(row["file_id"]) != selected_file_id
        ]
        if destination_other_rows:
            classifications.append("destination_occupied_registered_asset")
            conflicts.append(
                {
                    "code": "destination_occupied_registered_asset",
                    "message": "The destination logical path is registered to another file.",
                    "occupants": [
                        {
                            "file_id": int(row["file_id"]),
                            "asset_id": occupant_asset_ids.get(int(row["file_id"])),
                            "root_name": row.get("root_name"),
                            "relative_path": row.get("relative_path"),
                        }
                        for row in destination_other_rows
                    ],
                }
            )

        stored_hashes, invalid_stored_hash_rows = self._stored_sha256(
            [file_id for file_id in [selected_file_id, *occupant_ids] if file_id is not None]
        )
        if invalid_stored_hash_rows:
            warnings.append(
                f"{len(invalid_stored_hash_rows)} malformed stored SHA-256 "
                "rows were ignored as unusable evidence."
            )
            evidence.append(
                {
                    "kind": "invalid_stored_sha256",
                    "strength": "unusable",
                    "rows": invalid_stored_hash_rows,
                }
            )
        selected_hash_values = stored_hashes.get(selected_file_id, set()) if selected_file_id else set()
        if len(selected_hash_values) > 1:
            classifications.append("asset_id_content_conflict")
            conflicts.append(
                {
                    "code": "conflicting_stored_sha256",
                    "message": "The selected file has more than one valid stored SHA-256 value.",
                }
            )
        selected_stored_hash = next(iter(selected_hash_values), None)

        source_observed_hash = (
            normalized.source.observed_sha256 if normalized.source else None
        )
        destination_observed_hash = normalized.destination.observed_sha256
        source_hash = source_location.get("sha256") or source_observed_hash
        destination_hash = (
            destination_location.get("sha256") or destination_observed_hash
        )
        same_asset_id_claimed = bool(
            selected_asset_id or requested_asset_id or observed_ids
        )
        conflicting_hash_values = {
            value
            for value in (
                source_location.get("sha256"),
                source_observed_hash,
                destination_location.get("sha256"),
                destination_observed_hash,
                selected_stored_hash,
            )
            if value
        }
        if same_asset_id_claimed and len(conflicting_hash_values) > 1:
            classifications.append("asset_id_content_conflict")
            conflicts.append(
                {
                    "code": "asset_id_content_conflict",
                    "message": "The same asset ID is associated with conflicting exact content evidence.",
                }
            )

        if destination_hash:
            hash_match_result = self._files_matching_sha256(destination_hash)
            hash_matches = hash_match_result["rows"]
            possible_match_count = int(hash_match_result["count"])
            possible_matches_truncated = bool(hash_match_result["truncated"])
            match_identities = (
                read_asset_identities(
                    self.db,
                    [int(row["file_id"]) for row in hash_matches],
                    lookup_only=self.lookup_only,
                )
                if hash_matches and identity_ready
                else {}
            )
            possible_matches = [
                {
                    "file_id": int(row["file_id"]),
                    "asset_id": match_identities.get(int(row["file_id"])),
                    "root_name": row.get("root_name"),
                    "relative_path": row.get("relative_path"),
                    "match_basis": "exact_sha256",
                }
                for row in hash_matches
            ]
            if possible_match_count:
                evidence.append(
                    {
                        "kind": "exact_sha256",
                        "strength": "corroborating_not_identity",
                        "sha256": destination_hash,
                        "matching_file_count": possible_match_count,
                        "matching_file_ids": [
                            int(row["file_id"]) for row in hash_matches
                        ],
                        "sample_limit": HASH_MATCH_SAMPLE_LIMIT,
                        "sample_truncated": possible_matches_truncated,
                    }
                )

        source_present = source_location.get("status") == "regular_file"
        destination_present = destination_location.get("status") == "regular_file"
        same_physical_location = bool(
            source_location.get("absolute_path_key")
            and source_location.get("absolute_path_key")
            == destination_location.get("absolute_path_key")
        ) or self._same_physical_file(source_location, destination_location)
        destination_claims_selected_id = bool(
            selected_asset_id
            and normalized.destination.observed_asset_id == selected_asset_id
        )
        destination_hash_matches_selected = bool(
            selected_stored_hash
            and destination_hash
            and destination_hash == selected_stored_hash
        )
        pair_hash_matches = bool(
            source_hash
            and destination_hash
            and source_hash == destination_hash
        )
        source_identifiers_match = self._source_identifiers_match(
            normalized.source,
            normalized.destination,
        )

        if not self._has_blocking_classification(classifications):
            if selected_row is not None:
                if same_physical_location and (source_present or destination_present):
                    classifications.append("same_asset_recorded_location")
                elif source_present and destination_present:
                    if destination_claims_selected_id:
                        classifications.append("copy_or_duplicate_candidate")
                    elif destination_hash_matches_selected or pair_hash_matches:
                        classifications.extend(
                            [
                                "copy_or_duplicate_candidate",
                                "possible_exact_hash_match",
                            ]
                        )
                    elif source_identifiers_match:
                        classifications.append("weak_evidence_candidate")
                    else:
                        classifications.append("destination_occupied_unregistered")
                        conflicts.append(
                            {
                                "code": "destination_occupied_unregistered",
                                "message": (
                                    "A distinct destination file exists without "
                                    "registered or immutable-ID evidence tying it "
                                    "to the selected asset."
                                ),
                            }
                        )
                elif not source_present and destination_present:
                    if destination_claims_selected_id:
                        classifications.append("existing_asset_move_candidate")
                    elif destination_hash_matches_selected or pair_hash_matches:
                        classifications.append("possible_exact_hash_match")
                    elif source_identifiers_match:
                        classifications.append("weak_evidence_candidate")
                    elif not destination_occupants:
                        classifications.append("destination_occupied_unregistered")
                        conflicts.append(
                            {
                                "code": "destination_occupied_unregistered",
                                "message": (
                                    "The proposed location is occupied, but its "
                                    "identity cannot be tied safely to the selected asset."
                                ),
                            }
                        )
                    else:
                        classifications.append("weak_evidence_candidate")
                elif source_present and not destination_present:
                    classifications.append("weak_evidence_candidate")
                    warnings.append(
                        "The selected asset remains at the source, but the "
                        "distinct proposed destination is not present; no move was observed."
                    )
                else:
                    classifications.append("filesystem_evidence_unavailable")
            elif destination_present:
                if (
                    source_present
                    and normalized.source is not None
                    and normalized.source.observed_asset_id
                    and normalized.source.observed_asset_id
                    == normalized.destination.observed_asset_id
                ):
                    classifications.append("copy_or_duplicate_candidate")
                elif source_present and pair_hash_matches:
                    classifications.extend(
                        [
                            "copy_or_duplicate_candidate",
                            "possible_exact_hash_match",
                        ]
                    )
                elif possible_match_count:
                    classifications.append(
                        "ambiguous_exact_hash_matches"
                        if possible_match_count > 1
                        else "possible_exact_hash_match"
                    )
                elif source_identifiers_match:
                    classifications.append("weak_evidence_candidate")
                else:
                    classifications.append("unregistered_file")
            else:
                classifications.append("filesystem_evidence_unavailable")

        source_workflow = source_location.get("workflow") or self._workflow_unconfigured()
        destination_workflow = (
            destination_location.get("workflow") or self._workflow_unconfigured()
        )
        transition = self._classify_workflow_transition(
            source_workflow,
            destination_workflow,
        )

        unique_classifications = list(dict.fromkeys(classifications))
        primary = self._primary_classification(unique_classifications)
        blocked = self._has_blocking_classification(unique_classifications)
        if blocked:
            status = "blocked"
            decision_certainty = "blocked"
        elif primary == "same_asset_recorded_location":
            status = "ok"
            decision_certainty = "database_identity_and_filesystem_evidence"
        else:
            status = "review_required"
            decision_certainty = "candidate"

        cached_path = selected_row.get("path") if selected_row is not None else None
        result = {
            **self._invariants(),
            "status": status,
            "primary_classification": primary,
            "classifications": unique_classifications,
            "decision_certainty": decision_certainty,
            "identity": {
                "schema_ready": bool(schema.get("schema_ready")),
                "lookup_ready": bool(schema.get("lookup_ready")),
                "migration_required": bool(schema.get("migration_required")),
                "file_id": selected_file_id,
                "asset_id": selected_asset_id,
                "requested_asset_id": requested_asset_id,
                "identity_missing": bool(selected_row is not None and selected_asset_id is None),
                "identity_plan": plan,
            },
            "recorded_location": (
                {
                    "database_root_name": selected_row.get("root_name"),
                    "relative_path": selected_row.get("relative_path"),
                    "legacy_cached_absolute_path": cached_path,
                    "cached_absolute_path_used_for_filesystem_decisions": False,
                }
                if selected_row is not None
                else None
            ),
            "source": self._public_location(source_location),
            "destination": self._public_location(destination_location),
            "destination_occupants": [
                {
                    "file_id": int(row["file_id"]),
                    "asset_id": occupant_asset_ids.get(int(row["file_id"])),
                    "root_name": row.get("root_name"),
                    "relative_path": row.get("relative_path"),
                }
                for row in destination_occupants
            ],
            "workflow_transition": transition,
            "evidence": evidence,
            "possible_matches": possible_matches,
            "possible_match_count": possible_match_count,
            "possible_matches_truncated": possible_matches_truncated,
            "conflicts": conflicts,
            "warnings": warnings,
            "hashing": {
                "requested": normalized.verify_sha256,
                "files_read": hash_files_read,
                "maximum_files": 2,
            },
            "query_count": len(self.db.query_log) - query_start,
        }
        return result

    def _select_file(
        self,
        request: AssetReconciliationRequest,
        *,
        schema_ready: bool,
        observed_ids: set[str],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        errors: list[dict[str, Any]] = []
        by_file = self._lookup_file_by_id(request.file_id) if request.file_id else None
        lookup_asset_id = request.asset_id
        if lookup_asset_id is None and len(observed_ids) == 1:
            lookup_asset_id = next(iter(observed_ids))
        by_asset_rows = (
            self._lookup_files_by_asset_id(lookup_asset_id)
            if schema_ready and lookup_asset_id
            else []
        )
        if len(by_asset_rows) > 1:
            errors.append(
                {
                    "code": "duplicate_asset_id",
                    "message": "More than one database file is linked to the same asset ID.",
                }
            )
            return by_file, errors
        by_asset = by_asset_rows[0] if by_asset_rows else None
        if by_file is not None and by_asset is not None and int(by_file["file_id"]) != int(
            by_asset["file_id"]
        ):
            errors.append(
                {
                    "code": "selector_mismatch",
                    "message": "file_id and asset_id identify different database rows.",
                }
            )
            return by_file, errors
        if request.file_id is not None and by_file is None:
            errors.append(
                {
                    "code": "unknown_file_id",
                    "message": f"No registered file exists for file_id {request.file_id}.",
                }
            )
        return by_file or by_asset, errors

    def _recorded_location_spec(
        self,
        selected_row: Mapping[str, Any] | None,
    ) -> tuple[LocationSpec | None, str | None]:
        if selected_row is None:
            return None, None
        database_root_name = str(selected_row.get("root_name") or "")
        logical_root_id = self.root_resolver.database_to_logical_map().get(
            database_root_name
        )
        if not logical_root_id:
            return (
                None,
                "The recorded database root has no proven configured logical-root mapping.",
            )
        try:
            relative = canonicalize_relative_path(
                selected_row.get("relative_path")
            ).canonical_path
        except PathIdentityError as exc:
            return None, f"The recorded relative path is unsafe: {exc}"
        return (
            LocationSpec(
                root_id=logical_root_id,
                relative_path=relative,
            ),
            None,
        )

    def _resolve_and_inspect_location(
        self,
        spec: LocationSpec,
        *,
        verify_sha256: bool,
    ) -> dict[str, Any]:
        try:
            resolved = self.root_resolver.resolve(
                spec.root_id,
                require_database=False,
                require_enabled=False,
            )
        except LibraryRootResolutionError as exc:
            return {
                "status": "unsafe",
                "reason": str(exc),
                "root_id": spec.root_id,
                "relative_path": spec.relative_path,
                "validation_error": exc.operator_dict(),
                "workflow": self._workflow_resolution(
                    spec.root_id,
                    spec.relative_path,
                ),
            }
        physical_root = Path(
            spec.physical_root_override
            if spec.physical_root_override is not None
            else resolved.filesystem_root
        )
        result = self._inspect_location(
            physical_root,
            canonicalize_relative_path(spec.relative_path),
            verify_sha256=verify_sha256,
        )
        result.update(
            {
                "root_id": resolved.logical_root_id,
                "display_name": resolved.display_name,
                "database_root_name": resolved.database_root_name,
                "database_mapping_proven": resolved.database_mapping_proven,
                "relative_path": spec.relative_path,
                "physical_root": str(physical_root),
                "physical_root_override": spec.physical_root_override is not None,
                "observed_asset_id": spec.observed_asset_id,
                "observed_sha256": spec.observed_sha256,
                "source_identifiers": [
                    {"namespace": namespace, "value": value}
                    for namespace, value in spec.source_identifiers
                ],
                "workflow": self._workflow_resolution(
                    resolved.logical_root_id,
                    spec.relative_path,
                ),
            }
        )
        return result

    def _inspect_location(
        self,
        physical_root: Path,
        relative: RelativePathIdentity,
        *,
        verify_sha256: bool,
    ) -> dict[str, Any]:
        root_safety = inspect_comparison_root(physical_root)
        if not root_safety.get("containment_safe"):
            return {
                "status": "unsafe",
                "reason": root_safety.get("blocked_reason")
                or "Physical root safety could not be proven.",
                "absolute_path": str(join_root_relative_exact(physical_root, relative.filesystem_path)),
                "absolute_path_key": canonical_absolute_path_key(
                    join_root_relative_exact(physical_root, relative.filesystem_path)
                ),
                "root_safety": root_safety,
                "sha256": None,
                "sha256_computed": False,
            }
        root = Path(str(root_safety["lexical_path"]))
        candidate = join_root_relative_exact(root, relative.filesystem_path)
        base = {
            "absolute_path": str(candidate),
            "absolute_path_key": canonical_absolute_path_key(candidate),
            "root_safety": root_safety,
            "sha256": None,
            "sha256_computed": False,
        }
        if not path_is_equal_or_beneath(candidate, root):
            return {
                **base,
                "status": "unsafe",
                "reason": "The reconstructed path escapes its approved physical root.",
            }
        try:
            details = self._lstat_candidate(root, candidate)
        except FileNotFoundError:
            return {**base, "status": "missing", "reason": "The path does not exist."}
        except RuntimeError:
            return {
                **base,
                "status": "reparse",
                "reason": "The path traverses or is a reparse point.",
            }
        except (PermissionError, OSError) as exc:
            return {
                **base,
                "status": "unreadable",
                "reason": f"Filesystem evidence could not be read: {type(exc).__name__}.",
            }
        if _is_reparse_stat(details):
            return {
                **base,
                "status": "reparse",
                "reason": "The path traverses or is a reparse point.",
            }
        if stat.S_ISDIR(details.st_mode):
            return {
                **base,
                "status": "special",
                "entry_type": "directory",
                "reason": "The location is occupied by a directory.",
            }
        if not stat.S_ISREG(details.st_mode):
            return {
                **base,
                "status": "special",
                "entry_type": "special",
                "reason": "The location is not a regular file.",
            }
        try:
            after = os.lstat(candidate)
        except (FileNotFoundError, PermissionError, OSError):
            return {
                **base,
                "status": "unstable",
                "reason": "The file changed while its evidence was inspected.",
            }
        if not _same_stat_evidence(details, after):
            return {
                **base,
                "status": "unstable",
                "reason": "The file changed while its evidence was inspected.",
            }
        result = {
            **base,
            "status": "regular_file",
            "reason": None,
            "entry_type": "file",
            "size_bytes": int(after.st_size),
            "mtime_ns": int(after.st_mtime_ns),
            "ctime_ns": int(after.st_ctime_ns),
            "device": int(after.st_dev),
            "inode": int(after.st_ino),
        }
        if verify_sha256:
            try:
                result["sha256"] = self._hash_stable_regular_file(
                    candidate,
                    root,
                    after,
                )
                result["sha256_computed"] = True
            except (FileNotFoundError, PermissionError, OSError, RuntimeError):
                result.update(
                    {
                        "status": "unstable",
                        "reason": "The file changed or became unsafe while hashing.",
                        "sha256": None,
                        "sha256_computed": False,
                    }
                )
        return result

    def _lstat_candidate(self, root: Path, candidate: Path) -> os.stat_result:
        relative_parts = candidate.relative_to(root).parts
        current = root
        for index, part in enumerate(relative_parts):
            current = current / part
            details = os.lstat(current)
            if _is_reparse_stat(details):
                raise RuntimeError("reparse point")
            if index < len(relative_parts) - 1 and not stat.S_ISDIR(details.st_mode):
                raise OSError("A parent component is not a directory.")
        return os.lstat(candidate)

    def _hash_stable_regular_file(
        self,
        path: Path,
        root: Path,
        expected: os.stat_result,
    ) -> str:
        before = self._lstat_candidate(root, path)
        if not stat.S_ISREG(before.st_mode) or not _same_stat_evidence(expected, before):
            raise RuntimeError("File evidence changed before hashing.")
        descriptor = os.open(
            path,
            os.O_RDONLY | int(getattr(os, "O_BINARY", 0) or 0),
        )
        try:
            opened = os.fstat(descriptor)
            if not _same_stat_evidence(before, opened):
                raise RuntimeError("File evidence changed before descriptor validation.")
            digest = hashlib.sha256()
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
            after_handle = os.fstat(descriptor)
            if not _same_stat_evidence(opened, after_handle):
                raise RuntimeError("File evidence changed while hashing.")
        finally:
            os.close(descriptor)
        after_path = self._lstat_candidate(root, path)
        if not _same_stat_evidence(after_handle, after_path):
            raise RuntimeError("File path changed after hashing.")
        return digest.hexdigest()

    def _lookup_file_by_id(self, file_id: int | None) -> dict[str, Any] | None:
        if file_id is None or not self.db.table_exists("files"):
            return None
        return self.db.fetch_one(
            """
            SELECT file_id, path, root_name, relative_path, filename,
                   size_bytes, mtime_ns, missing
            FROM files
            WHERE file_id = ?
            """,
            (int(file_id),),
        )

    def _lookup_files_by_asset_id(self, asset_id: str) -> list[dict[str, Any]]:
        return self.db.fetch_all(
            f"""
            SELECT f.file_id, f.path, f.root_name, f.relative_path, f.filename,
                   f.size_bytes, f.mtime_ns, f.missing
            FROM {ASSET_IDENTITY_TABLE} AS ai
            JOIN files AS f ON f.file_id = ai.file_id
            WHERE ai.asset_id = ?
            ORDER BY f.file_id
            """,
            (asset_id,),
        )

    def _lookup_files_at_location(
        self,
        database_root_name: str,
        identity: RelativePathIdentity,
    ) -> list[dict[str, Any]]:
        variants = relative_path_query_variants(identity.canonical_path)
        if not variants or not self.db.table_exists("files"):
            return []
        candidate_lengths = sorted({len(value) for value in variants})
        variant_placeholders = ",".join("?" for _ in variants)
        length_placeholders = ",".join("?" for _ in candidate_lengths)
        rows = self.db.iter_all(
            f"""
            SELECT file_id, path, root_name, relative_path, filename,
                   size_bytes, mtime_ns, missing
            FROM files
            WHERE root_name = ?
              AND (
                    relative_path IN ({variant_placeholders})
                    OR lower(relative_path) IN ({variant_placeholders})
                    OR (
                        length(relative_path) IN ({length_placeholders})
                        AND relative_path GLOB '*[^ -~]*'
                    )
                  )
            ORDER BY file_id
            """,
            (
                database_root_name,
                *variants,
                *(variant.lower() for variant in variants),
                *candidate_lengths,
            ),
        )
        matched: list[dict[str, Any]] = []
        for row in rows:
            try:
                row_identity = canonicalize_relative_path(row.get("relative_path"))
            except PathIdentityError:
                continue
            if row_identity.identity_key == identity.identity_key:
                matched.append(row)
        return matched

    def _stored_sha256(
        self,
        file_ids: Sequence[int],
    ) -> tuple[dict[int, set[str]], list[dict[str, Any]]]:
        unique_ids = sorted({int(file_id) for file_id in file_ids})
        if not unique_ids or not self.db.object_exists(
            "asset_hashes",
            ("table", "view"),
        ):
            return {}, []
        placeholders = ",".join("?" for _ in unique_ids)
        rows = self.db.fetch_all(
            f"""
            SELECT file_id, hash_algorithm, content_hash, status
            FROM asset_hashes
            WHERE file_id IN ({placeholders})
            ORDER BY file_id
            """,
            unique_ids,
        )
        result: dict[int, set[str]] = {}
        invalid_rows: list[dict[str, Any]] = []
        for row in rows:
            algorithm = str(row.get("hash_algorithm") or "").strip().lower()
            status_value = str(row.get("status") or "").strip().lower()
            if algorithm != "sha256" or status_value not in VALID_HASH_STATUSES:
                continue
            try:
                content_hash = _normalize_sha256(row.get("content_hash"))
            except ValueError:
                content_hash = None
            if content_hash is None:
                invalid_rows.append(
                    {
                        "file_id": int(row["file_id"]),
                        "hash_algorithm": algorithm,
                        "status": status_value,
                        "reason": "malformed_sha256",
                    }
                )
                continue
            result.setdefault(int(row["file_id"]), set()).add(content_hash)
        return result, invalid_rows

    def _files_matching_sha256(self, content_hash: str) -> dict[str, Any]:
        if not self.db.object_exists("asset_hashes", ("table", "view")):
            return {"count": 0, "rows": [], "truncated": False}
        count_row = self.db.fetch_one(
            """
            SELECT COUNT(DISTINCT f.file_id) AS match_count
            FROM asset_hashes AS ah
            JOIN files AS f ON f.file_id = ah.file_id
            WHERE lower(trim(ah.hash_algorithm)) = 'sha256'
              AND lower(trim(ah.content_hash)) = ?
              AND lower(trim(coalesce(ah.status, ''))) IN ('ok', 'ready', 'verified')
            """,
            (content_hash,),
        ) or {}
        match_count = int(count_row.get("match_count") or 0)
        rows = self.db.fetch_all(
            """
            SELECT DISTINCT f.file_id, f.root_name, f.relative_path
            FROM asset_hashes AS ah
            JOIN files AS f ON f.file_id = ah.file_id
            WHERE lower(trim(ah.hash_algorithm)) = 'sha256'
              AND lower(trim(ah.content_hash)) = ?
              AND lower(trim(coalesce(ah.status, ''))) IN ('ok', 'ready', 'verified')
            ORDER BY f.file_id
            LIMIT ?
            """,
            (content_hash, HASH_MATCH_SAMPLE_LIMIT),
        )
        return {
            "count": match_count,
            "rows": rows,
            "truncated": match_count > len(rows),
        }

    def _load_workflow_resolver(self):
        try:
            from library_manager.workflow_policy import WorkflowPolicyResolver

            return WorkflowPolicyResolver(self.config)
        except (ImportError, TypeError, ValueError):
            return None

    def _workflow_resolution(
        self,
        root_id: str,
        relative_path: str,
    ) -> dict[str, Any]:
        if self.workflow_resolver is None:
            return self._workflow_unconfigured()
        try:
            result = self.workflow_resolver.resolve(root_id, relative_path)
        except Exception as exc:
            return {
                **self._workflow_unconfigured(),
                "status": "unavailable",
                "reason": f"Workflow resolution failed safely: {type(exc).__name__}.",
            }
        if hasattr(result, "to_dict"):
            payload = result.to_dict()
        elif is_dataclass(result):
            payload = asdict(result)
        elif isinstance(result, Mapping):
            payload = dict(result)
        else:
            payload = {"status": "unavailable"}
        return payload

    def _classify_workflow_transition(
        self,
        source: Mapping[str, Any],
        destination: Mapping[str, Any],
    ) -> dict[str, Any]:
        source_policy = str(source.get("management_policy") or "unmanaged")
        destination_policy = str(
            destination.get("management_policy") or "unmanaged"
        )
        source_stage = source.get("stage_key")
        destination_stage = destination.get("stage_key")
        policy_decision: dict[str, Any] | None = None
        if self.workflow_resolver is not None and source_stage and destination_stage:
            try:
                decision = self.workflow_resolver.transition(
                    str(source_stage),
                    str(destination_stage),
                )
                if hasattr(decision, "to_dict"):
                    policy_decision = decision.to_dict()
                elif is_dataclass(decision):
                    policy_decision = asdict(decision)
                elif isinstance(decision, Mapping):
                    policy_decision = dict(decision)
            except Exception:
                policy_decision = None
        if policy_decision is not None:
            classification = str(
                policy_decision.get("classification") or "workflow_stage_unknown"
            )
            allowed: bool | None = bool(policy_decision.get("allowed"))
        else:
            if destination_policy == "excluded":
                classification = "excluded_material"
            elif source_policy == "managed" and destination_policy == "managed":
                classification = "managed_to_managed_transition"
            elif source_policy != "managed" and destination_policy == "managed":
                classification = "unmanaged_to_managed_promotion"
            elif source_policy == "managed" and destination_policy != "managed":
                classification = "managed_to_unmanaged_removal"
            else:
                classification = "workflow_stage_unknown"
            allowed = None
        return {
            "classification": classification,
            "source": dict(source),
            "destination": dict(destination),
            "allowed_by_source_stage": allowed,
            "policy_decision": policy_decision,
            "automatic_registration_allowed": bool(
                destination.get("automatic_registration_allowed")
            ),
            "registration_candidate": bool(
                destination_policy != "excluded"
                and destination.get("registration_policy") != "never"
            ),
        }

    def _workflow_unconfigured(self) -> dict[str, Any]:
        return {
            "status": "unconfigured",
            "stage_key": None,
            "management_policy": "unmanaged",
            "registration_policy": "never",
            "automatic_registration_allowed": False,
            "allowed_destination_stages": [],
        }

    def _source_identifiers_match(
        self,
        source: LocationSpec | None,
        destination: LocationSpec,
    ) -> bool:
        if source is None:
            return False
        return bool(
            source.source_identifiers
            and set(source.source_identifiers) & set(destination.source_identifiers)
        )

    def _same_physical_file(
        self,
        source: Mapping[str, Any],
        destination: Mapping[str, Any],
    ) -> bool:
        if (
            source.get("status") != "regular_file"
            or destination.get("status") != "regular_file"
        ):
            return False
        source_inode = int(source.get("inode") or 0)
        destination_inode = int(destination.get("inode") or 0)
        return bool(
            source_inode
            and destination_inode
            and int(source.get("device") or -1)
            == int(destination.get("device") or -2)
            and source_inode == destination_inode
        )

    def _primary_classification(self, classifications: Sequence[str]) -> str:
        priority = (
            "duplicate_asset_id",
            "embedded_database_id_mismatch",
            "asset_id_content_conflict",
            "destination_occupied_registered_asset",
            "destination_occupied_unregistered",
            "filesystem_evidence_unavailable",
            "missing_asset_id",
            "copy_or_duplicate_candidate",
            "existing_asset_move_candidate",
            "ambiguous_exact_hash_matches",
            "possible_exact_hash_match",
            "weak_evidence_candidate",
            "unregistered_file",
            "same_asset_recorded_location",
        )
        for code in priority:
            if code in classifications:
                return code
        return "filesystem_evidence_unavailable"

    def _has_blocking_classification(self, classifications: Sequence[str]) -> bool:
        return bool(
            {
                "duplicate_asset_id",
                "embedded_database_id_mismatch",
                "asset_id_content_conflict",
                "destination_occupied_registered_asset",
                "destination_occupied_unregistered",
                "filesystem_evidence_unavailable",
            }
            & set(classifications)
        )

    def _public_location(self, location: Mapping[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in location.items()
            if not str(key).startswith("_")
        }

    def _unavailable_location(self, reason: str) -> dict[str, Any]:
        return {
            "status": "unavailable",
            "reason": reason,
            "workflow": self._workflow_unconfigured(),
            "sha256": None,
            "sha256_computed": False,
        }

    def _blocked_result(
        self,
        code: str,
        message: str,
        *,
        query_start: int,
    ) -> dict[str, Any]:
        return {
            **self._invariants(),
            "status": "blocked",
            "primary_classification": "filesystem_evidence_unavailable",
            "classifications": ["filesystem_evidence_unavailable"],
            "decision_certainty": "blocked",
            "identity": None,
            "recorded_location": None,
            "source": None,
            "destination": None,
            "destination_occupants": [],
            "workflow_transition": None,
            "evidence": [],
            "possible_matches": [],
            "possible_match_count": 0,
            "possible_matches_truncated": False,
            "conflicts": [{"code": code, "message": message}],
            "warnings": [],
            "hashing": {
                "requested": False,
                "files_read": 0,
                "maximum_files": 2,
            },
            "query_count": len(self.db.query_log) - query_start,
        }

    def _invariants(self) -> dict[str, Any]:
        return {
            "operation": "asset_location_reconciliation_preview",
            "read_only": True,
            "database_written": False,
            "filesystem_written": False,
            "source_files_written": False,
            "destination_files_written": False,
            "configuration_written": False,
            "schema_migrated": False,
            "identity_allocated": False,
            "apply_enabled": False,
        }


def _normalize_sha256(value: Any) -> str | None:
    if value in (None, ""):
        return None
    text = str(value).strip().lower()
    if len(text) != 64 or any(character not in "0123456789abcdef" for character in text):
        raise ValueError("Observed SHA-256 evidence must be exactly 64 hexadecimal characters.")
    return text


def _is_reparse_stat(details: os.stat_result) -> bool:
    attributes = int(getattr(details, "st_file_attributes", 0) or 0)
    reparse_flag = int(
        getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", WINDOWS_REPARSE_ATTRIBUTE)
        or WINDOWS_REPARSE_ATTRIBUTE
    )
    return stat.S_ISLNK(details.st_mode) or bool(attributes & reparse_flag)


def _same_stat_evidence(first: os.stat_result, second: os.stat_result) -> bool:
    first_inode = int(first.st_ino)
    second_inode = int(second.st_ino)
    return bool(
        first_inode
        and second_inode
        and int(first.st_dev) == int(second.st_dev)
        and first_inode == second_inode
        and stat.S_IFMT(first.st_mode) == stat.S_IFMT(second.st_mode)
        and int(first.st_size) == int(second.st_size)
        and int(first.st_mtime_ns) == int(second.st_mtime_ns)
        and int(first.st_ctime_ns) == int(second.st_ctime_ns)
    )
