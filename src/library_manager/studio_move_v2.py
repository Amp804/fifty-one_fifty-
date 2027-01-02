"""Studio fixture-only v2 checkpoint/verified backup composition."""
from __future__ import annotations

from base64 import urlsafe_b64encode
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time

from library_manager import guarded_operation_checkpoint as v1, guarded_operation_checkpoint_v2 as v2
from library_manager.asset_identity import inspect_asset_identity_schema_connection
from library_manager.asset_identity_schema_installation import _backup_destination_classification
from library_manager.db.verified_sqlite_backup import (
    VerifiedSQLiteBackup, VerifiedSQLiteBackupError, VerifiedSQLiteBackupPolicy, _has_reparse_component,
)
from library_manager.file_location import open_verified_root_relative
from library_manager.file_location_generation import inspect_file_location_namespace_generation_connection
from library_manager.managed_file_move import ManagedFileMoveError, MOVE_OPERATION_KIND, _digest, _open_readonly

BACKUP_POLICY = VerifiedSQLiteBackupPolicy(
    temporary_prefix=".studio_move_", temporary_suffix=".tmp",
    published_prefix="studio_move_before_", published_suffix=".sqlite",
    required_false_classification_fields=("repository_overlap", "source_directory_overlap",
                                          "configured_library_overlap", "configured_database_or_sidecar_overlap"),
)


@dataclass(frozen=True)
class ApprovedInventory:
    manifest: dict
    seals: tuple[dict, ...]

    @property
    def receipt_digest(self) -> str:
        return _receipt_digest({"manifest": self.manifest, "seals": self.seals})

    def verify(self, conn):
        from library_manager.source_registration import SourceHistoryConflict
        from library_manager.studio_consolidation import _verify_inventories

        if not self.seals or any(not seal.get("records") for seal in self.seals):
            raise ManagedFileMoveError("source_inventory_seal_missing")
        try:
            _verify_inventories(conn, self.manifest, self.seals)
        except (ValueError, SourceHistoryConflict) as exc:
            raise ManagedFileMoveError("source_inventory_changed") from exc


def _receipt_digest(value: dict) -> str:
    """Encode the full SHA-256 within the checkpoint's 256-character limit."""
    return urlsafe_b64encode(bytes.fromhex(_digest(value))).decode("ascii").rstrip("=")


def _approval_digest(plan_sha256: str | None, inventory: ApprovedInventory | None) -> str:
    return _receipt_digest({"plan_sha256": plan_sha256,
                            "inventory_sha256": inventory.receipt_digest if inventory is not None else None})


def fixture_checkpoint_module(conn):
    """Choose a writer only after exact maintained schema validation."""
    if v1.inspect_guarded_operation_checkpoint_schema_connection(conn)["schema_ready"]:
        return v1
    v2_guards(conn)
    return v2


def v2_guards(conn):
    checkpoint = v2.inspect_guarded_operation_checkpoint_schema_connection(conn)
    generation = inspect_file_location_namespace_generation_connection(conn, checkpoint_version=2)
    identity = inspect_asset_identity_schema_connection(conn, checkpoint_version=2)
    if not checkpoint["schema_ready"] or not generation["schema_ready"] or not identity["schema_ready"]:
        raise ManagedFileMoveError("v2_schema_not_ready")
    return {"database_identity": checkpoint["database_identity_sha256"], "generation": generation["generation"]}


def backup_engine(config):
    def classify(source, parent):
        facts = _backup_destination_classification(source, parent, config)
        facts["destination_policy"] = {
            "temporary_prefix": BACKUP_POLICY.temporary_prefix,
            "final_prefix": BACKUP_POLICY.published_prefix, "suffix": BACKUP_POLICY.published_suffix,
            "must_not_preexist": True, "same_directory_no_overwrite_publication": True,
        }
        return facts
    return VerifiedSQLiteBackup(policy=BACKUP_POLICY, destination_classifier=classify)


def _deadline(deadline):
    if time.monotonic() >= deadline:
        raise ManagedFileMoveError("deadline_exceeded")


def _value(value):
    if isinstance(value, bytes):
        return {"blob_sha256": hashlib.sha256(value).hexdigest(), "length": len(value)}
    return value


def _snapshot(conn, deadline):
    """Exact logical snapshot, including all prior operation/identity evidence."""
    tables = conn.execute("SELECT name FROM main.sqlite_schema WHERE type='table' ORDER BY name").fetchall()
    schema = [list(row) for row in conn.execute(
        "SELECT type,name,tbl_name,sql FROM main.sqlite_schema ORDER BY type,name,tbl_name,sql")]
    digests = {}
    for (name,) in tables:
        quoted = '"' + name.replace('"', '""') + '"'
        row_hashes = []
        with closing(conn.execute(f"SELECT * FROM main.{quoted}")) as rows:
            for row in rows:
                _deadline(deadline)
                row_hashes.append(_digest([_value(value) for value in row]))
        digests[name] = {"count": len(row_hashes), "sha256": _digest(sorted(row_hashes))}
    return {"guards": v2_guards(conn), "schema": schema, "tables": digests}


def _active(conn):
    return [row[0] for row in conn.execute(
        "SELECT operation_id FROM main.guarded_operations WHERE lifecycle='active' OR terminal_at IS NULL ORDER BY operation_id")]


