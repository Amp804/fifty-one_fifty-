from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import random
import re
import stat
import subprocess
import tempfile
from typing import Any, Callable, Iterable, Mapping, Sequence

from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.root_resolution import LibraryRootResolutionError, LibraryRootResolver


MANIFEST_TYPE = "library_manager_relocation_comparison"
MANIFEST_VERSION = 1
CHECKPOINT_TYPE = "library_manager_relocation_hash_checkpoint"
CHECKPOINT_VERSION = 1
DEFAULT_INVENTORY_LIMIT = 10_000
DEFAULT_HASH_BATCH_SIZE = 25
MAX_SAMPLE_ROWS = 100
WINDOWS_REPARSE_ATTRIBUTE = 0x400
WINDOWS_MOUNT_POINT_TAG = 0xA0000003
WINDOWS_SYMLINK_TAG = 0xA000000C
WINDOWS_EXTENDED_PATH_PREFIX = "\\\\?\\"
WINDOWS_EXTENDED_UNC_PREFIX = "\\\\?\\UNC\\"


class RelocationComparisonError(ValueError):
    """Raised when a comparison request cannot be proven safe."""


class RelocationCheckpointError(RelocationComparisonError):
    """Raised when a hash checkpoint is missing, stale, or incompatible."""


def _reject_explicit_empty_path(
    path: Path | str | None,
    *,
    label: str,
) -> None:
    if isinstance(path, str) and path == "":
        raise RelocationComparisonError(f"Explicit {label} path must not be empty.")


@dataclass(frozen=True)
class LogicalRootMapping:
    logical_root_id: str
    database_root_name: str
    relative_prefix: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "logical_root_id": self.logical_root_id,
            "database_root_name": self.database_root_name,
            "relative_prefix": self.relative_prefix,
        }


@dataclass(frozen=True)
class HashVerificationOptions:
    mode: str = "none"
    limit: int | None = None
    hash_all: bool = False
    sampling: str = "deterministic"
    random_seed: int = 0
    batch_size: int = DEFAULT_HASH_BATCH_SIZE
    checkpoint_path: Path | str | None = None
    resume: bool = False
    overwrite_checkpoint: bool = False

    def normalized(self) -> HashVerificationOptions:
        _reject_explicit_empty_path(self.checkpoint_path, label="checkpoint")
        checkpoint_supplied = self.checkpoint_path is not None
        mode = str(self.mode or "none").strip().lower().replace("_", "-")
        sampling = str(self.sampling or "deterministic").strip().lower()
        if mode not in {"none", "stored-destination", "source-destination"}:
            raise RelocationComparisonError(f"Unsupported hash mode: {self.mode!r}")
        if sampling not in {"deterministic", "random"}:
            raise RelocationComparisonError(f"Unsupported hash sampling mode: {self.sampling!r}")
        limit = None if self.limit is None else int(self.limit)
        if limit is not None and limit <= 0:
            raise RelocationComparisonError("Hash limit must be greater than zero.")
        batch_size = int(self.batch_size)
        if batch_size <= 0:
            raise RelocationComparisonError("Hash batch size must be greater than zero.")
        if mode == "none":
            if (
                limit is not None
                or self.hash_all
                or checkpoint_supplied
                or self.resume
                or self.overwrite_checkpoint
            ):
                raise RelocationComparisonError("Hash controls require an explicit non-none hash mode.")
        else:
            if self.hash_all and limit is not None:
                raise RelocationComparisonError("hash_all and a bounded hash limit are mutually exclusive.")
            if not self.hash_all and limit is None:
                raise RelocationComparisonError("Hash verification requires a bounded limit or explicit hash_all.")
            if self.resume and self.checkpoint_path is None:
                raise RelocationComparisonError("Hash resume requires an explicit checkpoint path.")
            if self.overwrite_checkpoint and self.checkpoint_path is None:
                raise RelocationComparisonError("Checkpoint overwrite requires an explicit checkpoint path.")
        return HashVerificationOptions(
            mode=mode,
            limit=limit,
            hash_all=bool(self.hash_all),
            sampling=sampling,
            random_seed=int(self.random_seed),
            batch_size=batch_size,
            checkpoint_path=(
                _absolute_artifact_path(self.checkpoint_path)
                if checkpoint_supplied
                else None
            ),
            resume=bool(self.resume),
            overwrite_checkpoint=bool(self.overwrite_checkpoint),
        )


@dataclass(frozen=True)
class RelocationComparisonRequest:
    source_root: Path | str
    destination_root: Path | str
    inventory_limit: int | None = DEFAULT_INVENTORY_LIMIT
    logical_root_mappings: tuple[LogicalRootMapping, ...] = ()
    hash_options: HashVerificationOptions = field(default_factory=HashVerificationOptions)
    artifact_paths: tuple[Path | str, ...] = ()
    artifact_file_paths: tuple[Path | str, ...] = ()
    artifact_directory_paths: tuple[Path | str, ...] = ()
    database_path: Path | str | None = None

    def normalized(self) -> RelocationComparisonRequest:
        _reject_explicit_empty_path(self.database_path, label="database")
        for label, paths in (
            ("artifact", self.artifact_paths),
            ("artifact file", self.artifact_file_paths),
            ("artifact directory", self.artifact_directory_paths),
        ):
            for path in paths:
                _reject_explicit_empty_path(path, label=label)
        _reject_explicit_empty_path(
            self.hash_options.checkpoint_path,
            label="checkpoint",
        )
        database_path = (
            _ordinary_windows_path(self.database_path)
            if self.database_path is not None
            else None
        )
        limit = None if self.inventory_limit is None else int(self.inventory_limit)
        if limit is not None and limit <= 0:
            raise RelocationComparisonError("Inventory limit must be greater than zero.")
        source_root = _ordinary_windows_path(self.source_root, allow_relative=False)
        destination_root = _ordinary_windows_path(
            self.destination_root,
            allow_relative=False,
        )
        artifact_paths = tuple(
            _ordinary_windows_path(path) for path in self.artifact_paths
        )
        artifact_file_paths = tuple(
            _ordinary_windows_path(path) for path in self.artifact_file_paths
        )
        artifact_directory_paths = tuple(
            _ordinary_windows_path(path) for path in self.artifact_directory_paths
        )
        mappings = tuple(_normalize_mapping(mapping) for mapping in self.logical_root_mappings)
        database_names = [mapping.database_root_name.casefold() for mapping in mappings]
        logical_ids = [mapping.logical_root_id.casefold() for mapping in mappings]
        if len(database_names) != len(set(database_names)):
            raise RelocationComparisonError("Database root mappings must be unique.")
        if len(logical_ids) != len(set(logical_ids)):
            raise RelocationComparisonError("Logical root mappings must be unique.")
        hash_options = self.hash_options.normalized()
        if hash_options.hash_all and limit is not None:
            raise RelocationComparisonError("Full hash verification requires complete inventory mode.")
        if hash_options.sampling == "random" and hash_options.mode != "none" and limit is not None:
            raise RelocationComparisonError("Random hash sampling requires complete inventory mode.")
        return RelocationComparisonRequest(
            source_root=source_root,
            destination_root=destination_root,
            inventory_limit=limit,
            database_path=database_path,
            logical_root_mappings=mappings,
            hash_options=hash_options,
            artifact_paths=tuple(_absolute_artifact_path(path) for path in artifact_paths),
            artifact_file_paths=tuple(
                _absolute_artifact_path(path) for path in artifact_file_paths
            ),
            artifact_directory_paths=tuple(
                _absolute_artifact_path(path) for path in artifact_directory_paths
            ),
        )


@dataclass(frozen=True)
class _InventoryEntry:
    relative_path: str
    normalized_key: str
    entry_type: str
    size_bytes: int | None
    mtime_ns: int | None
    device: int = 0
    inode: int = 0
    ctime_ns: int = 0
    file_attributes: int = 0


@dataclass
class _TreeInventory:
    root: Path
    resolved_root: Path | None
    root_safety: dict[str, Any]
    files: dict[str, _InventoryEntry] = field(default_factory=dict)
    directories: dict[str, _InventoryEntry] = field(default_factory=dict)
    special_entries: dict[str, _InventoryEntry] = field(default_factory=dict)
    reparse_entries: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    casefold_collisions: list[dict[str, Any]] = field(default_factory=list)
    entries_inspected: int = 0
    file_bytes: int = 0
    complete: bool = True
    interrupted: bool = False
    capped: bool = False

    def public_summary(self) -> dict[str, Any]:
        incomplete_reasons: list[str] = []
        if self.capped:
            incomplete_reasons.append("inventory_limit_reached")
        if self.interrupted:
            incomplete_reasons.append("interrupted")
        if self.reparse_entries:
            incomplete_reasons.append("reparse_entries_rejected")
        if self.errors:
            incomplete_reasons.append("permission_or_read_errors")
        if self.casefold_collisions:
            incomplete_reasons.append("casefold_collisions")
        if self.special_entries:
            incomplete_reasons.append("special_entries_skipped")
        return {
            "root": str(self.root),
            "resolved_root": str(self.resolved_root) if self.resolved_root else None,
            "root_safety": self.root_safety,
            "inventory_complete": self.complete,
            "inventory_interrupted": self.interrupted,
            "inventory_capped": self.capped,
            "entries_inspected": self.entries_inspected,
            "file_count": len(self.files),
            "directory_count": len(self.directories),
            "special_entry_count": len(self.special_entries),
            "skipped_entry_count": len(self.reparse_entries) + len(self.errors) + len(self.special_entries),
            "incomplete_reason_codes": incomplete_reasons,
            "total_file_bytes": self.file_bytes,
            "reparse_point_count": len(self.reparse_entries),
            "reparse_point_types": dict(Counter(row["reparse_type"] for row in self.reparse_entries)),
            "reparse_point_samples": self.reparse_entries[:MAX_SAMPLE_ROWS],
            "permission_or_read_error_count": len(self.errors),
            "permission_or_read_error_samples": self.errors[:MAX_SAMPLE_ROWS],
            "casefold_collision_count": len(self.casefold_collisions),
            "casefold_collision_samples": self.casefold_collisions[:MAX_SAMPLE_ROWS],
        }


