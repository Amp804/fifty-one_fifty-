"""Database-authoritative, preview-first legacy asset-identity UUID backfill.

This module deliberately has no filesystem ledger or prepared-pair artifacts.
Once a ``prepared`` checkpoint is committed, its SQLite payload is the only
source of the batch's UUID values on recovery.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from library_manager.asset_identity import (
    ASSET_IDENTITY_RETIREMENT_TABLE,
    ASSET_IDENTITY_SCHEMA_LABEL,
    ASSET_IDENTITY_SCHEMA_VERSION,
    ASSET_IDENTITY_TABLE,
    _insert_asset_identity_prevalidated,
    asset_identity_schema_definition_fingerprint,
    inspect_asset_identity_schema_connection,
    require_asset_identity_schema,
    validate_asset_id,
)
from library_manager.db.verified_sqlite_backup import (
    VerifiedSQLiteBackup,
    VerifiedSQLiteBackupError,
    VerifiedSQLiteBackupPolicy,
    _object_identity,
)
from library_manager.guarded_operation_checkpoint import (
    GuardedOperationCheckpointError,
    GuardedOperationCommitOutcomeError,
    GuardedOperationDeadlineError,
    GuardedOperationPreconditionError,
    append_committed_checkpoint,
    append_mapping_applied_checkpoint,
    append_prepared_checkpoint,
    complete_guarded_operation,
    initialize_guarded_operation,
    inspect_guarded_operation,
    inspect_guarded_operation_checkpoint_schema_connection,
    require_guarded_operation_checkpoint_schema,
    retrieve_prepared_payload,
    verify_guarded_operation_chain,
    _install_deny_functions,
)
from library_manager.path_identity import canonical_absolute_path_key, path_is_equal_or_beneath
from library_manager.config import load_config
from library_manager.ingestion_registration import (
    _normalized_registration_profile,
    registration_database_target_summary,
)


BACKFILL_ACKNOWLEDGEMENT = "BACKFILL_ASSET_IDENTITY_UUIDS"
BACKFILL_OPERATION_KIND = "asset_identity_uuid_backfill.v1"
BACKFILL_DESCRIPTOR_VERSION = "asset-identity-uuid-backfill-descriptor.v1"
PREPARED_PAYLOAD_VERSION = "asset-identity-uuid-prepared-payload.v1"
MAPPING_EFFECT_VERSION = "guarded-operation-mapping-effect.v1"
DEFAULT_BATCH_SIZE = 5_000
MAX_BATCH_SIZE = 10_000
DEFAULT_COLLISION_RETRY_LIMIT = 8
MAX_COLLISION_RETRY_LIMIT = 128
DEFAULT_TIMEOUT_SECONDS = 24 * 60 * 60
MAX_TIMEOUT_SECONDS = 7 * 24 * 60 * 60


def _source_journal_mode(conn: sqlite3.Connection) -> str:
    """Return the live source journal mode as a descriptor-bound fact."""

    row = conn.execute("PRAGMA journal_mode").fetchone()
    if (
        row is None
        or len(row) != 1
        or not isinstance(row[0], str)
        or not row[0].strip()
    ):
        raise ValueError("source journal mode inspection failed")
    return row[0].strip().lower()


class AssetIdentityBackfillError(RuntimeError):
    """A bounded, fail-closed backfill error suitable for machine output."""

    def __init__(self, classification: str) -> None:
        self.classification = classification
        super().__init__(classification)


@dataclass(frozen=True)
class BackfillRequest:
    database_path: Path
    backup_directory: Path
    apply: bool = False
    resume: bool = False
    preview_digest: str | None = None
    acknowledgement: str | None = None
    operation_id: str | None = None
    requested_by: str | None = None
    reason: str | None = None
    batch_size: int = DEFAULT_BATCH_SIZE
    collision_retry_limit: int = DEFAULT_COLLISION_RETRY_LIMIT
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    profile: str = "fixture"


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _canonical_digest(value: Any) -> str:
    return _sha256(_canonical_bytes(value))


def _utc_timestamp() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _normalized_text(value: Any, field: str, maximum: int, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if type(value) is not str:
        raise ValueError(f"{field} must be text")
    normalized = " ".join(value.split())
    if not normalized or len(normalized.encode("utf-8")) > maximum:
        raise ValueError(f"{field} is invalid")
    return normalized


def _normalized_hash(value: Any) -> str:
    if type(value) is not str or len(value) != 64 or value.lower() != value or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("preview_digest must be a lowercase SHA-256")
    return value


def _normalized_options(request: BackfillRequest, *, apply: bool) -> dict[str, Any]:
    if type(request.batch_size) is not int or not 1 <= request.batch_size <= MAX_BATCH_SIZE:
        raise ValueError("batch_size is invalid")
    if type(request.collision_retry_limit) is not int or not 1 <= request.collision_retry_limit <= MAX_COLLISION_RETRY_LIMIT:
        raise ValueError("collision_retry_limit is invalid")
    if type(request.timeout_seconds) is not int or not 1 <= request.timeout_seconds <= MAX_TIMEOUT_SECONDS:
        raise ValueError("timeout_seconds is invalid")
    profile = _normalized_registration_profile(request.profile)
    # Provenance is descriptor material, so an authorization-capable preview
    # must bind the same normalized values which apply will later require.
    requested_by = _normalized_text(request.requested_by, "requested_by", 128, required=True)
    reason = _normalized_text(request.reason, "reason", 256, required=True)
    return {
        "batch_size": request.batch_size,
        "collision_retry_limit": request.collision_retry_limit,
        "timeout_seconds": request.timeout_seconds,
        "profile": profile,
        "requested_by": requested_by,
        "reason": reason,
    }


def _open_readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _open_writer(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _table_digest(conn: sqlite3.Connection, sql: str) -> tuple[int, str]:
    digest = hashlib.sha256()
    count = 0
    for row in conn.execute(sql):
        digest.update(_canonical_bytes(list(row)))
        digest.update(b"\n")
        count += 1
    return count, digest.hexdigest()


def _state_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """Read all application facts whose drift can invalidate a backfill."""
    identity_schema = inspect_asset_identity_schema_connection(conn)
    checkpoint_schema = inspect_guarded_operation_checkpoint_schema_connection(conn)
    if not identity_schema["schema_ready"] or not checkpoint_schema["schema_ready"]:
        return {
            "asset_identity_schema_ready": bool(identity_schema["schema_ready"]),
            "checkpoint_schema_ready": bool(checkpoint_schema["schema_ready"]),
        }
    candidate_count, candidate_digest = _table_digest(
        conn,
        f"SELECT f.file_id FROM main.files AS f LEFT JOIN main.{ASSET_IDENTITY_TABLE} AS ai ON ai.file_id=f.file_id WHERE ai.file_id IS NULL ORDER BY f.file_id",
    )
    mapping_count, mapping_digest = _table_digest(
        conn,
        f"SELECT file_id, asset_id FROM main.{ASSET_IDENTITY_TABLE} ORDER BY file_id",
    )
    retirement_count, retirement_digest = _table_digest(
        conn,
        f"SELECT retired_file_id, asset_id FROM main.{ASSET_IDENTITY_RETIREMENT_TABLE} ORDER BY retired_file_id",
    )
    return {
        "asset_identity_schema_ready": True,
        "checkpoint_schema_ready": True,
        "sqlite": {"journal_mode": _source_journal_mode(conn)},
        "asset_identity_schema_fingerprint": asset_identity_schema_definition_fingerprint(),
        "checkpoint_database_identity_sha256": checkpoint_schema["database_identity_sha256"],
        "candidate_count": candidate_count,
        "candidate_file_id_sha256": candidate_digest,
        "mapping_count": mapping_count,
        "mapping_sha256": mapping_digest,
        "retirement_count": retirement_count,
        "retirement_sha256": retirement_digest,
    }


def _backup_logical_state_matches_source(
    backup_state: Mapping[str, Any], source_state: Mapping[str, Any]
) -> bool:
    """Compare copied application content, excluding source-only journal mode."""

    return (
        {key: value for key, value in backup_state.items() if key != "sqlite"}
        == {key: value for key, value in source_state.items() if key != "sqlite"}
    )


def _candidate_file_ids(conn: sqlite3.Connection) -> list[int]:
    return [int(row[0]) for row in conn.execute(
        f"SELECT f.file_id FROM main.files AS f LEFT JOIN main.{ASSET_IDENTITY_TABLE} AS ai ON ai.file_id=f.file_id WHERE ai.file_id IS NULL ORDER BY f.file_id"
    )]


def _protected_scope(identity: str) -> str:
    return "asset_identity:uuid_backfill:" + identity[:48]


def _target_classification(path: Path, profile: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Classify without opening or statting the configured production DB."""
    selected_key = canonical_absolute_path_key(Path(os.path.abspath(path)))
    configured_key = canonical_absolute_path_key(
        Path(os.path.abspath(load_config().database.production_path))
    )
    match_basis: str | None = (
        "canonical_path" if selected_key == configured_key else None
    )
    is_production = match_basis is not None
    private = {
        "classification_version": "registration-database-target.v1",
        "requested_profile": profile,
        "target_kind": "production" if is_production else "fixture_or_other",
        "is_production_target": is_production,
        "profile_database_match": is_production == (profile == "production"),
        "match_basis": match_basis,
    }
    return private, registration_database_target_summary(private)