def verified_fixture_backup(engine, source, directory, watcher, facts, deadline):
    """Publish and verify the exact fixture snapshot before a guarded change."""
    def capture(path, backup_conn, end):
        return _snapshot(backup_conn, end)

    def verify(backup_conn, end):
        if _snapshot(backup_conn, end) != facts or backup_conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ManagedFileMoveError("backup_logical_state_mismatch")
        return {"protected_data_exact": True, "v2_ready": True, "foreign_key_check_ok": True}

    backup = engine.create_verified_backup(
        source, directory, deadline=deadline, expected_source_evidence=facts,
        capture_source_evidence=capture, logical_verifier=verify,
        immutable_verification=watcher.execute("PRAGMA journal_mode").fetchone()[0] == "wal",
    )
    if backup.get("postpublication_verified") is not True:
        raise ManagedFileMoveError("backup_unverified")
    return backup


def initialize_v2(conn, request, descriptor, config, directory, *, scope, operation_id,
                  authorized, precondition, deadline, inventory=None, plan_sha256=None):
    """One verified pre-operation backup, complete before the writer lock."""
    source = Path(request.database_path)
    preview = descriptor["v2_backup_authorization"]
    engine = backup_engine(config)
    try:
        if engine.validate_destination(source, directory, deadline=deadline) != preview["parent"]:
            raise ManagedFileMoveError("backup_destination_changed")
        with closing(_open_readonly(source)) as watcher:
            data_version = watcher.execute("PRAGMA data_version").fetchone()[0]
            if inventory is not None:
                inventory.verify(watcher)
            facts = _snapshot(watcher, deadline)
            if facts["guards"] != preview["guards"] or _active(watcher):
                raise ManagedFileMoveError("v2_preview_or_active_operation_changed")

            backup = verified_fixture_backup(engine, source, directory, watcher, facts, deadline)
            receipt = {"backup_name": backup["name"], "sha256": backup["sha256"],
                       "generation": facts["guards"]["generation"],
                       "kind": "move" if inventory is None else "person",
                       "proof": _approval_digest(plan_sha256, inventory)}
            provenance = json.dumps(receipt, sort_keys=True, separators=(",", ":"))

            def guarded_precondition(tx):
                # The watcher detects any intervening commit during the backup,
                # including changes to protected tables not covered by location generation.
                if inventory is not None:
                    inventory.verify(tx)
                state = tx.execute("SELECT database_identity_sha256,generation FROM main.file_location_namespace_state WHERE singleton=1").fetchone()
                return (watcher.execute("PRAGMA data_version").fetchone()[0] == data_version
                        and tuple(state or ()) == (preview["guards"]["database_identity"], preview["guards"]["generation"])
                        and not _active(tx) and precondition(tx))

            v2.initialize_guarded_operation(
                conn, operation_id=operation_id, operation_kind=MOVE_OPERATION_KIND,
                protected_scope=scope, descriptor_sha256=authorized,
                expected_batch_count=descriptor["move_count"], provenance=provenance,
                precondition=guarded_precondition, deadline=deadline,
            )
            return backup
    except VerifiedSQLiteBackupError as exc:
        raise ManagedFileMoveError(exc.classification) from exc


def verify_resume(conn, request, authorized, directory, deadline, *, inventory=None, plan_sha256=None):
    operation = v2.inspect_guarded_operation(conn, request.operation_id, deadline=deadline)
    if (operation["operation_kind"] != MOVE_OPERATION_KIND or operation["descriptor_sha256"] != authorized
            or not operation["chain_valid"] or operation["lifecycle"] not in {"active", "complete"}):
        raise ManagedFileMoveError("operation_authorization_mismatch")
    try:
        receipt = json.loads(operation["provenance"])
        name = receipt["backup_name"]
        expected_fields = {"backup_name", "sha256", "generation"}
        fields = set(receipt)
        # Receipt provenance is sealed in the validated checkpoint genesis.
        # A pre-binding receipt has the same shape for both workflows.
        if fields == expected_fields:
            raise ManagedFileMoveError("legacy_move_authorization_unproven")
        if fields == expected_fields | {"inventory_sha256"}:
            if inventory is None or receipt["inventory_sha256"] != inventory.receipt_digest:
                raise ManagedFileMoveError("source_inventory_authorization_mismatch")
        elif fields == expected_fields | {"kind", "proof"}:
            if (receipt["kind"] != ("move" if inventory is None else "person")
                    or receipt["proof"] != _approval_digest(plan_sha256, inventory)):
                raise ManagedFileMoveError("move_approval_mismatch")
        else:
            raise ManagedFileMoveError("operation_authorization_mismatch")
        if (Path(name).name != name
                or not name.startswith(BACKUP_POLICY.published_prefix) or not name.endswith(".sqlite")
                or type(receipt["generation"]) is not int):
            raise ValueError("invalid receipt")
        path = directory / name
        if _has_reparse_component(path) or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("unsafe backup")
        digest = hashlib.sha256()
        with open_verified_root_relative(directory, name, file_id=1, database_root_name="studio_move_backup") as verified:
            while block := verified.handle.read(1024 * 1024):
                _deadline(deadline)
                digest.update(block)
            verified.verify_current_identity()
            if digest.hexdigest() != receipt["sha256"]:
                raise ValueError("changed backup")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ManagedFileMoveError("recovery_backup_unverified") from exc
    applied = conn.execute("SELECT count(*) FROM main.guarded_operation_checkpoints WHERE operation_id=? AND checkpoint_type='mapping_applied'", (request.operation_id,)).fetchone()[0]
    if (v2_guards(conn)["generation"] != receipt["generation"] + applied
            or any(oid != request.operation_id for oid in _active(conn))):
        raise ManagedFileMoveError("v2_recovery_generation_or_operation_changed")
    if inventory is not None:
        inventory.verify(conn)
    return operation, receipt