@dataclass(frozen=True)
class _RegisteredEntry:
    file_id: int
    logical_root_id: str
    database_root_name: str
    relative_path: str
    normalized_key: str
    recorded_size_bytes: int
    expected_sha256: str | None


@dataclass(frozen=True)
class _HashCandidate:
    candidate_id: str
    normalized_key: str
    relative_path: str
    file_id: int | None
    source_path: Path
    destination_path: Path
    source_size_bytes: int
    destination_size_bytes: int
    source_mtime_ns: int
    destination_mtime_ns: int
    expected_sha256: str | None
    source_entry: _InventoryEntry
    destination_entry: _InventoryEntry


def derive_logical_root_mappings(
    config: AppConfig,
    db: ReadOnlySQLite,
    source_root: Path,
    root_ids: Sequence[str] | None = None,
) -> tuple[LogicalRootMapping, ...]:
    """Resolve configured logical roots below source_root to proven SQLite names."""
    source = _validated_lexical_absolute(source_root)
    resolver = LibraryRootResolver(db, config)
    requested = {str(item).strip() for item in (root_ids or ()) if str(item).strip()}
    mappings: list[LogicalRootMapping] = []
    seen_requested: set[str] = set()
    for configured in config.library_roots:
        if requested and configured.root_id not in requested:
            continue
        try:
            prefix = _relative_prefix(source, _validated_lexical_absolute(configured.path))
        except RelocationComparisonError:
            if configured.root_id in requested:
                raise
            continue
        try:
            resolved = resolver.resolve(configured.root_id, require_database=True, require_enabled=False)
        except LibraryRootResolutionError as exc:
            if configured.root_id in requested:
                raise RelocationComparisonError(str(exc)) from exc
            continue
        mappings.append(
            LogicalRootMapping(
                logical_root_id=resolved.logical_root_id,
                database_root_name=str(resolved.database_root_name),
                relative_prefix=prefix,
            )
        )
        seen_requested.add(configured.root_id)
    missing = sorted(requested - seen_requested)
    if missing:
        raise RelocationComparisonError(f"Requested roots are not proven beneath the source root: {missing}")
    return tuple(sorted(mappings, key=lambda item: item.logical_root_id.casefold()))


def validate_comparison_paths(
    source_root: Path,
    destination_root: Path,
    *,
    artifact_paths: Sequence[Path] = (),
    artifact_file_paths: Sequence[Path] = (),
    artifact_directory_paths: Sequence[Path] = (),
) -> dict[str, Any]:
    """Validate roots and artifact locations without enumerating either tree."""
    source_safety = inspect_comparison_root(source_root)
    destination_safety = inspect_comparison_root(destination_root)
    blocked_reasons = [
        message
        for message in (
            source_safety.get("blocked_reason"),
            destination_safety.get("blocked_reason"),
        )
        if message
    ]
    if not blocked_reasons:
        blocked_reasons.extend(
            _comparison_root_relationship_errors(
                Path(source_safety["lexical_path"]),
                Path(destination_safety["lexical_path"]),
                source_safety,
                destination_safety,
            )
        )
    if not blocked_reasons:
        for artifact_path in artifact_paths:
            try:
                validate_external_artifact_path(
                    artifact_path,
                    Path(source_safety["lexical_path"]),
                    Path(destination_safety["lexical_path"]),
                )
            except RelocationComparisonError as exc:
                blocked_reasons.append(str(exc))
    if not blocked_reasons:
        try:
            validate_distinct_artifact_targets(
                artifact_file_paths,
                directory_paths=artifact_directory_paths,
            )
        except RelocationComparisonError as exc:
            blocked_reasons.append(str(exc))
    return {
        "safe": not blocked_reasons,
        "blocked_reasons": blocked_reasons,
        "source": source_safety,
        "destination": destination_safety,
    }


def compare_relocation_trees(
    request: RelocationComparisonRequest,
    *,
    db: ReadOnlySQLite | None = None,
    scan_cancel_check: Callable[[], bool] | None = None,
    hash_cancel_check: Callable[[], bool] | None = None,
    scan_before_directory_open: Callable[[Path], None] | None = None,
    hash_before_file_open: Callable[[Path], None] | None = None,
    repository_root: Path | None = None,
) -> dict[str, Any]:
    normalized = request.normalized()
    started_at = _utc_now()
    artifact_paths = list(normalized.artifact_paths)
    if normalized.hash_options.checkpoint_path is not None:
        artifact_paths.append(normalized.hash_options.checkpoint_path)
    path_validation = validate_comparison_paths(
        normalized.source_root,
        normalized.destination_root,
        artifact_paths=artifact_paths,
        artifact_file_paths=normalized.artifact_file_paths,
        artifact_directory_paths=normalized.artifact_directory_paths,
    )
    source_safety = path_validation["source"]
    destination_safety = path_validation["destination"]
    base_result = _base_result(normalized, started_at, repository_root)
    base_result["containment"] = {
        "source": source_safety,
        "destination": destination_safety,
        "lexical_containment_proven": bool(
            source_safety["lexical_path_safe"] and destination_safety["lexical_path_safe"]
        ),
        "resolved_containment_proven": bool(
            source_safety["resolved_path_safe"] and destination_safety["resolved_path_safe"]
        ),
        "reparse_free_traversal_proven": bool(
            source_safety["reparse_free"] and destination_safety["reparse_free"]
        ),
    }
    blocked_reasons = list(path_validation["blocked_reasons"])
    if blocked_reasons:
        base_result.update(
            {
                "status": "blocked",
                "completion_status": "blocked",
                "comparison_complete": False,
                "blocked_reasons": blocked_reasons,
                "completed_at": _utc_now(),
            }
        )
        return base_result

    source_inventory = _scan_tree(
        Path(source_safety["lexical_path"]),
        Path(source_safety["resolved_path"]),
        normalized.inventory_limit,
        scan_cancel_check,
        expected_root_identity=source_safety["identity"],
        before_directory_open=scan_before_directory_open,
    )
    destination_inventory = _scan_tree(
        Path(destination_safety["lexical_path"]),
        Path(destination_safety["resolved_path"]),
        normalized.inventory_limit,
        scan_cancel_check,
        expected_root_identity=destination_safety["identity"],
        before_directory_open=scan_before_directory_open,
    )
    comparison = _compare_inventories(source_inventory, destination_inventory)
    registered_entries: dict[str, _RegisteredEntry] = {}
    registration = _registration_unavailable()
    if db is not None:
        if not db.is_query_only():
            raise RelocationComparisonError("SQLite query_only could not be proven.")
        if not normalized.logical_root_mappings:
            raise RelocationComparisonError("SQLite comparison requires explicit proven logical-root mappings.")
        registered_entries, registration = _load_registration(
            db,
            normalized.logical_root_mappings,
            source_inventory,
            destination_inventory,
        )

    hash_result = _run_hash_verification(
        normalized.hash_options,
        source_inventory,
        destination_inventory,
        registered_entries,
        inventory_complete=bool(source_inventory.complete and destination_inventory.complete),
        cancel_check=hash_cancel_check,
        before_file_open=hash_before_file_open,
    )
    checkpoint_written = bool(hash_result.get("checkpoint_written"))
    if checkpoint_written:
        base_result["files_written"] = True
        base_result["artifacts"]["artifact_files_written"] = 1
        base_result["artifacts"]["checkpoint_written"] = True
    comparison_complete = bool(
        source_inventory.complete
        and destination_inventory.complete
        and comparison["comparison_counts_complete"]
    )
    hash_requested = normalized.hash_options.mode != "none"
    hash_complete = bool(hash_result["complete"])
    completion_status = "complete"
    if not comparison_complete or (hash_requested and not hash_complete):
        completion_status = "partial"
    status = "ok"
    if completion_status == "partial":
        status = "partial"
    elif comparison["difference_count"] > 0 or int(hash_result.get("mismatched") or 0) > 0:
        status = "differences_found"

    base_result.update(
        {
            "status": status,
            "completion_status": completion_status,
            "comparison_complete": comparison_complete,
            "source_inventory": source_inventory.public_summary(),
            "destination_inventory": destination_inventory.public_summary(),
            "comparison": comparison,
            "registration": registration,
            "hash_verification": hash_result,
            "containment": {
                **base_result["containment"],
                "reparse_free_traversal_proven": bool(
                    source_inventory.complete
                    and destination_inventory.complete
                    and not source_inventory.reparse_entries
                    and not destination_inventory.reparse_entries
                ),
            },
            "blocked_reasons": [],
            "warnings": _warnings(source_inventory, destination_inventory, registration, hash_result),
            "completed_at": _utc_now(),
        }
    )
    return base_result


def inspect_comparison_root(path: Path) -> dict[str, Any]:
    """Inspect every existing ancestor without resolving through reparse points."""
    supplied = _ordinary_windows_path(path)
    result = {
        "supplied_path": str(supplied),
        "lexical_path": None,
        "resolved_path": None,
        "lexical_path_safe": False,
        "resolved_path_safe": False,
        "reparse_free": False,
        "containment_safe": False,
        "blocked_reason": None,
        "reparse_component": None,
        "reparse_type": None,
        "identity": None,
    }
    try:
        lexical = _validated_lexical_absolute(supplied)
    except RelocationComparisonError as exc:
        result["blocked_reason"] = str(exc)
        return result
    result["lexical_path"] = str(lexical)
    result["lexical_path_safe"] = True
    try:
        for component in _path_components(lexical):
            details = os.lstat(_filesystem_operation_path(component))
            if _is_reparse_stat(details):
                result.update(
                    {
                        "blocked_reason": "Comparison root traversal includes a symlink, junction, mount point, or reparse point.",
                        "reparse_component": str(component),
                        "reparse_type": _reparse_type(details),
                    }
                )
                return result
        before = os.lstat(_filesystem_operation_path(lexical))
        if not stat.S_ISDIR(before.st_mode):
            result["blocked_reason"] = "Comparison root is not a directory."
            return result
        resolved = _resolve_filesystem_path(lexical)
        after = os.lstat(_filesystem_operation_path(lexical))
        if _is_reparse_stat(after) or not _same_filesystem_identity(before, after):
            result["blocked_reason"] = "Comparison root changed while its safety was being inspected."
            return result
    except (FileNotFoundError, PermissionError, OSError, RuntimeError) as exc:
        result["blocked_reason"] = f"Comparison root safety could not be proven: {type(exc).__name__}."
        return result
    result.update(
        {
            "resolved_path": str(resolved),
            "resolved_path_safe": True,
            "reparse_free": True,
            "containment_safe": True,
            "identity": _stat_identity(after),
        }
    )
    return result