def encode_prepared_payload(pairs: Sequence[tuple[int, str]]) -> bytes:
    if not pairs:
        raise ValueError("prepared batch must not be empty")
    previous = 0
    seen_asset_ids: set[str] = set()
    lines = [PREPARED_PAYLOAD_VERSION]
    for file_id, asset_id in pairs:
        if type(file_id) is not int or file_id <= previous:
            raise ValueError("prepared file IDs must be strictly ascending")
        normalized_asset_id = validate_asset_id(asset_id)
        if normalized_asset_id in seen_asset_ids:
            raise ValueError("prepared UUIDs must be unique")
        seen_asset_ids.add(normalized_asset_id)
        lines.append(f"{file_id}\t{normalized_asset_id}")
        previous = file_id
    return ("\n".join(lines) + "\n").encode("utf-8")


def parse_prepared_payload(payload: bytes) -> tuple[tuple[int, str], ...]:
    if type(payload) is not bytes:
        raise ValueError("prepared payload must be bytes")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("prepared payload is not UTF-8") from exc
    lines = text.splitlines()
    if not text.endswith("\n") or not lines or lines[0] != PREPARED_PAYLOAD_VERSION:
        raise ValueError("prepared payload version/framing is invalid")
    pairs: list[tuple[int, str]] = []
    seen_asset_ids: set[str] = set()
    previous = 0
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) != 2 or not fields[0].isdigit() or (len(fields[0]) > 1 and fields[0].startswith("0")):
            raise ValueError("prepared payload pair is invalid")
        file_id = int(fields[0])
        if file_id <= previous:
            raise ValueError("prepared payload file IDs are not strictly ascending")
        asset_id = validate_asset_id(fields[1])
        if asset_id in seen_asset_ids:
            raise ValueError("prepared payload UUIDs must be unique")
        seen_asset_ids.add(asset_id)
        pairs.append((file_id, asset_id))
        previous = file_id
    if not pairs or encode_prepared_payload(pairs) != payload:
        raise ValueError("prepared payload is not canonical")
    return tuple(pairs)


def mapping_effect_sha256(pairs: Sequence[tuple[int, str]]) -> str:
    payload = (MAPPING_EFFECT_VERSION + "\n" + "".join(f"{file_id}\t{asset_id}\n" for file_id, asset_id in pairs)).encode("utf-8")
    return _sha256(payload)


class AssetIdentityBackfillExecutor:
    """Compose PR 0, PR 0A, and PR 1 without adding another authority."""

    def __init__(self, *, uuid_factory: Callable[[], str] = lambda: str(uuid.uuid4()), clock: Callable[[], float] = time.monotonic) -> None:
        self._uuid_factory = uuid_factory
        self._clock = clock
        self._backup = VerifiedSQLiteBackup(
            policy=VerifiedSQLiteBackupPolicy(
                temporary_prefix=".asset_identity_backfill_", temporary_suffix=".tmp",
                published_prefix="asset_identity_backfill_pre_", published_suffix=".sqlite",
                cleanup_version="asset-identity-backfill-cleanup.v1",
                required_false_classification_fields=("source_directory_overlap",),
            ),
            destination_classifier=self._classify_backup_destination,
            clock=clock,
        )

    @staticmethod
    def _classify_backup_destination(source: Path, directory: Path) -> Mapping[str, Any]:
        parent = Path(os.path.abspath(directory))
        details = os.lstat(parent)
        source_parent = source.resolve(strict=True).parent
        return {
            "lexical_absolute_parent": str(parent),
            "canonical_parent_key": canonical_absolute_path_key(parent),
            "resolved_parent": str(parent.resolve(strict=True)),
            "parent_filesystem_identity": _object_identity(details),
            "parent_reparse_free": not parent.is_symlink(),
            "source_directory_overlap": path_is_equal_or_beneath(parent, source_parent),
            "allowed": stat.S_ISDIR(details.st_mode) and not parent.is_symlink() and not path_is_equal_or_beneath(parent, source_parent),
        }

    def _check_deadline(self, deadline: float | None, stage: str) -> None:
        if deadline is not None and self._clock() >= deadline:
            raise GuardedOperationDeadlineError(
                f"backfill deadline exceeded before {stage}"
            )

    def _descriptor(self, path: Path, options: Mapping[str, Any], *, snapshot: Mapping[str, Any] | None = None, deadline: float | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        self._check_deadline(deadline, "descriptor inspection")
        if snapshot is None:
            with closing(_open_readonly(path)) as conn:
                conn.execute("PRAGMA query_only=ON")
                snapshot = _state_snapshot(conn)
        self._check_deadline(deadline, "descriptor construction")
        snapshot = dict(snapshot)
        _target_private, target_summary = _target_classification(path, str(options["profile"]))
        descriptor = {
            "descriptor_version": BACKFILL_DESCRIPTOR_VERSION,
            "operation_kind": BACKFILL_OPERATION_KIND,
            "asset_identity_schema": {"label": ASSET_IDENTITY_SCHEMA_LABEL, "version": ASSET_IDENTITY_SCHEMA_VERSION, "definition_fingerprint": asset_identity_schema_definition_fingerprint()},
            "checkpoint_schema": {"label": "guarded_operation_checkpoint.v1", "version": 1, "database_identity_sha256": snapshot.get("checkpoint_database_identity_sha256")},
            "state": snapshot,
            "candidate_selection": "main.files lacking a main.asset_identities row; ascending file_id",
            "batch_size": options["batch_size"],
            "expected_batch_count": math.ceil(int(snapshot.get("candidate_count", 0)) / options["batch_size"]) if snapshot.get("candidate_count") else 0,
            "collision_retry_limit": options["collision_retry_limit"],
            "backup_policy": "verified_sqlite_backup.v1; separate data_version freshness guard",
            "timeout_seconds": options["timeout_seconds"],
            "provenance": {"requested_by": options["requested_by"], "reason": options["reason"]},
            "target": target_summary,
        }
        return descriptor, snapshot

    def _result(self, status: str, *, descriptor: Mapping[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        result: dict[str, Any] = {"status": status, "database_written": False, "backup_created": False, "uuid_values_generated": 0, "registration_ready": False}
        if descriptor is not None:
            result["descriptor"] = dict(descriptor)
            result["preview_digest"] = _canonical_digest(descriptor)
            result["candidate_count"] = descriptor["state"].get("candidate_count")
            result["expected_batch_count"] = descriptor["expected_batch_count"]
        result.update(extra)
        return result

    def _operation_for_scope(self, conn: sqlite3.Connection, scope: str, *, deadline: float | None = None) -> dict[str, Any] | None:
        self._check_deadline(deadline, "operation inspection")
        row = conn.execute(
            "SELECT operation_id FROM main.guarded_operations "
            "WHERE protected_scope=? ORDER BY rowid DESC LIMIT 1",
            (scope,),
        ).fetchone()
        if row is None:
            return None
        return inspect_guarded_operation(conn, str(row[0]), deadline=deadline)

    def preview(self, request: BackfillRequest) -> dict[str, Any]:
        try:
            options = _normalized_options(request, apply=False)
            descriptor, snapshot = self._descriptor(Path(request.database_path), options)
        except (OSError, sqlite3.Error, ValueError):
            return self._result("blocked", failure_classification="preview_inspection_failed")
        if not snapshot.get("asset_identity_schema_ready") or not snapshot.get("checkpoint_schema_ready"):
            return self._result("blocked", descriptor=descriptor, failure_classification="schema_not_ready")
        if descriptor["target"]["profile_database_match"] is not True:
            return self._result("blocked", descriptor=descriptor, failure_classification="target_profile_mismatch")
        try:
            with closing(_open_readonly(Path(request.database_path))) as conn:
                conn.execute("PRAGMA query_only=ON")
                operation = self._operation_for_scope(
                    conn,
                    _protected_scope(str(snapshot["checkpoint_database_identity_sha256"])),
                )
                if operation is not None:
                    if operation["lifecycle"] == "complete":
                        self._verify_completion(conn, str(operation["operation_id"]))
                        return self._result(
                            "already_complete",
                            descriptor=descriptor,
                            operation_id=operation["operation_id"],
                            lifecycle="complete",
                            head_checkpoint_type=operation["head_checkpoint_type"],
                            registration_ready=True,
                        )
                    if operation["lifecycle"] == "abandoned":
                        return self._result(
                            "blocked",
                            descriptor=descriptor,
                            operation_id=operation["operation_id"],
                            lifecycle="abandoned",
                            failure_classification="operation_abandoned",
                        )
                    return self._result(
                        "active",
                        descriptor=descriptor,
                        operation_id=operation["operation_id"],
                        lifecycle=operation["lifecycle"],
                        head_checkpoint_type=operation["head_checkpoint_type"],
                        head_batch_number=operation["head_batch_number"],
                        registration_ready=False,
                    )
        except AssetIdentityBackfillError as exc:
            return self._result(
                "blocked",
                descriptor=descriptor,
                failure_classification=exc.classification,
            )
        except (OSError, sqlite3.Error, GuardedOperationCheckpointError, ValueError):
            return self._result("blocked", descriptor=descriptor, failure_classification="preview_inspection_failed")
        if descriptor["expected_batch_count"] == 0:
            return self._result("preview", descriptor=descriptor, failure_classification="no_candidates_without_operation")
        return self._result("preview", descriptor=descriptor)

    def _active_operation(self, conn: sqlite3.Connection, scope: str, *, deadline: float | None = None) -> dict[str, Any] | None:
        operation = self._operation_for_scope(conn, scope, deadline=deadline)
        return operation if operation is not None and operation["lifecycle"] == "active" else None

    def _resume_descriptor(
        self,
        conn: sqlite3.Connection,
        path: Path,
        operation: Mapping[str, Any],
        options: Mapping[str, Any],
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Rebuild the original descriptor by subtracting durable own effects.

        This is why resume never accepts a caller's JSON descriptor as truth.
        Prepared checkpoints are the only source for subtractable UUID pairs.
        Any unexpected application-table change makes the reconstructed digest
        differ from the operation's stored descriptor digest.
        """
        rows = conn.execute(
            "SELECT batch_number FROM main.guarded_operation_checkpoints "
            "WHERE operation_id=? AND checkpoint_type='prepared' ORDER BY batch_number",
            (operation["operation_id"],),
        ).fetchall()
        prepared: dict[int, tuple[tuple[int, str], ...]] = {}
        seen_file_ids: set[int] = set()
        for row in rows:
            self._check_deadline(deadline, "prepared payload reconstruction")
            batch = int(row[0])
            pairs = parse_prepared_payload(retrieve_prepared_payload(conn, operation_id=str(operation["operation_id"]), batch_number=batch, deadline=deadline))
            for file_id, _asset_id in pairs:
                if file_id in seen_file_ids:
                    raise AssetIdentityBackfillError("prepared_payload_overlap")
                seen_file_ids.add(file_id)
            prepared[batch] = pairs
        snapshot = _state_snapshot(conn)
        self._check_deadline(deadline, "prepared descriptor reconstruction")
        if not snapshot.get("asset_identity_schema_ready") or not snapshot.get("checkpoint_schema_ready"):
            return self._descriptor(path, options, snapshot=snapshot, deadline=deadline)[0]
        active_mappings = [
            (int(row[0]), str(row[1]))
            for row in conn.execute(f"SELECT file_id, asset_id FROM main.{ASSET_IDENTITY_TABLE} ORDER BY file_id")
        ]
        prepared_pairs = {pair for pairs in prepared.values() for pair in pairs}
        for file_id, asset_id in prepared_pairs:
            self._check_deadline(deadline, "prepared mapping reconstruction")
            present = conn.execute(f"SELECT asset_id FROM main.{ASSET_IDENTITY_TABLE} WHERE file_id=?", (file_id,)).fetchone()
            if present is not None and str(present[0]) != asset_id:
                raise AssetIdentityBackfillError("accepted_uuid_conflict")
        baseline_mappings: list[tuple[int, str]] = []
        for pair in active_mappings:
            self._check_deadline(deadline, "mapping descriptor reconstruction")
            if pair not in prepared_pairs:
                baseline_mappings.append(pair)
        current_candidates = _candidate_file_ids(conn)
        # A durable prepared checkpoint precedes its mapping effect, so its
        # file IDs legitimately remain in the current candidate query until
        # mapping_applied commits.  Merge rather than duplicate them.
        initial_candidates = sorted(set(current_candidates).union(seen_file_ids))
        candidate_digest = hashlib.sha256()
        for file_id in initial_candidates:
            self._check_deadline(deadline, "candidate descriptor reconstruction")
            candidate_digest.update(_canonical_bytes([file_id])); candidate_digest.update(b"\n")
        mapping_digest = hashlib.sha256()
        for file_id, asset_id in baseline_mappings:
            self._check_deadline(deadline, "mapping descriptor reconstruction")
            mapping_digest.update(_canonical_bytes([file_id, asset_id])); mapping_digest.update(b"\n")
        snapshot["candidate_count"] = len(initial_candidates)
        snapshot["candidate_file_id_sha256"] = candidate_digest.hexdigest()
        snapshot["mapping_count"] = len(baseline_mappings)
        snapshot["mapping_sha256"] = mapping_digest.hexdigest()
        return self._descriptor(path, options, snapshot=snapshot, deadline=deadline)[0]

    def _generate_pairs(self, conn: sqlite3.Connection, file_ids: Sequence[int], limit: int, *, deadline: float | None = None) -> tuple[tuple[tuple[int, str], ...], int]:
        self._check_deadline(deadline, "UUID occupancy inspection")
        occupied = {str(row[0]) for row in conn.execute(f"SELECT asset_id FROM main.{ASSET_IDENTITY_TABLE} UNION SELECT asset_id FROM main.{ASSET_IDENTITY_RETIREMENT_TABLE}")}
        pairs: list[tuple[int, str]] = []
        attempts = 0
        for file_id in file_ids:
            self._check_deadline(deadline, "UUID generation")
            for _ in range(limit):
                self._check_deadline(deadline, "UUID collision retry")
                attempts += 1
                asset_id = validate_asset_id(self._uuid_factory())
                if asset_id not in occupied:
                    occupied.add(asset_id)
                    pairs.append((file_id, asset_id))
                    break
            else:
                raise AssetIdentityBackfillError("uuid_collision_retry_exhausted")
        return tuple(pairs), attempts

    @staticmethod
    def _verify_pairs(conn: Any, pairs: Sequence[tuple[int, str]], *, deadline: float | None = None, clock: Callable[[], float] = time.monotonic) -> bool:
        """Prove every accepted pair with one ordered, bounded-parameter scan.

        Prepared payloads are canonical ascending file-id sequences.  Comparing
        that sequence to authoritative rows in file-id order avoids both an
        N-point-query loop and an ``IN`` list proportional to the operation.
        """
        if not pairs:
            return False
        previous_file_id = 0
        accepted_asset_ids: set[str] = set()
        for file_id, asset_id in pairs:
            if deadline is not None and clock() >= deadline:
                raise GuardedOperationDeadlineError("backfill deadline exceeded before mapping verification")
            if type(file_id) is not int or file_id <= previous_file_id:
                return False
            try:
                normalized_asset_id = validate_asset_id(asset_id)
            except ValueError:
                return False
            if normalized_asset_id != asset_id or asset_id in accepted_asset_ids:
                return False
            previous_file_id = file_id
            accepted_asset_ids.add(asset_id)

        expected_index = 0
        for row in conn.execute(
            f"SELECT file_id, asset_id FROM main.{ASSET_IDENTITY_TABLE} "
            "WHERE file_id BETWEEN ? AND ? ORDER BY file_id",
            (pairs[0][0], pairs[-1][0]),
        ):
            if deadline is not None and clock() >= deadline:
                raise GuardedOperationDeadlineError("backfill deadline exceeded during mapping verification")
            file_id, asset_id = int(row[0]), str(row[1])
            while expected_index < len(pairs) and pairs[expected_index][0] < file_id:
                return False
            if expected_index < len(pairs) and pairs[expected_index][0] == file_id:
                if asset_id != pairs[expected_index][1]:
                    return False
                expected_index += 1
        if deadline is not None and clock() >= deadline:
            raise GuardedOperationDeadlineError("backfill deadline exceeded after mapping verification")
        return expected_index == len(pairs)

    def _apply_mapping(self, conn: sqlite3.Connection, operation_id: str, batch: int, pairs: tuple[tuple[int, str], ...], *, deadline: float | None = None) -> None:
        payload = encode_prepared_payload(pairs)
        effect_hash = mapping_effect_sha256(pairs)
        def effect(effect_conn: Any) -> int:
            # The checkpoint helper owns this BEGIN IMMEDIATE transaction.
            # Prove the composite asset-identity/generation contract once at
            # its boundary, then use the existing private prevalidated seam for
            # each row.  Re-inspecting the full schema per row makes large
            # batches exceed their deadline without adding safety.
            require_asset_identity_schema(effect_conn)
            for file_id, asset_id in pairs:
                _insert_asset_identity_prevalidated(
                    effect_conn,
                    file_id,
                    asset_id_factory=lambda asset_id=asset_id: asset_id,
                    assignment_source="legacy_uuid_backfill",
                )
            return len(pairs)
        def verify(effect_conn: Any, result: Any) -> bool:
            return result == len(pairs) and self._verify_pairs(effect_conn, pairs, deadline=deadline, clock=self._clock)
        append_mapping_applied_checkpoint(conn, operation_id=operation_id, batch_number=batch, prepared_payload_sha256=_sha256(payload), effect_sha256=effect_hash, effect=effect, verify_effect=verify, deadline=deadline)

    def _backup_with_freshness(self, path: Path, directory: Path, snapshot: Mapping[str, Any], deadline: float) -> tuple[dict[str, Any], sqlite3.Connection, int]:
        self._check_deadline(deadline, "backup freshness observation")
        watcher = _open_readonly(path)
        try:
            watcher.execute("PRAGMA query_only=ON")
            before = int(watcher.execute("PRAGMA data_version").fetchone()[0])
            sqlite_state = snapshot.get("sqlite")
            source_journal_mode = (
                sqlite_state.get("journal_mode")
                if isinstance(sqlite_state, Mapping)
                else None
            )
            if not isinstance(source_journal_mode, str):
                raise AssetIdentityBackfillError(
                    "source journal mode descriptor is invalid"
                )
            self._check_deadline(deadline, "backup creation")
            backup = self._backup.create_verified_backup(
                path, directory, deadline=deadline, expected_source_evidence=dict(snapshot),
                capture_source_evidence=lambda _path, conn, _deadline: _state_snapshot(conn),
                logical_verifier=lambda conn, _deadline: self._verify_backup_state(
                    conn, snapshot
                ),
                # The source fact is already authorized by the descriptor.
                # Immutable mode applies only after copy completion and
                # destination connection retirement inside the shared engine.
                immutable_verification=source_journal_mode == "wal",
            )
            self._check_deadline(deadline, "backup freshness postcondition")
            return backup, watcher, before
        except BaseException:
            watcher.close()
            raise

    @staticmethod
    def _verify_backup_state(
        conn: sqlite3.Connection, source_snapshot: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        backup_snapshot = _state_snapshot(conn)
        if not _backup_logical_state_matches_source(
            backup_snapshot, source_snapshot
        ):
            raise AssetIdentityBackfillError("backup logical state differs from source")
        return {"state": backup_snapshot, "logical_state_exact": True}

    def apply(self, request: BackfillRequest) -> dict[str, Any]:
        if not request.apply:
            return self.preview(request)
        try:
            options = _normalized_options(request, apply=True)
            authorized_digest = _normalized_hash(request.preview_digest)
        except ValueError:
            return self._result("blocked", failure_classification="invalid_request")
        deadline = self._clock() + options["timeout_seconds"]
        if request.acknowledgement != BACKFILL_ACKNOWLEDGEMENT:
            return self._result("blocked", failure_classification="acknowledgement_invalid")
        path = Path(request.database_path)
        try:
            descriptor, snapshot = self._descriptor(path, options, deadline=deadline)
        except GuardedOperationDeadlineError:
            return self._result("blocked", failure_classification="deadline_exceeded")
        except (OSError, sqlite3.Error, ValueError):
            return self._result("blocked", failure_classification="apply_inspection_failed")
        scope = _protected_scope(str(snapshot["checkpoint_database_identity_sha256"]))
        existing_preflight: dict[str, Any] | None = None
        try:
            with closing(_open_readonly(path)) as existing_conn:
                existing_conn.execute("PRAGMA query_only=ON")
                existing_preflight = self._operation_for_scope(existing_conn, scope, deadline=deadline)
        except GuardedOperationDeadlineError:
            return self._result("blocked", descriptor=descriptor, failure_classification="deadline_exceeded")
        except (OSError, sqlite3.Error, GuardedOperationCheckpointError, ValueError):
            existing_preflight = None
        if _canonical_digest(descriptor) != authorized_digest:
            if existing_preflight is None or existing_preflight["descriptor_sha256"] != authorized_digest:
                return self._result("blocked", descriptor=descriptor, failure_classification="stale_preview")
        if not snapshot.get("asset_identity_schema_ready") or not snapshot.get("checkpoint_schema_ready"):
            return self._result("blocked", descriptor=descriptor, failure_classification="schema_not_ready")
        if descriptor["target"]["profile_database_match"] is not True:
            return self._result("blocked", descriptor=descriptor, failure_classification="target_profile_mismatch")
        if descriptor["expected_batch_count"] == 0 and existing_preflight is None:
            return self._result("preview", descriptor=descriptor, failure_classification="no_candidates_without_operation")
        backup: Mapping[str, Any] | None = None
        try:
            backup, watcher, watched_version = self._backup_with_freshness(path, Path(request.backup_directory), snapshot, deadline)
        except VerifiedSQLiteBackupError as exc:
            return self._result("blocked", descriptor=descriptor, failure_classification=exc.classification, backup=exc.evidence, recovery_status=exc.recovery_status)
        except (OSError, sqlite3.Error):
            return self._result("blocked", descriptor=descriptor, failure_classification="backup_freshness_setup_failed")
        try:
            with closing(_open_writer(path)) as conn:
                # Persistent checkpoint triggers reference every controlled UDF
                # while SQLite compiles them.  PR 1's connection-local default
                # is deny-only; installing it is not a grant or a bypass.
                _install_deny_functions(conn)
                require_guarded_operation_checkpoint_schema(conn)
                existing = self._operation_for_scope(conn, scope, deadline=deadline)
                if existing is not None and existing["lifecycle"] == "complete":
                    self._verify_completion(conn, str(existing["operation_id"]), deadline=deadline)
                    return self._result("already_complete", descriptor=descriptor, operation_id=existing["operation_id"], lifecycle="complete", registration_ready=True, backup=backup, backup_created=True)
                if existing is not None and existing["lifecycle"] == "abandoned":
                    return self._result("blocked", descriptor=descriptor, operation_id=existing["operation_id"], lifecycle="abandoned", backup=backup, backup_created=True, failure_classification="operation_abandoned")
                active = existing if existing is not None and existing["lifecycle"] == "active" else None
                if active is not None:
                    if active["descriptor_sha256"] != authorized_digest:
                        return self._result("blocked", descriptor=descriptor, backup=backup, backup_created=True, failure_classification="active_operation_descriptor_mismatch", operation_id=active["operation_id"])
                    return self._run_active(conn, path, str(active["operation_id"]), descriptor, options, backup=backup, generated=0, deadline=deadline)
                operation_id = request.operation_id or str(uuid.uuid4())
                freshness_stale = {"value": False}
                def freshness_precondition(_read_conn: Any) -> bool:
                    current = int(watcher.execute("PRAGMA data_version").fetchone()[0])
                    freshness_stale["value"] = current != watched_version
                    return not freshness_stale["value"]
                try:
                    initialize_guarded_operation(conn, operation_id=operation_id, operation_kind=BACKFILL_OPERATION_KIND, protected_scope=scope, descriptor_sha256=authorized_digest, expected_batch_count=int(descriptor["expected_batch_count"]), provenance=f"{options['requested_by']} | {options['reason']}", precondition=freshness_precondition, deadline=deadline)
                except GuardedOperationPreconditionError:
                    if freshness_stale["value"]:
                        return self._result("blocked", descriptor=descriptor, backup=backup, backup_created=True, failure_classification="backup_stale_before_first_writer")
                    raise
                return self._run_active(conn, path, operation_id, descriptor, options, backup=backup, generated=0, deadline=deadline)
        except GuardedOperationCommitOutcomeError as exc:
            return self._result("indeterminate", descriptor=descriptor, backup=backup, backup_created=True, failure_classification=exc.classification)
        except GuardedOperationDeadlineError:
            return self._result("blocked", descriptor=descriptor, backup=backup, backup_created=True, failure_classification="deadline_exceeded")
        except (AssetIdentityBackfillError, GuardedOperationCheckpointError, sqlite3.Error, ValueError) as exc:
            return self._result("blocked", descriptor=descriptor, backup=backup, backup_created=True, failure_classification=getattr(exc, "classification", "backfill_apply_failed"))
        finally:
            watcher.close()

    def _run_active(self, conn: sqlite3.Connection, path: Path, operation_id: str, descriptor: Mapping[str, Any], options: Mapping[str, Any], *, backup: Mapping[str, Any] | None, generated: int, deadline: float | None = None) -> dict[str, Any]:
        self._check_deadline(deadline, "active operation inspection")
        operation = inspect_guarded_operation(conn, operation_id, deadline=deadline)
        if not operation["chain_valid"]:
            raise AssetIdentityBackfillError("checkpoint_chain_invalid")
        expected = int(operation["expected_batch_count"])
        while operation["lifecycle"] == "active":
            self._check_deadline(deadline, "active operation stage")
            reconstructed = self._resume_descriptor(conn, path, operation, options, deadline=deadline)
            if _canonical_digest(reconstructed) != operation["descriptor_sha256"]:
                raise AssetIdentityBackfillError("relevant_database_drift")
            head = str(operation["head_checkpoint_type"])
            batch = int(operation["head_batch_number"])
            if head == "initialized":
                next_batch = 1
                candidates = _candidate_file_ids(conn)[: options["batch_size"]]
                if not candidates:
                    raise AssetIdentityBackfillError("candidate_population_drift")
                pairs, attempts = self._generate_pairs(conn, candidates, options["collision_retry_limit"], deadline=deadline)
                generated += attempts
                payload = encode_prepared_payload(pairs)
                append_prepared_checkpoint(conn, operation_id=operation_id, batch_number=next_batch, payload=payload, pair_count=len(pairs), range_start_file_id=pairs[0][0], range_end_file_id=pairs[-1][0], effect_sha256=mapping_effect_sha256(pairs), deadline=deadline)
            elif head == "committed":
                if batch == expected:
                    self._verify_completion(conn, operation_id, deadline=deadline)
                    complete_guarded_operation(
                        conn,
                        operation_id=operation_id,
                        effect_sha256=_sha256(b"asset-identity-uuid-backfill-complete.v1"),
                        terminal_predicate=lambda read_conn: self._terminal_completion_predicate(
                            conn, read_conn, operation_id, deadline=deadline
                        ),
                        deadline=deadline,
                    )
                    operation = inspect_guarded_operation(conn, operation_id, deadline=deadline)
                    break
                candidates = _candidate_file_ids(conn)[: options["batch_size"]]
                if not candidates:
                    raise AssetIdentityBackfillError("candidate_population_drift")
                pairs, attempts = self._generate_pairs(conn, candidates, options["collision_retry_limit"], deadline=deadline)
                generated += attempts
                payload = encode_prepared_payload(pairs)
                append_prepared_checkpoint(conn, operation_id=operation_id, batch_number=batch + 1, payload=payload, pair_count=len(pairs), range_start_file_id=pairs[0][0], range_end_file_id=pairs[-1][0], effect_sha256=mapping_effect_sha256(pairs), deadline=deadline)
            elif head == "prepared":
                payload = retrieve_prepared_payload(conn, operation_id=operation_id, batch_number=batch, deadline=deadline)
                pairs = parse_prepared_payload(payload)
                self._apply_mapping(conn, operation_id, batch, pairs, deadline=deadline)
            elif head == "mapping_applied":
                payload = retrieve_prepared_payload(conn, operation_id=operation_id, batch_number=batch, deadline=deadline)
                pairs = parse_prepared_payload(payload)
                if not self._verify_pairs(conn, pairs, deadline=deadline, clock=self._clock):
                    raise AssetIdentityBackfillError("mapping_applied_effect_mismatch")
                append_committed_checkpoint(conn, operation_id=operation_id, batch_number=batch, effect_sha256=mapping_effect_sha256(pairs), deadline=deadline)
            else:
                raise AssetIdentityBackfillError("unexpected_operation_head")
            operation = inspect_guarded_operation(conn, operation_id, deadline=deadline)
        complete = operation["lifecycle"] == "complete"
        status = "complete" if complete else "abandoned" if operation["lifecycle"] == "abandoned" else "active"
        return self._result(status, descriptor=descriptor, operation_id=operation_id, lifecycle=operation["lifecycle"], head_checkpoint_type=operation["head_checkpoint_type"], backup=backup, backup_created=backup is not None, database_written=True, uuid_values_generated=generated, registration_ready=complete)

    def _verify_completion_predicate(self, conn: Any, operation_id: str, *, deadline: float | None = None) -> bool:
        self._check_deadline(deadline, "terminal coverage predicate")
        if _candidate_file_ids(conn):
            return False
        rows = conn.execute(
            "SELECT prepared_payload FROM main.guarded_operation_checkpoints "
            "WHERE operation_id=? AND checkpoint_type='prepared' ORDER BY batch_number",
            (operation_id,),
        ).fetchall()
        pairs: list[tuple[int, str]] = []
        for row in rows:
            self._check_deadline(deadline, "terminal mapping predicate")
            pairs.extend(parse_prepared_payload(bytes(row[0])))
        if not self._verify_pairs(conn, pairs, deadline=deadline, clock=self._clock):
            return False
        conflict = conn.execute(
            f"SELECT COUNT(*) FROM main.{ASSET_IDENTITY_TABLE} AS a "
            f"JOIN main.{ASSET_IDENTITY_RETIREMENT_TABLE} AS r ON r.asset_id=a.asset_id"
        ).fetchone()
        self._check_deadline(deadline, "terminal coverage result")
        return conflict is not None and int(conflict[0]) == 0

    def _terminal_completion_predicate(self, writer_conn: sqlite3.Connection, read_conn: Any, operation_id: str, *, deadline: float | None = None) -> bool:
        """Run the complete final proof while PR 1 holds writer exclusion."""
        if not self._verify_completion_predicate(read_conn, operation_id, deadline=deadline):
            return False
        self._verify_completion(writer_conn, operation_id, deadline=deadline)
        return True

    def _verify_completion(self, conn: Any, operation_id: str, *, deadline: float | None = None) -> None:
        self._check_deadline(deadline, "completion verification")
        if _candidate_file_ids(conn):
            raise AssetIdentityBackfillError("coverage_incomplete")
        if not verify_guarded_operation_chain(conn, operation_id, deadline=deadline):
            raise AssetIdentityBackfillError("checkpoint_chain_invalid")
        identity = inspect_asset_identity_schema_connection(conn)
        checkpoint = inspect_guarded_operation_checkpoint_schema_connection(conn)
        self._check_deadline(deadline, "completion schema verification")
        if not identity["schema_ready"] or not checkpoint["schema_ready"]:
            raise AssetIdentityBackfillError("schema_drift")
        conflicts = conn.execute(f"SELECT COUNT(*) FROM main.{ASSET_IDENTITY_TABLE} AS a JOIN main.{ASSET_IDENTITY_RETIREMENT_TABLE} AS r ON r.asset_id=a.asset_id").fetchone()
        self._check_deadline(deadline, "completion conflict verification")
        if conflicts is None or int(conflicts[0]):
            raise AssetIdentityBackfillError("active_retired_uuid_conflict")

    def resume(self, request: BackfillRequest) -> dict[str, Any]:
        try:
            options = _normalized_options(request, apply=True)
            operation_id = validate_asset_id(request.operation_id)
            digest = _normalized_hash(request.preview_digest)
        except ValueError:
            return self._result("blocked", failure_classification="invalid_resume_request")
        deadline = self._clock() + options["timeout_seconds"]
        path = Path(request.database_path)
        try:
            with closing(_open_writer(path)) as conn:
                _install_deny_functions(conn)
                operation = inspect_guarded_operation(conn, operation_id, deadline=deadline)
                if operation["descriptor_sha256"] != digest or operation["operation_kind"] != BACKFILL_OPERATION_KIND:
                    return self._result("blocked", failure_classification="resume_descriptor_mismatch")
                if operation["lifecycle"] == "complete":
                    self._verify_completion(conn, operation_id, deadline=deadline)
                    return self._result("complete", operation_id=operation_id, lifecycle="complete", head_checkpoint_type=operation["head_checkpoint_type"], registration_ready=True)
                if operation["lifecycle"] == "abandoned":
                    return self._result("blocked", operation_id=operation_id, lifecycle="abandoned", failure_classification="operation_abandoned")
                descriptor = self._resume_descriptor(conn, path, operation, options, deadline=deadline)
                if _canonical_digest(descriptor) != digest:
                    return self._result("blocked", failure_classification="resume_state_drift", operation_id=operation_id)
                return self._run_active(conn, path, operation_id, descriptor, options, backup=None, generated=0, deadline=deadline)
        except GuardedOperationCommitOutcomeError as exc:
            return self._result("indeterminate", failure_classification=exc.classification, operation_id=request.operation_id)
        except GuardedOperationDeadlineError:
            return self._result("blocked", failure_classification="deadline_exceeded", operation_id=request.operation_id)
        except (AssetIdentityBackfillError, GuardedOperationCheckpointError, sqlite3.Error, ValueError) as exc:
            return self._result("blocked", failure_classification=getattr(exc, "classification", "resume_failed"), operation_id=request.operation_id)