def render_comparison_markdown(result: Mapping[str, Any]) -> str:
    source = result.get("source_inventory") or {}
    destination = result.get("destination_inventory") or {}
    comparison = result.get("comparison") or {}
    registration = result.get("registration") or {}
    hashes = result.get("hash_verification") or {}
    containment = result.get("containment") or {}
    lines = [
        "# Read-Only Relocation Comparison",
        "",
        f"- Manifest version: `{result.get('manifest_version')}`",
        f"- Status: `{result.get('status')}`",
        f"- Completion: `{result.get('completion_status')}`",
        f"- Source: `{result.get('source_root')}`",
        f"- Destination: `{result.get('destination_root')}`",
        f"- Started: `{result.get('started_at')}`",
        f"- Completed: `{result.get('completed_at')}`",
        f"- Repository commit: `{result.get('repository_commit')}`",
        f"- Read only: `{result.get('read_only')}`",
        f"- Apply enabled: `{result.get('apply_enabled')}`",
        "",
        "## Inventory",
        "",
        "| metric | source | destination |",
        "| --- | ---: | ---: |",
        f"| files | {source.get('file_count')} | {destination.get('file_count')} |",
        f"| directories | {source.get('directory_count')} | {destination.get('directory_count')} |",
        f"| file bytes | {source.get('total_file_bytes')} | {destination.get('total_file_bytes')} |",
        f"| reparse points | {source.get('reparse_point_count')} | {destination.get('reparse_point_count')} |",
        f"| read errors | {source.get('permission_or_read_error_count')} | {destination.get('permission_or_read_error_count')} |",
        "",
        "## Differences",
        "",
    ]
    for key in (
        "source_only_file_count",
        "destination_only_file_count",
        "source_only_directory_count",
        "destination_only_directory_count",
        "file_directory_type_mismatch_count",
        "size_mismatch_count",
    ):
        lines.append(f"- {key}: `{comparison.get(key)}`")
    lines.extend(
        [
            "",
            "## Registration",
            "",
            f"- Available: `{registration.get('available')}`",
            f"- Registered files: `{registration.get('registered_file_count')}`",
            f"- Source present: `{registration.get('source_present_count')}`",
            f"- Destination present: `{registration.get('destination_present_count')}`",
            f"- Source physical unregistered: `{registration.get('source_physical_unregistered_count')}`",
            f"- Destination physical unregistered: `{registration.get('destination_physical_unregistered_count')}`",
            "",
            "## Hash Verification",
            "",
            f"- Mode: `{hashes.get('mode')}`",
            f"- Hash all requested: `{hashes.get('hash_all_requested')}`",
            f"- Candidate scope complete: `{hashes.get('candidate_scope_complete')}`",
            f"- Eligible total: `{hashes.get('eligible_total')}`",
            f"- Selected total: `{hashes.get('total')}`",
            f"- Selection complete: `{hashes.get('selection_complete')}`",
            f"- Complete: `{hashes.get('complete')}`",
            f"- Processing complete: `{hashes.get('processing_complete')}`",
            f"- Verification successful: `{hashes.get('verification_successful')}`",
            f"- Processed: `{hashes.get('processed')}`",
            f"- Matched: `{hashes.get('matched')}`",
            f"- Mismatched: `{hashes.get('mismatched')}`",
            f"- Failed: `{hashes.get('failed')}`",
            f"- Skipped: `{hashes.get('skipped')}`",
            f"- Remaining: `{hashes.get('remaining')}`",
            f"- Resume revalidated: `{hashes.get('resume_revalidated_count')}`",
            "",
            "## Containment",
            "",
            f"- Lexical containment proven: `{containment.get('lexical_containment_proven')}`",
            f"- Resolved containment proven: `{containment.get('resolved_containment_proven')}`",
            f"- Reparse-free traversal proven: `{containment.get('reparse_free_traversal_proven')}`",
            "",
            "## Safety Boundary",
            "",
            "This result is read-only analysis evidence. It does not enable relocation apply, configuration cutover, rollback, source deletion, or database mutation.",
        ]
    )
    warnings = list(result.get("warnings") or [])
    if warnings:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- {warning}" for warning in warnings)
    return "\n".join(lines).rstrip() + "\n"


def write_comparison_reports(
    result: dict[str, Any],
    output_directory: Path | str,
    *,
    overwrite: bool = False,
) -> tuple[Path, Path]:
    _reject_explicit_empty_path(output_directory, label="output directory")
    checkpoint_path = (result.get("hash_verification") or {}).get("checkpoint_path")
    _reject_explicit_empty_path(checkpoint_path, label="checkpoint")
    source_root = _validated_lexical_absolute(Path(str(result.get("source_root") or "")))
    destination_root = _validated_lexical_absolute(Path(str(result.get("destination_root") or "")))
    directory = _absolute_artifact_path(output_directory)
    manifest_path = directory / "relocation_comparison.json"
    markdown_path = directory / "relocation_comparison.md"
    validate_external_artifact_path(directory, source_root, destination_root)
    validate_external_artifact_path(manifest_path, source_root, destination_root)
    validate_external_artifact_path(markdown_path, source_root, destination_root)
    validate_distinct_artifact_targets(
        [
            manifest_path,
            markdown_path,
            *(
                [Path(str(checkpoint_path))]
                if checkpoint_path is not None
                else []
            ),
        ],
        directory_paths=(directory,),
    )
    if not overwrite and (
        os.path.exists(_filesystem_operation_path(manifest_path))
        or os.path.exists(_filesystem_operation_path(markdown_path))
    ):
        raise FileExistsError("Relocation comparison report already exists; choose a new directory or explicitly overwrite.")
    prior_artifact_count = int((result.get("artifacts") or {}).get("artifact_files_written") or 0)
    result["artifacts"] = {
        "manifest_path": str(manifest_path),
        "markdown_path": str(markdown_path),
        "checkpoint_path": checkpoint_path,
        "checkpoint_written": bool((result.get("hash_verification") or {}).get("checkpoint_written")),
        "artifact_files_written": prior_artifact_count + 2,
        "ordinary_files_written": False,
    }
    result["files_written"] = True
    manifest = json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True, default=str) + "\n"
    markdown = render_comparison_markdown(result)
    forbidden_roots = (source_root, destination_root)
    _atomic_write_text(manifest_path, manifest, overwrite=overwrite, forbidden_roots=forbidden_roots)
    try:
        _atomic_write_text(markdown_path, markdown, overwrite=overwrite, forbidden_roots=forbidden_roots)
    except Exception:
        if not overwrite:
            try:
                os.unlink(_filesystem_operation_path(manifest_path))
            except OSError:
                pass
        raise
    return manifest_path, markdown_path


def _scan_tree(
    lexical_root: Path,
    resolved_root: Path,
    entry_limit: int | None,
    cancel_check: Callable[[], bool] | None,
    *,
    expected_root_identity: Mapping[str, Any],
    before_directory_open: Callable[[Path], None] | None,
) -> _TreeInventory:
    inventory = _TreeInventory(
        root=lexical_root,
        resolved_root=resolved_root,
        root_safety={
            "lexical_path_safe": True,
            "resolved_path_safe": True,
            "reparse_free": True,
            "containment_safe": True,
        },
    )
    pending: list[tuple[Path, Mapping[str, Any]]] = [(lexical_root, expected_root_identity)]
    seen_entries: dict[str, _InventoryEntry] = {}
    while pending:
        if cancel_check and cancel_check():
            inventory.complete = False
            inventory.interrupted = True
            break
        current, expected_identity = pending.pop()
        try:
            before = os.lstat(_filesystem_operation_path(current))
        except (FileNotFoundError, PermissionError, OSError) as exc:
            inventory.errors.append(_error_row(current, lexical_root, exc))
            inventory.complete = False
            continue
        if _is_reparse_stat(before):
            inventory.reparse_entries.append(_reparse_row(current, lexical_root, before))
            inventory.complete = False
            continue
        if not stat.S_ISDIR(before.st_mode) or not _identity_matches_stat(expected_identity, before):
            inventory.errors.append(_identity_changed_row(current, lexical_root))
            inventory.complete = False
            continue
        if before_directory_open is not None:
            try:
                before_directory_open(current)
            except (FileNotFoundError, PermissionError, OSError) as exc:
                inventory.errors.append(_error_row(current, lexical_root, exc))
                inventory.complete = False
                continue
        staged: list[tuple[Path, str, str, os.stat_result]] = []
        try:
            with os.scandir(_filesystem_operation_path(current)) as iterator:
                entries = sorted(iterator, key=lambda item: (item.name.casefold(), item.name))
        except (PermissionError, OSError) as exc:
            inventory.errors.append(_error_row(current, lexical_root, exc))
            inventory.complete = False
            continue
        for entry in entries:
            if cancel_check and cancel_check():
                inventory.complete = False
                inventory.interrupted = True
                break
            if entry_limit is not None and inventory.entries_inspected >= entry_limit:
                inventory.complete = False
                inventory.capped = True
                break
            inventory.entries_inspected += 1
            path = current / entry.name
            relative = _relative_display(lexical_root, path)
            normalized_key = _normalized_relative_key(relative)
            try:
                entry_details = entry.stat(follow_symlinks=False)
                details = os.lstat(_filesystem_operation_path(path))
            except (PermissionError, OSError) as exc:
                inventory.errors.append(_error_row(path, lexical_root, exc))
                inventory.complete = False
                continue
            if stat.S_IFMT(entry_details.st_mode) != stat.S_IFMT(details.st_mode):
                inventory.errors.append(_identity_changed_row(path, lexical_root))
                inventory.complete = False
                continue
            staged.append((path, relative, normalized_key, details))
        try:
            after = os.lstat(_filesystem_operation_path(current))
        except (FileNotFoundError, PermissionError, OSError) as exc:
            inventory.errors.append(_error_row(current, lexical_root, exc))
            inventory.complete = False
            if inventory.interrupted or inventory.capped:
                break
            continue
        if _is_reparse_stat(after):
            inventory.reparse_entries.append(_reparse_row(current, lexical_root, after))
            inventory.complete = False
            if inventory.interrupted or inventory.capped:
                break
            continue
        if not _same_filesystem_identity(before, after) or not _identity_matches_stat(expected_identity, after):
            inventory.errors.append(_identity_changed_row(current, lexical_root))
            inventory.complete = False
            if inventory.interrupted or inventory.capped:
                break
            continue
        child_directories: list[tuple[Path, Mapping[str, Any]]] = []
        for path, relative, normalized_key, details in staged:
            if _is_reparse_stat(details):
                inventory.reparse_entries.append(
                    _reparse_row(path, lexical_root, details)
                )
                inventory.complete = False
                continue
            if stat.S_ISDIR(details.st_mode):
                item = _inventory_entry(relative, normalized_key, "directory", details)
                if not _add_tree_entry(inventory, inventory.directories, item, seen_entries):
                    continue
                child_directories.append((path, _stat_identity(details)))
            elif stat.S_ISREG(details.st_mode):
                item = _inventory_entry(relative, normalized_key, "file", details)
                if _add_tree_entry(inventory, inventory.files, item, seen_entries):
                    inventory.file_bytes += int(details.st_size)
            else:
                item = _inventory_entry(relative, normalized_key, "special", details)
                _add_tree_entry(inventory, inventory.special_entries, item, seen_entries)
                inventory.complete = False
        if inventory.interrupted or inventory.capped:
            break
        pending.extend(reversed(child_directories))
    if inventory.casefold_collisions or inventory.errors or inventory.reparse_entries or inventory.special_entries:
        inventory.complete = False
    return inventory


def _compare_inventories(source: _TreeInventory, destination: _TreeInventory) -> dict[str, Any]:
    source_files = set(source.files)
    destination_files = set(destination.files)
    source_directories = set(source.directories)
    destination_directories = set(destination.directories)
    source_file_destination_directory = source_files & destination_directories
    source_directory_destination_file = source_directories & destination_files
    source_only_files = source_files - destination_files - destination_directories
    destination_only_files = destination_files - source_files - source_directories
    source_only_directories = source_directories - destination_directories - destination_files
    destination_only_directories = destination_directories - source_directories - source_files
    size_mismatches = [
        key
        for key in sorted(source_files & destination_files)
        if source.files[key].size_bytes != destination.files[key].size_bytes
    ]
    type_mismatches = sorted(source_file_destination_directory | source_directory_destination_file)
    complete = bool(source.complete and destination.complete)
    exact = lambda value: value if complete else None
    difference_count = (
        len(source_only_files)
        + len(destination_only_files)
        + len(source_only_directories)
        + len(destination_only_directories)
        + len(type_mismatches)
        + len(size_mismatches)
    )
    return {
        "comparison_counts_complete": complete,
        "difference_count": exact(difference_count),
        "sampled_difference_count": difference_count,
        "source_only_file_count": exact(len(source_only_files)),
        "sampled_source_only_file_count": len(source_only_files),
        "destination_only_file_count": exact(len(destination_only_files)),
        "sampled_destination_only_file_count": len(destination_only_files),
        "source_only_directory_count": exact(len(source_only_directories)),
        "sampled_source_only_directory_count": len(source_only_directories),
        "destination_only_directory_count": exact(len(destination_only_directories)),
        "sampled_destination_only_directory_count": len(destination_only_directories),
        "file_directory_type_mismatch_count": exact(len(type_mismatches)),
        "sampled_file_directory_type_mismatch_count": len(type_mismatches),
        "size_mismatch_count": exact(len(size_mismatches)),
        "sampled_size_mismatch_count": len(size_mismatches),
        "skipped_comparison_count": (
            len(source.reparse_entries)
            + len(destination.reparse_entries)
            + len(source.errors)
            + len(destination.errors)
            + len(source.special_entries)
            + len(destination.special_entries)
        ),
        "source_only_file_samples": _entry_samples(source.files, source_only_files),
        "destination_only_file_samples": _entry_samples(destination.files, destination_only_files),
        "source_only_directory_samples": _entry_samples(source.directories, source_only_directories),
        "destination_only_directory_samples": _entry_samples(destination.directories, destination_only_directories),
        "type_mismatch_samples": _mismatch_samples(source, destination, type_mismatches),
        "size_mismatch_samples": [
            {
                "relative_path": source.files[key].relative_path,
                "source_size_bytes": source.files[key].size_bytes,
                "destination_size_bytes": destination.files[key].size_bytes,
            }
            for key in size_mismatches[:MAX_SAMPLE_ROWS]
        ],
    }


def _load_registration(
    db: ReadOnlySQLite,
    mappings: Sequence[LogicalRootMapping],
    source: _TreeInventory,
    destination: _TreeInventory,
) -> tuple[dict[str, _RegisteredEntry], dict[str, Any]]:
    has_hashes = db.object_exists("asset_hashes", ("table", "view"))
    registered: dict[str, _RegisteredEntry] = {}
    invalid_relative_count = 0
    key_collision_count = 0
    per_root: dict[str, dict[str, Any]] = {}
    for mapping in mappings:
        counts = Counter()
        hash_expression = "NULL"
        if has_hashes:
            hash_expression = """
                (
                    SELECT LOWER(TRIM(ah.content_hash))
                    FROM asset_hashes ah
                    WHERE ah.file_id = f.file_id
                      AND LOWER(ah.hash_algorithm) = 'sha256'
                      AND LOWER(COALESCE(ah.status, '')) = 'ok'
                      AND LENGTH(TRIM(COALESCE(ah.content_hash, ''))) = 64
                      AND TRIM(ah.content_hash) NOT GLOB '*[^0-9A-Fa-f]*'
                    ORDER BY ah.hash_id DESC
                    LIMIT 1
                )
            """
        rows = db.iter_all(
            f"""
            SELECT f.file_id, f.relative_path, f.size_bytes,
                   {hash_expression} AS expected_sha256
            FROM files f
            WHERE f.root_name = ?
            ORDER BY f.file_id
            """,
            (mapping.database_root_name,),
            batch_size=2048,
        )
        for row in rows:
            counts["registered_file_count"] += 1
            relative = str(row.get("relative_path") or "").strip()
            if not _is_safe_relative_path(relative):
                invalid_relative_count += 1
                counts["invalid_relative_path_count"] += 1
                continue
            combined = (
                str(PureWindowsPath(mapping.relative_prefix) / PureWindowsPath(relative))
                if mapping.relative_prefix
                else str(PureWindowsPath(relative))
            )
            key = _normalized_relative_key(combined)
            if key in registered:
                key_collision_count += 1
                counts["normalized_key_collision_count"] += 1
                continue
            expected = str(row.get("expected_sha256") or "").strip().lower() or None
            entry = _RegisteredEntry(
                file_id=int(row["file_id"]),
                logical_root_id=mapping.logical_root_id,
                database_root_name=mapping.database_root_name,
                relative_path=combined,
                normalized_key=key,
                recorded_size_bytes=int(row.get("size_bytes") or 0),
                expected_sha256=expected,
            )
            registered[key] = entry
            counts["valid_stored_sha256_count"] += int(expected is not None)
        per_root[mapping.logical_root_id] = dict(counts)

    source_present = sum(key in source.files for key in registered)
    destination_present = sum(key in destination.files for key in registered)
    complete = bool(source.complete and destination.complete and not invalid_relative_count and not key_collision_count)
    return registered, {
        "available": True,
        "query_only": True,
        "assessment_complete": complete,
        "logical_root_mappings": [mapping.to_dict() for mapping in mappings],
        "registered_file_count": len(registered) + invalid_relative_count + key_collision_count,
        "registered_normalized_key_count": len(registered),
        "invalid_relative_path_count": invalid_relative_count,
        "normalized_key_collision_count": key_collision_count,
        "valid_stored_sha256_count": sum(entry.expected_sha256 is not None for entry in registered.values()),
        "source_present_count": source_present,
        "source_missing_count": len(registered) - source_present if source.complete else None,
        "destination_present_count": destination_present,
        "destination_missing_count": len(registered) - destination_present if destination.complete else None,
        "source_physical_unregistered_count": len(set(source.files) - set(registered)) if complete else None,
        "destination_physical_unregistered_count": len(set(destination.files) - set(registered)) if complete else None,
        "per_root": per_root,
    }


def _run_hash_verification(
    options: HashVerificationOptions,
    source: _TreeInventory,
    destination: _TreeInventory,
    registered: Mapping[str, _RegisteredEntry],
    *,
    inventory_complete: bool,
    cancel_check: Callable[[], bool] | None,
    before_file_open: Callable[[Path], None] | None,
) -> dict[str, Any]:
    if options.mode == "none":
        return _hash_disabled()
    if options.mode == "stored-destination" and not registered:
        raise RelocationComparisonError("Stored-destination hashing requires SQLite registration and hash evidence.")
    candidates = _hash_candidates(options.mode, source, destination, registered)
    eligible_total = len(candidates) if inventory_complete else None
    if options.hash_all:
        selected = candidates
        selection_complete = inventory_complete
    else:
        limit = min(int(options.limit or 0), len(candidates))
        if options.sampling == "random":
            selected = random.Random(options.random_seed).sample(candidates, limit)
        else:
            selected = candidates[:limit]
        selection_complete = bool(inventory_complete and limit == len(candidates))
    fingerprint = _checkpoint_fingerprint(options, selected, source.root, destination.root)
    forbidden_roots = (source.root, destination.root)
    checkpoint = _prepare_checkpoint(
        options,
        fingerprint,
        len(selected),
        eligible_total,
        forbidden_roots=forbidden_roots,
    )
    checkpoint_written = bool(options.checkpoint_path is not None and not options.resume)
    prior_next_index = int(checkpoint["next_index"])
    if prior_next_index < 0 or prior_next_index > len(selected):
        raise RelocationCheckpointError("Checkpoint progress is incompatible with the current candidate set.")
    resume_revalidated_count = 0
    interrupted = False
    if options.resume and prior_next_index:
        revalidated = _new_checkpoint(options, fingerprint, len(selected), eligible_total)
        for index in range(prior_next_index):
            if cancel_check and cancel_check():
                interrupted = True
                break
            outcome = _hash_one(
                options.mode,
                selected[index],
                source_root=source.root,
                destination_root=destination.root,
                before_file_open=before_file_open,
            )
            _record_hash_outcome(revalidated, outcome, index)
            resume_revalidated_count += 1
        checkpoint = revalidated
        if not interrupted and options.checkpoint_path is not None:
            _atomic_write_text(
                options.checkpoint_path,
                json.dumps(checkpoint, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
                overwrite=True,
                forbidden_roots=forbidden_roots,
            )
            checkpoint_written = True
    start_index = int(checkpoint["next_index"])
    stop_index = min(len(selected), start_index + options.batch_size)
    for index in range(start_index, stop_index):
        if interrupted:
            break
        if cancel_check and cancel_check():
            interrupted = True
            break
        candidate = selected[index]
        outcome = _hash_one(
            options.mode,
            candidate,
            source_root=source.root,
            destination_root=destination.root,
            before_file_open=before_file_open,
        )
        _record_hash_outcome(checkpoint, outcome, index)
        if options.checkpoint_path is not None:
            _atomic_write_text(
                options.checkpoint_path,
                json.dumps(checkpoint, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
                overwrite=True,
                forbidden_roots=forbidden_roots,
            )
            checkpoint_written = True
    counts = checkpoint["counts"]
    remaining = len(selected) - int(checkpoint["next_index"])
    processing_complete = remaining == 0 and not interrupted
    complete = bool(
        processing_complete
        and int(counts["failed"]) == 0
        and int(counts["skipped"]) == 0
    )
    verification_successful = bool(complete and int(counts["mismatched"]) == 0)
    return {
        "mode": options.mode,
        "sampling": options.sampling,
        "random_seed": options.random_seed if options.sampling == "random" else None,
        "hash_all_requested": options.hash_all,
        "candidate_scope_complete": inventory_complete,
        "eligible_total": eligible_total,
        "selection_complete": selection_complete,
        "complete": complete,
        "processing_complete": processing_complete,
        "verification_successful": verification_successful,
        "interrupted": interrupted,
        "processed": int(counts["processed"]),
        "matched": int(counts["matched"]),
        "mismatched": int(counts["mismatched"]),
        "failed": int(counts["failed"]),
        "skipped": int(counts["skipped"]),
        "remaining": remaining,
        "total": len(selected),
        "batch_size": options.batch_size,
        "checkpoint_enabled": options.checkpoint_path is not None,
        "checkpoint_path": (
            str(options.checkpoint_path)
            if options.checkpoint_path is not None
            else None
        ),
        "checkpoint_fingerprint": fingerprint,
        "resumed": options.resume,
        "resume_revalidated_count": resume_revalidated_count,
        "checkpoint_written": checkpoint_written,
        "mismatch_samples": checkpoint["mismatch_samples"],
        "failure_samples": checkpoint["failure_samples"],
        "skipped_samples": checkpoint["skipped_samples"],
    }


def _hash_candidates(
    mode: str,
    source: _TreeInventory,
    destination: _TreeInventory,
    registered: Mapping[str, _RegisteredEntry],
) -> list[_HashCandidate]:
    if mode == "stored-destination":
        keys = sorted(
            key
            for key, entry in registered.items()
            if entry.expected_sha256 and key in destination.files
        )
    else:
        keys = sorted(set(source.files) & set(destination.files))
    candidates: list[_HashCandidate] = []
    for key in keys:
        source_entry = source.files.get(key)
        destination_entry = destination.files.get(key)
        registered_entry = registered.get(key)
        if destination_entry is None:
            continue
        if source_entry is None:
            source_entry = _InventoryEntry(
                relative_path=destination_entry.relative_path,
                normalized_key=key,
                entry_type="file",
                size_bytes=registered_entry.recorded_size_bytes if registered_entry else 0,
                mtime_ns=0,
            )
        relative = destination_entry.relative_path
        source_path = source.root / Path(PureWindowsPath(relative))
        destination_path = destination.root / Path(PureWindowsPath(relative))
        identity_payload = "|".join(
            [
                key,
                str(registered_entry.file_id if registered_entry else ""),
                str(source_entry.size_bytes or 0),
                str(source_entry.mtime_ns or 0),
                str(source_entry.device),
                str(source_entry.inode),
                str(source_entry.ctime_ns),
                str(destination_entry.size_bytes or 0),
                str(destination_entry.mtime_ns or 0),
                str(destination_entry.device),
                str(destination_entry.inode),
                str(destination_entry.ctime_ns),
                str(registered_entry.expected_sha256 if registered_entry else ""),
            ]
        )
        candidates.append(
            _HashCandidate(
                candidate_id=hashlib.sha256(identity_payload.encode("utf-8")).hexdigest(),
                normalized_key=key,
                relative_path=relative,
                file_id=registered_entry.file_id if registered_entry else None,
                source_path=source_path,
                destination_path=destination_path,
                source_size_bytes=int(source_entry.size_bytes or 0),
                destination_size_bytes=int(destination_entry.size_bytes or 0),
                source_mtime_ns=int(source_entry.mtime_ns or 0),
                destination_mtime_ns=int(destination_entry.mtime_ns or 0),
                expected_sha256=registered_entry.expected_sha256 if registered_entry else None,
                source_entry=source_entry,
                destination_entry=destination_entry,
            )
        )
    return candidates


def _hash_one(
    mode: str,
    candidate: _HashCandidate,
    *,
    source_root: Path,
    destination_root: Path,
    before_file_open: Callable[[Path], None] | None,
) -> dict[str, Any]:
    base = {
        "candidate_id": candidate.candidate_id,
        "file_id": candidate.file_id,
        "relative_path": candidate.relative_path,
    }
    try:
        if mode == "stored-destination":
            if not candidate.expected_sha256:
                return {**base, "status": "skipped", "reason": "stored_sha256_unavailable"}
            actual = _sha256_stable_file(
                candidate.destination_path,
                candidate.destination_entry,
                destination_root,
                before_file_open,
            )
            return {
                **base,
                "status": "matched" if actual == candidate.expected_sha256 else "mismatched",
                "comparison": "destination_vs_stored_sha256",
            }
        source_hash = _sha256_stable_file(
            candidate.source_path,
            candidate.source_entry,
            source_root,
            before_file_open,
        )
        destination_hash = _sha256_stable_file(
            candidate.destination_path,
            candidate.destination_entry,
            destination_root,
            before_file_open,
        )
        return {
            **base,
            "status": "matched" if source_hash == destination_hash else "mismatched",
            "comparison": "source_vs_destination_sha256",
            "stored_source_match": (
                source_hash == candidate.expected_sha256 if candidate.expected_sha256 else None
            ),
            "stored_destination_match": (
                destination_hash == candidate.expected_sha256 if candidate.expected_sha256 else None
            ),
        }
    except RelocationComparisonError:
        return {**base, "status": "failed", "reason": "filesystem_stability_unproven"}
    except (FileNotFoundError, PermissionError, OSError) as exc:
        return {**base, "status": "failed", "reason": type(exc).__name__}


def _prepare_checkpoint(
    options: HashVerificationOptions,
    fingerprint: str,
    total: int,
    eligible_total: int | None,
    *,
    forbidden_roots: Sequence[Path],
) -> dict[str, Any]:
    path = options.checkpoint_path
    if path is None:
        return _new_checkpoint(options, fingerprint, total, eligible_total)
    validate_external_artifact_path(path, forbidden_roots[0], forbidden_roots[1])
    if options.resume:
        if not os.path.exists(_filesystem_operation_path(path)):
            raise RelocationCheckpointError("Requested checkpoint resume but the checkpoint does not exist.")
        try:
            with open(_filesystem_operation_path(path), encoding="utf-8") as handle:
                checkpoint = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise RelocationCheckpointError("Checkpoint could not be read safely.") from exc
        if checkpoint.get("checkpoint_type") != CHECKPOINT_TYPE or checkpoint.get("checkpoint_version") != CHECKPOINT_VERSION:
            raise RelocationCheckpointError("Checkpoint type or version is incompatible.")
        if checkpoint.get("fingerprint") != fingerprint:
            raise RelocationCheckpointError("Checkpoint is stale or incompatible with the current roots, files, or hash request.")
        if int(checkpoint.get("total") or -1) != total:
            raise RelocationCheckpointError("Checkpoint candidate count is incompatible.")
        _validate_checkpoint_progress(checkpoint, total)
        return checkpoint
    if os.path.exists(_filesystem_operation_path(path)) and not options.overwrite_checkpoint:
        raise RelocationCheckpointError("Checkpoint already exists; resume it or explicitly overwrite it.")
    checkpoint = _new_checkpoint(options, fingerprint, total, eligible_total)
    _atomic_write_text(
        path,
        json.dumps(checkpoint, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
        overwrite=options.overwrite_checkpoint,
        forbidden_roots=forbidden_roots,
    )
    return checkpoint


def _validate_checkpoint_progress(checkpoint: Mapping[str, Any], total: int) -> None:
    try:
        next_index = int(checkpoint["next_index"])
        counts = checkpoint["counts"]
        processed = int(counts["processed"])
        outcomes = sum(int(counts[key]) for key in ("matched", "mismatched", "failed", "skipped"))
    except (KeyError, TypeError, ValueError) as exc:
        raise RelocationCheckpointError("Checkpoint progress is malformed.") from exc
    if next_index < 0 or next_index > total or processed != next_index or outcomes != processed:
        raise RelocationCheckpointError("Checkpoint progress counts do not reconcile.")
    if any(int(counts[key]) < 0 for key in ("processed", "matched", "mismatched", "failed", "skipped")):
        raise RelocationCheckpointError("Checkpoint progress counts cannot be negative.")
    for key in ("mismatch_samples", "failure_samples", "skipped_samples"):
        if not isinstance(checkpoint.get(key), list):
            raise RelocationCheckpointError("Checkpoint samples are malformed.")


def _new_checkpoint(
    options: HashVerificationOptions,
    fingerprint: str,
    total: int,
    eligible_total: int | None,
) -> dict[str, Any]:
    now = _utc_now()
    return {
        "checkpoint_type": CHECKPOINT_TYPE,
        "checkpoint_version": CHECKPOINT_VERSION,
        "fingerprint": fingerprint,
        "hash_mode": options.mode,
        "sampling": options.sampling,
        "random_seed": options.random_seed if options.sampling == "random" else None,
        "hash_all_requested": options.hash_all,
        "eligible_total": eligible_total,
        "total": total,
        "next_index": 0,
        "counts": {"processed": 0, "matched": 0, "mismatched": 0, "failed": 0, "skipped": 0},
        "mismatch_samples": [],
        "failure_samples": [],
        "skipped_samples": [],
        "created_at": now,
        "updated_at": now,
    }


def _checkpoint_fingerprint(
    options: HashVerificationOptions,
    candidates: Sequence[_HashCandidate],
    source_root: Path,
    destination_root: Path,
) -> str:
    digest = hashlib.sha256()
    header = {
        "checkpoint_version": CHECKPOINT_VERSION,
        "mode": options.mode,
        "sampling": options.sampling,
        "random_seed": options.random_seed,
        "hash_all": options.hash_all,
        "limit": options.limit,
        "source_root": os.path.normcase(str(source_root)),
        "destination_root": os.path.normcase(str(destination_root)),
    }
    digest.update(json.dumps(header, sort_keys=True).encode("utf-8"))
    for candidate in candidates:
        digest.update(candidate.candidate_id.encode("ascii"))
    return digest.hexdigest()


def _atomic_write_text(
    path: Path,
    text: str,
    *,
    overwrite: bool,
    forbidden_roots: Sequence[Path] = (),
) -> None:
    target = _absolute_artifact_path(path)
    if forbidden_roots:
        validate_external_artifact_path(target, forbidden_roots[0], forbidden_roots[1])
    os.makedirs(_filesystem_operation_path(target.parent), exist_ok=True)
    if forbidden_roots:
        validate_external_artifact_path(target, forbidden_roots[0], forbidden_roots[1])
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=_filesystem_operation_path(target.parent),
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if forbidden_roots:
            validate_external_artifact_path(target, forbidden_roots[0], forbidden_roots[1])
        if overwrite:
            os.replace(
                _filesystem_operation_path(temporary),
                _filesystem_operation_path(target),
            )
        else:
            os.link(
                _filesystem_operation_path(temporary),
                _filesystem_operation_path(target),
            )
            os.unlink(_filesystem_operation_path(temporary))
    except Exception:
        try:
            os.unlink(_filesystem_operation_path(temporary))
        except OSError:
            pass
        raise


def _base_result(
    request: RelocationComparisonRequest,
    started_at: str,
    repository_root: Path | None,
) -> dict[str, Any]:
    return {
        "manifest_type": MANIFEST_TYPE,
        "manifest_version": MANIFEST_VERSION,
        "started_at": started_at,
        "completed_at": None,
        "repository_commit": _repository_commit(repository_root),
        "comparison_mode": "complete" if request.inventory_limit is None else "bounded",
        "inventory_limit": request.inventory_limit,
        "source_root": str(_ordinary_windows_path(request.source_root)),
        "destination_root": str(_ordinary_windows_path(request.destination_root)),
        "logical_root_mappings": [mapping.to_dict() for mapping in request.logical_root_mappings],
        "status": "running",
        "completion_status": "partial",
        "comparison_complete": False,
        "read_only": True,
        "apply_enabled": False,
        "database_written": False,
        "files_written": False,
        "comparison_tree_files_written": False,
        "source_files_written": False,
        "destination_files_written": False,
        "artifacts": {
            "manifest_path": None,
            "markdown_path": None,
            "checkpoint_path": (
                str(request.hash_options.checkpoint_path)
                if request.hash_options.checkpoint_path is not None
                else None
            ),
            "checkpoint_written": False,
            "artifact_files_written": 0,
            "ordinary_files_written": False,
        },
    }


def _registration_unavailable() -> dict[str, Any]:
    return {
        "available": False,
        "query_only": None,
        "assessment_complete": False,
        "logical_root_mappings": [],
        "registered_file_count": None,
        "valid_stored_sha256_count": None,
        "source_present_count": None,
        "source_missing_count": None,
        "destination_present_count": None,
        "destination_missing_count": None,
        "source_physical_unregistered_count": None,
        "destination_physical_unregistered_count": None,
        "reason": "No SQLite database was supplied.",
    }


def _hash_disabled() -> dict[str, Any]:
    return {
        "mode": "none",
        "sampling": None,
        "random_seed": None,
        "hash_all_requested": False,
        "candidate_scope_complete": False,
        "eligible_total": None,
        "selection_complete": False,
        "complete": True,
        "processing_complete": True,
        "verification_successful": True,
        "interrupted": False,
        "processed": 0,
        "matched": 0,
        "mismatched": 0,
        "failed": 0,
        "skipped": 0,
        "remaining": 0,
        "total": 0,
        "checkpoint_enabled": False,
        "checkpoint_path": None,
        "resumed": False,
        "resume_revalidated_count": 0,
        "checkpoint_written": False,
        "mismatch_samples": [],
        "failure_samples": [],
        "skipped_samples": [],
    }


def _warnings(
    source: _TreeInventory,
    destination: _TreeInventory,
    registration: Mapping[str, Any],
    hashes: Mapping[str, Any],
) -> list[str]:
    warnings: list[str] = []
    if not source.complete or not destination.complete:
        warnings.append("Physical inventory is partial; discrepancy and missing-file totals are not complete.")
    if source.reparse_entries or destination.reparse_entries:
        warnings.append("Reparse entries were rejected and not traversed.")
    if source.errors or destination.errors:
        warnings.append("Permission or filesystem inspection errors prevented complete comparison.")
    if registration.get("available") and not registration.get("assessment_complete"):
        warnings.append("Registration coverage is partial because physical inventory or path evidence is incomplete.")
    if hashes.get("mode") != "none" and not hashes.get("complete"):
        warnings.append("Hash verification is partial; remaining candidates were not treated as verified.")
    if hashes.get("mode") != "none" and hashes.get("selection_complete") is False:
        warnings.append(
            "FULL ELIGIBLE CONTENT COVERAGE WAS NOT VERIFIED: hash results cover only the selected bounded sample."
        )
    warnings.append("Relocation apply, configuration cutover, rollback, and source deletion remain unavailable.")
    return warnings


def _normalize_mapping(mapping: LogicalRootMapping) -> LogicalRootMapping:
    logical_root_id = str(mapping.logical_root_id or "").strip()
    database_root_name = str(mapping.database_root_name or "").strip()
    relative_prefix = str(mapping.relative_prefix or "").strip()
    if not logical_root_id or not database_root_name:
        raise RelocationComparisonError("Logical-root mappings require nonempty logical and database root names.")
    if relative_prefix and not _is_safe_relative_path(relative_prefix):
        raise RelocationComparisonError(f"Unsafe logical-root relative prefix: {relative_prefix!r}")
    return LogicalRootMapping(logical_root_id, database_root_name, _relative_display_text(relative_prefix))


def _absolute_artifact_path(path: Path | str) -> Path:
    _reject_explicit_empty_path(path, label="artifact")
    supplied = _ordinary_windows_path(path)
    return Path(os.path.abspath(supplied))


def _comparison_root_relationship_errors(
    source: Path,
    destination: Path,
    source_safety: Mapping[str, Any],
    destination_safety: Mapping[str, Any],
) -> list[str]:
    source_identity = source_safety.get("identity") or {}
    destination_identity = destination_safety.get("identity") or {}
    if _identity_mappings_equal(source_identity, destination_identity):
        return ["Source and destination resolve to the same filesystem directory."]
    if _path_is_equal_or_beneath(destination, source) or _ancestor_chain_contains_identity(
        destination, source_identity
    ):
        return ["Destination must not be equal to or contained beneath the source tree."]
    if _path_is_equal_or_beneath(source, destination) or _ancestor_chain_contains_identity(
        source, destination_identity
    ):
        return ["Source must not be equal to or contained beneath the destination tree."]
    return []


def validate_external_artifact_path(
    path: Path | str,
    source_root: Path,
    destination_root: Path,
) -> Path:
    """Prove an artifact target is external and has no existing reparse ancestor."""
    candidate = _absolute_artifact_path(path)
    roots = (
        _validated_lexical_absolute(source_root),
        _validated_lexical_absolute(destination_root),
    )
    root_identities = tuple(
        _stat_identity(os.lstat(_filesystem_operation_path(root))) for root in roots
    )
    for root in roots:
        if _path_is_equal_or_beneath(candidate, root):
            raise RelocationComparisonError("Artifact targets must remain outside both comparison trees.")

    deepest_existing: Path | None = None
    for component in _path_components(candidate):
        try:
            details = os.lstat(_filesystem_operation_path(component))
        except FileNotFoundError:
            break
        except (PermissionError, OSError) as exc:
            raise RelocationComparisonError(
                f"Artifact path safety could not be proven: {type(exc).__name__}."
            ) from exc
        if _is_reparse_stat(details):
            raise RelocationComparisonError(
                "Artifact path traversal includes a symlink, junction, mount point, or reparse point."
            )
        if any(_identity_mappings_equal(_stat_identity(details), root_identity) for root_identity in root_identities):
            raise RelocationComparisonError("Artifact target aliases or descends from a comparison tree.")
        deepest_existing = component
    if deepest_existing is None:
        raise RelocationComparisonError("Artifact path safety could not identify an existing ancestor.")
    try:
        resolved_ancestor = _resolve_filesystem_path(deepest_existing)
        suffix = candidate.relative_to(deepest_existing)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RelocationComparisonError("Artifact path containment could not be proven.") from exc
    projected = resolved_ancestor.joinpath(suffix)
    for root in roots:
        if _path_is_equal_or_beneath(projected, root):
            raise RelocationComparisonError("Artifact target resolves into a comparison tree.")
    return candidate


def validate_distinct_artifact_targets(
    file_paths: Sequence[Path | str],
    *,
    directory_paths: Sequence[Path | str] = (),
) -> None:
    """Reject colliding files and files that would obstruct an artifact directory."""
    files = [_absolute_artifact_path(path) for path in file_paths]
    directories = [_absolute_artifact_path(path) for path in directory_paths]
    for index, first in enumerate(files):
        for second in files[index + 1 :]:
            if _artifact_targets_alias(first, second):
                raise RelocationComparisonError(
                    "Artifact file targets must be distinct and must not alias each other."
                )
        for directory in directories:
            if _artifact_file_obstructs_directory(first, directory):
                raise RelocationComparisonError(
                    "Artifact file targets must not equal or contain an output-directory target."
                )


def _artifact_targets_alias(first: Path, second: Path) -> bool:
    if _path_is_equal_or_beneath(first, second) and _path_is_equal_or_beneath(second, first):
        return True
    first_projected = _projected_artifact_path(first)
    second_projected = _projected_artifact_path(second)
    if _path_is_equal_or_beneath(first_projected, second_projected) and _path_is_equal_or_beneath(
        second_projected, first_projected
    ):
        return True
    try:
        first_stat = os.lstat(_filesystem_operation_path(first))
        second_stat = os.lstat(_filesystem_operation_path(second))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (PermissionError, OSError) as exc:
        raise RelocationComparisonError(
            f"Artifact target identity could not be proven: {type(exc).__name__}."
        ) from exc
    return _same_filesystem_identity(first_stat, second_stat)


def _artifact_file_obstructs_directory(file_path: Path, directory_path: Path) -> bool:
    """Return whether a file target equals or is an ancestor of a directory target."""
    if _artifact_targets_alias(file_path, directory_path):
        return True
    if _path_is_equal_or_beneath(directory_path, file_path):
        return True
    return _path_is_equal_or_beneath(
        _projected_artifact_path(directory_path),
        _projected_artifact_path(file_path),
    )


def _projected_artifact_path(path: Path) -> Path:
    candidate = _absolute_artifact_path(path)
    deepest_existing: Path | None = None
    for component in _path_components(candidate):
        try:
            os.lstat(_filesystem_operation_path(component))
        except (FileNotFoundError, NotADirectoryError):
            break
        except (PermissionError, OSError) as exc:
            raise RelocationComparisonError(
                f"Artifact path identity could not be proven: {type(exc).__name__}."
            ) from exc
        deepest_existing = component
    if deepest_existing is None:
        return candidate
    try:
        return _resolve_filesystem_path(deepest_existing).joinpath(
            candidate.relative_to(deepest_existing)
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise RelocationComparisonError("Artifact path identity could not be proven.") from exc


def _path_is_equal_or_beneath(path: Path, parent: Path) -> bool:
    path_text = os.path.normcase(os.path.abspath(path)).casefold()
    parent_text = os.path.normcase(os.path.abspath(parent)).casefold()
    try:
        common = os.path.commonpath((path_text, parent_text))
    except ValueError:
        return False
    return common.casefold() == parent_text


def _ancestor_chain_contains_identity(path: Path, identity: Mapping[str, Any]) -> bool:
    for component in _path_components(path):
        try:
            details = os.lstat(_filesystem_operation_path(component))
        except (FileNotFoundError, PermissionError, OSError):
            return False
        if _identity_matches_stat(identity, details):
            return True
    return False


def _stat_identity(details: os.stat_result) -> dict[str, int]:
    return {
        "device": int(details.st_dev),
        "inode": int(details.st_ino),
        "file_type": int(stat.S_IFMT(details.st_mode)),
    }


def _identity_mappings_equal(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    if not first or not second:
        return False
    first_device = int(first.get("device") or 0)
    first_inode = int(first.get("inode") or 0)
    second_device = int(second.get("device") or 0)
    second_inode = int(second.get("inode") or 0)
    return bool(
        first_inode
        and second_inode
        and first_device == second_device
        and first_inode == second_inode
        and int(first.get("file_type") or 0) == int(second.get("file_type") or 0)
    )


def _identity_matches_stat(identity: Mapping[str, Any], details: os.stat_result) -> bool:
    return _identity_mappings_equal(identity, _stat_identity(details))


def _same_filesystem_identity(first: os.stat_result, second: os.stat_result) -> bool:
    return _identity_mappings_equal(_stat_identity(first), _stat_identity(second))


def _inventory_entry(
    relative: str,
    normalized_key: str,
    entry_type: str,
    details: os.stat_result,
) -> _InventoryEntry:
    return _InventoryEntry(
        relative_path=relative,
        normalized_key=normalized_key,
        entry_type=entry_type,
        size_bytes=int(details.st_size) if entry_type == "file" else None,
        mtime_ns=int(details.st_mtime_ns),
        device=int(details.st_dev),
        inode=int(details.st_ino),
        ctime_ns=int(details.st_ctime_ns),
        file_attributes=int(getattr(details, "st_file_attributes", 0) or 0),
    )


def _reparse_row(path: Path, root: Path, details: os.stat_result) -> dict[str, Any]:
    return {
        "relative_path": _relative_display(root, path),
        "reparse_type": _reparse_type(details),
        "traversal_skipped": True,
        "containment_safe": False,
    }


def _identity_changed_row(path: Path, root: Path) -> dict[str, Any]:
    return {
        "relative_path": _relative_display(root, path),
        "error_type": "FilesystemIdentityChanged",
        "message": "Filesystem identity changed between validation and use.",
    }


def _normalized_windows_absolute_path(raw_path: str) -> tuple[str, str]:
    """Validate raw Windows absolute-path grammar before normalizing it."""
    raw_components = re.split(r"[\\/]", raw_path)
    has_namespace_or_unc_prefix = (
        len(raw_components) >= 3
        and raw_components[0] == ""
        and raw_components[1] == ""
    )
    if has_namespace_or_unc_prefix and raw_components[2] == ".":
        raise RelocationComparisonError("Windows device paths are not supported.")
    if (
        has_namespace_or_unc_prefix
        and raw_components[2].startswith("?")
        and raw_components[2] != "?"
    ):
        raise RelocationComparisonError(
            "Unsupported Windows extended-length path namespace."
        )
    if any(part in {".", ".."} for part in raw_components):
        raise RelocationComparisonError(
            "Windows filesystem operation paths may not contain dot or traversal segments."
        )
    if has_namespace_or_unc_prefix:
        namespace_component = raw_components[2]
        if namespace_component == "?":
            namespace_body = raw_components[3:]
            if (
                namespace_body
                and namespace_body[0].casefold() == "unc"
                and (
                    len(namespace_body) < 3
                    or not namespace_body[1]
                    or not namespace_body[2]
                )
            ):
                raise RelocationComparisonError(
                    "Windows UNC filesystem operation paths require a server and share."
                )
        elif (
            len(raw_components) < 4
            or not raw_components[2]
            or not raw_components[3]
        ):
            raise RelocationComparisonError(
                "Windows UNC filesystem operation paths require a server and share."
            )

    raw_windows_path = raw_path.replace("/", "\\")
    folded = raw_windows_path.casefold()
    if folded.startswith("\\\\.\\"):
        raise RelocationComparisonError("Windows device paths are not supported.")
    if raw_windows_path.startswith("\\\\?") and not folded.startswith(
        WINDOWS_EXTENDED_PATH_PREFIX.casefold()
    ):
        raise RelocationComparisonError(
            "Unsupported Windows extended-length path namespace."
        )
    if any(part in {".", ".."} for part in raw_windows_path.split("\\")):
        raise RelocationComparisonError(
            "Windows filesystem operation paths may not contain dot or traversal segments."
        )
    raw_components = raw_windows_path.split("\\")
    if folded.startswith(WINDOWS_EXTENDED_PATH_PREFIX.casefold()):
        raw_components = raw_components[3:]
    if any(part in {"?", "??"} for part in raw_components):
        raise RelocationComparisonError(
            "Nested Windows namespace markers are not supported."
        )

    def normalized_drive_absolute(candidate: str) -> str | None:
        if ":" in candidate and (
            candidate.count(":") != 1
            or len(candidate) < 3
            or candidate[1] != ":"
        ):
            raise RelocationComparisonError(
                "Windows drive filesystem operation paths permit only the drive-designator colon."
            )
        drive, tail = ntpath.splitdrive(candidate)
        if (
            len(drive) != 2
            or not drive[0].isascii()
            or not drive[0].isalpha()
            or drive[1] != ":"
            or not tail.startswith("\\")
        ):
            return None
        normalized = ntpath.normpath(candidate)
        normalized_drive, normalized_tail = ntpath.splitdrive(normalized)
        if (
            normalized_drive.casefold() != drive.casefold()
            or not normalized_tail.startswith("\\")
        ):
            return None
        return normalized

    def normalized_unc_body(candidate: str) -> str:
        if ":" in candidate:
            raise RelocationComparisonError(
                "Windows UNC filesystem operation paths may not contain colons."
            )
        parts = candidate.split("\\")
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise RelocationComparisonError(
                "Windows UNC filesystem operation paths require a server and share."
            )
        if parts[0].startswith(("?", ".")) or parts[1].startswith("?"):
            raise RelocationComparisonError(
                "Unsupported Windows namespace-like UNC server or share component."
            )
        normalized = ntpath.normpath("\\\\" + candidate)
        if not normalized.startswith("\\\\"):
            raise RelocationComparisonError(
                "Windows UNC filesystem operation paths require a server and share."
            )
        normalized_body = normalized[2:]
        normalized_parts = normalized_body.split("\\")
        if (
            len(normalized_parts) < 2
            or not normalized_parts[0]
            or not normalized_parts[1]
        ):
            raise RelocationComparisonError(
                "Windows UNC filesystem operation paths require a server and share."
            )
        return normalized_body

    if folded.startswith(WINDOWS_EXTENDED_PATH_PREFIX.casefold()):
        extended_body = raw_windows_path[len(WINDOWS_EXTENDED_PATH_PREFIX) :]
        folded_body = extended_body.casefold()
        if folded_body == "unc" or folded_body.startswith("unc\\"):
            if not folded_body.startswith("unc\\"):
                raise RelocationComparisonError(
                    "Windows UNC filesystem operation paths require a server and share."
                )
            return "unc", normalized_unc_body(extended_body[len("UNC\\") :])
        normalized_drive = normalized_drive_absolute(extended_body)
        if normalized_drive is not None:
            return "drive", normalized_drive
        raise RelocationComparisonError(
            "Unsupported Windows extended-length path namespace."
        )

    if raw_windows_path.startswith("\\\\"):
        return "unc", normalized_unc_body(raw_windows_path[2:])

    normalized_drive = normalized_drive_absolute(raw_windows_path)
    if normalized_drive is not None:
        return "drive", normalized_drive
    raise RelocationComparisonError("Windows filesystem operation paths must be absolute.")


def _filesystem_operation_path(path: Path | str) -> str:
    """Render an absolute path for filesystem I/O without changing logical identity."""
    rendered = os.fspath(path)
    if os.name != "nt":
        return rendered
    path_kind, normalized = _normalized_windows_absolute_path(str(rendered))
    if path_kind == "unc":
        return WINDOWS_EXTENDED_UNC_PREFIX + normalized
    return WINDOWS_EXTENDED_PATH_PREFIX + normalized


def _ordinary_windows_path(
    path: Path | str,
    *,
    allow_relative: bool = True,
) -> Path:
    rendered = os.fspath(path)
    if os.name != "nt":
        return Path(rendered)
    raw_windows_path = str(rendered)
    raw_components = re.split(r"[\\/]", raw_windows_path)
    requires_absolute_validation = bool(
        ":" in raw_windows_path
        or raw_windows_path.startswith(("\\", "/"))
        or any(part in {"?", "??"} for part in raw_components)
    )
    if allow_relative and not requires_absolute_validation:
        if any(part in {".", ".."} for part in raw_components):
            raise RelocationComparisonError(
                "Relative artifact paths may not contain dot or traversal segments."
            )
        windows_path = raw_windows_path.replace("/", "\\")
        return Path(windows_path)
    path_kind, normalized = _normalized_windows_absolute_path(raw_windows_path)
    if path_kind == "unc":
        return Path("\\\\" + normalized)
    return Path(normalized)


def _resolve_filesystem_path(path: Path | str) -> Path:
    resolved = Path(_filesystem_operation_path(path)).resolve(strict=True)
    return _ordinary_windows_path(resolved)


def _validated_lexical_absolute(path: Path) -> Path:
    supplied = _ordinary_windows_path(path)
    if not supplied.is_absolute():
        raise RelocationComparisonError("Comparison roots must be absolute paths.")
    if any(part in {".", ".."} for part in supplied.parts):
        raise RelocationComparisonError("Comparison roots may not contain dot or traversal segments.")
    return Path(os.path.abspath(supplied))


def _relative_prefix(parent: Path, child: Path) -> str:
    try:
        common = os.path.commonpath((str(parent), str(child)))
    except ValueError as exc:
        raise RelocationComparisonError("Configured root is on a different volume from the comparison source.") from exc
    if os.path.normcase(common) != os.path.normcase(str(parent)):
        raise RelocationComparisonError("Configured root is outside the comparison source.")
    relative = os.path.relpath(child, parent)
    return "" if relative == "." else _relative_display_text(relative)


def _path_components(path: Path) -> list[Path]:
    return [*reversed(path.parents), path]


def _is_reparse_stat(details: os.stat_result) -> bool:
    attributes = int(getattr(details, "st_file_attributes", 0) or 0)
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", WINDOWS_REPARSE_ATTRIBUTE) or WINDOWS_REPARSE_ATTRIBUTE)
    return stat.S_ISLNK(details.st_mode) or bool(attributes & reparse_flag)


def _reparse_type(details: os.stat_result) -> str:
    tag = int(getattr(details, "st_reparse_tag", 0) or 0)
    if stat.S_ISLNK(details.st_mode) or tag == WINDOWS_SYMLINK_TAG:
        return "symbolic_link"
    if tag == WINDOWS_MOUNT_POINT_TAG:
        return "junction_or_mount_point"
    if tag:
        return f"other_reparse_point_{tag:#x}"
    return "other_reparse_point"


def _add_entry(
    entries: dict[str, _InventoryEntry],
    item: _InventoryEntry,
    collisions: list[dict[str, Any]],
) -> bool:
    existing = entries.get(item.normalized_key)
    if existing is not None and existing.relative_path != item.relative_path:
        collisions.append(
            {
                "normalized_key": item.normalized_key,
                "first_relative_path": existing.relative_path,
                "second_relative_path": item.relative_path,
            }
        )
        return False
    entries[item.normalized_key] = item
    return True


def _add_tree_entry(
    inventory: _TreeInventory,
    entries: dict[str, _InventoryEntry],
    item: _InventoryEntry,
    seen_entries: dict[str, _InventoryEntry],
) -> bool:
    existing = seen_entries.get(item.normalized_key)
    if existing is not None and (
        existing.relative_path != item.relative_path or existing.entry_type != item.entry_type
    ):
        inventory.casefold_collisions.append(
            {
                "normalized_key": item.normalized_key,
                "first_relative_path": existing.relative_path,
                "first_entry_type": existing.entry_type,
                "second_relative_path": item.relative_path,
                "second_entry_type": item.entry_type,
            }
        )
        inventory.complete = False
        return False
    seen_entries[item.normalized_key] = item
    entries[item.normalized_key] = item
    return True


def _error_row(path: Path, root: Path, exc: BaseException) -> dict[str, Any]:
    message = str(getattr(exc, "strerror", "") or type(exc).__name__)
    return {
        "relative_path": _relative_display(root, path),
        "error_type": type(exc).__name__,
        "message": message,
    }


def _relative_display(root: Path, path: Path) -> str:
    try:
        relative = os.path.relpath(path, root)
    except ValueError:
        return "<outside-root>"
    return _relative_display_text(relative)


def _relative_display_text(value: str) -> str:
    return str(PureWindowsPath(str(value).replace("/", "\\")))


def _normalized_relative_key(value: str) -> str:
    return os.path.normpath(_relative_display_text(value)).casefold()


def _is_safe_relative_path(value: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    path = PureWindowsPath(text.replace("/", "\\"))
    return not path.is_absolute() and not path.drive and not path.root and all(part not in {".", ".."} for part in path.parts)


def _entry_samples(
    entries: Mapping[str, _InventoryEntry],
    keys: Iterable[str],
) -> list[dict[str, Any]]:
    return [
        {
            "relative_path": entries[key].relative_path,
            "entry_type": entries[key].entry_type,
            "size_bytes": entries[key].size_bytes,
        }
        for key in sorted(keys)[:MAX_SAMPLE_ROWS]
    ]


def _mismatch_samples(
    source: _TreeInventory,
    destination: _TreeInventory,
    keys: Sequence[str],
) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    for key in keys[:MAX_SAMPLE_ROWS]:
        source_entry = source.files.get(key) or source.directories.get(key)
        destination_entry = destination.files.get(key) or destination.directories.get(key)
        samples.append(
            {
                "relative_path": (source_entry or destination_entry).relative_path,
                "source_type": source_entry.entry_type if source_entry else None,
                "destination_type": destination_entry.entry_type if destination_entry else None,
            }
        )
    return samples


def _append_bounded(rows: list[dict[str, Any]], row: dict[str, Any]) -> None:
    if len(rows) < MAX_SAMPLE_ROWS:
        rows.append(row)


def _record_hash_outcome(checkpoint: dict[str, Any], outcome: Mapping[str, Any], index: int) -> None:
    status_value = str(outcome.get("status") or "")
    if status_value not in {"matched", "mismatched", "failed", "skipped"}:
        raise RelocationCheckpointError("Hash outcome status is invalid.")
    checkpoint["counts"]["processed"] += 1
    checkpoint["counts"][status_value] += 1
    if status_value == "mismatched":
        _append_bounded(checkpoint["mismatch_samples"], dict(outcome))
    elif status_value == "failed":
        _append_bounded(checkpoint["failure_samples"], dict(outcome))
    elif status_value == "skipped":
        _append_bounded(checkpoint["skipped_samples"], dict(outcome))
    checkpoint["next_index"] = index + 1
    checkpoint["updated_at"] = _utc_now()


def _sha256_stable_file(
    path: Path,
    expected: _InventoryEntry,
    root: Path,
    before_file_open: Callable[[Path], None] | None,
) -> str:
    candidate = _validated_lexical_absolute(path)
    root_path = _validated_lexical_absolute(root)
    if not _path_is_equal_or_beneath(candidate, root_path):
        raise RelocationComparisonError("Hash candidate is outside its approved comparison root.")
    _assert_existing_path_reparse_free(candidate)
    before = os.lstat(_filesystem_operation_path(candidate))
    if _is_reparse_stat(before) or not stat.S_ISREG(before.st_mode):
        raise RelocationComparisonError("Hash candidate is not a stable regular file.")
    if not _inventory_entry_matches_stat(expected, before):
        raise RelocationComparisonError("Hash candidate changed after inventory.")
    if before_file_open is not None:
        before_file_open(candidate)

    descriptor = os.open(
        _filesystem_operation_path(candidate),
        os.O_RDONLY | int(getattr(os, "O_BINARY", 0) or 0),
    )
    try:
        opened = os.fstat(descriptor)
        if not _same_filesystem_identity(before, opened) or not _inventory_entry_matches_stat(expected, opened):
            raise RelocationComparisonError("Hash candidate changed before it was opened.")
        digest = hashlib.sha256()
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        after_handle = os.fstat(descriptor)
        if not _same_filesystem_identity(opened, after_handle) or not _inventory_entry_matches_stat(
            expected, after_handle
        ):
            raise RelocationComparisonError("Hash candidate changed while it was read.")
    finally:
        os.close(descriptor)

    _assert_existing_path_reparse_free(candidate)
    after_path = os.lstat(_filesystem_operation_path(candidate))
    if not _same_filesystem_identity(opened, after_path) or not _inventory_entry_matches_stat(
        expected, after_path
    ):
        raise RelocationComparisonError("Hash candidate path changed after it was read.")
    return digest.hexdigest()


def _assert_existing_path_reparse_free(path: Path) -> None:
    for component in _path_components(path):
        details = os.lstat(_filesystem_operation_path(component))
        if _is_reparse_stat(details):
            raise RelocationComparisonError(
                "Filesystem traversal includes a symlink, junction, mount point, or reparse point."
            )


def _inventory_entry_matches_stat(expected: _InventoryEntry, details: os.stat_result) -> bool:
    return bool(
        _identity_matches_stat(
            {
                "device": expected.device,
                "inode": expected.inode,
                "file_type": stat.S_IFREG,
            },
            details,
        )
        and int(details.st_size) == int(expected.size_bytes or 0)
        and int(details.st_mtime_ns) == int(expected.mtime_ns or 0)
    )


def _repository_commit(repository_root: Path | None) -> str | None:
    if repository_root is None:
        return None
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repository_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip() or None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
