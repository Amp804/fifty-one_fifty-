"""Synthetic-fixture Studio managed file-operation controller.

The guarded mover owns authoritative mapping and recovery checkpoints.
The controller binds a reviewed plan to an explicitly marked fixture sandbox.
"""
from __future__ import annotations

from contextlib import contextmanager, closing, ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import sqlite3
import stat
import string
import threading
import time
from typing import Any
from uuid import uuid4

from library_manager.studio_move_v2 import ApprovedInventory, fixture_checkpoint_module, v2_guards, v2
from library_manager.asset_identity import inspect_asset_identity_schema_connection, validate_asset_id
from library_manager.config import AppConfig, load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import CurrentFileLocationResolver, filesystem_io_path, _resolve_io_path
from library_manager.guarded_operation_checkpoint import (
    inspect_guarded_operation, inspect_guarded_operation_checkpoint_schema_connection,
)
from library_manager.managed_file_move import (
    ManagedFileMoveExecutor, ManagedFileMoveRequest, MOVE_ACKNOWLEDGEMENT,
    MOVE_OPERATION_KIND, _canonical_bytes, _digest, _destination_absent,
    _is_reparse, _open_readonly, _safe_root, _safe_existing_parent,
    _sha256_verified, _stat_evidence, parse_prepared_move,
)
from library_manager.path_identity import (
    canonical_absolute_path_key, canonicalize_relative_path, join_root_relative,
    path_is_equal_or_beneath,
)
from library_manager.root_resolution import LibraryRootResolver

MARKER = "studio_fixture_operations.json"
MARKER_SCHEMA = "studio.fixture-file-operations.v1"
PLAN_VERSION = "studio.fixture-managed-move-plan.v1"
MAX_MOVES = 1000


class FixtureOperationsUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class FixtureContext:
    root: Path
    config: AppConfig
    database: Path
    control: Path
    config_sha256: str
    catalog_identity: str
    database_file_identity: tuple[int, int]
    marker_evidence: list[dict[str, str]]
    roots: dict[str, Path]

    @property
    def db(self) -> ReadOnlySQLite:
        return ReadOnlySQLite(self.database)


def _regular(path: Path) -> os.stat_result:
    details = filesystem_io_path(path).lstat()
    if _is_reparse(details) or not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
        raise ValueError("Unsafe fixture file or multiple hardlinks.")
    if canonical_absolute_path_key(_resolve_io_path(path)) != canonical_absolute_path_key(path):
        raise ValueError("Unsafe fixture file alias.")
    return details


def _owned_relative(root: Path, relative: str) -> Path:
    path = join_root_relative(root, canonicalize_relative_path(relative).canonical_path)
    if not path_is_equal_or_beneath(path, root) or path == root:
        raise ValueError("Fixture path escapes the approved sandbox.")
    return path


def _read_json(path: Path) -> dict:
    _regular(path)
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Invalid fixture control record.")
    return value


def _directory_identity(path: Path) -> dict[str, int]:
    details = filesystem_io_path(path).lstat()
    if _is_reparse(details) or not stat.S_ISDIR(details.st_mode):
        raise ValueError("Unsafe destination directory.")
    return {"device": int(details.st_dev), "inode": int(details.st_ino)}


def fixture_context(profile: str, *, known: FixtureContext | None = None, enable_variable: str = "STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS") -> FixtureContext:
    """A fixture profile by itself never authorizes physical or catalog writes."""
    if profile != "fixture" or os.environ.get(enable_variable) != "1":
        raise FixtureOperationsUnavailable("Managed file operations require an explicitly enabled synthetic fixture.")
    try:
        root_text = os.environ.get("STUDIO_FIXTURE_OPERATIONS_ROOT")
        if not root_text:
            raise ValueError("Missing fixture sandbox.")
        root, _ = _safe_root(Path(root_text))
        marker = _read_json(root / MARKER)
        if (marker.get("schema") != MARKER_SCHEMA or not {"schema", "config", "database", "roots"} <= set(marker)
                or set(marker) - {"schema", "config", "database", "roots", "fixture_id", "external_roots"}):
            raise ValueError("Fixture marker is unrecognized.")
        config_path = _owned_relative(root, marker["config"])
        database = _owned_relative(root, marker["database"])
        _regular(config_path)
        database_details = _regular(database)
        database_file_identity = (database_details.st_dev, database_details.st_ino)
        config = load_config()
        if config.config_path is None or canonical_absolute_path_key(config.config_path) != canonical_absolute_path_key(config_path):
            raise ValueError("The service does not use the marked fixture config.")
        if canonical_absolute_path_key(config.database.fixture_path) != canonical_absolute_path_key(database):
            raise ValueError("The configured catalog is not the marked fixture database.")
        disabled = root / "production-disabled.sqlite"
        if canonical_absolute_path_key(config.database.production_path) != canonical_absolute_path_key(disabled) or not _destination_absent(disabled):
            raise ValueError("The fixture must have a distinct disabled production catalog.")
        control, _ = _safe_root(root / "studio_operations")
        receipts, _ = _safe_root(root / "studio_move_receipts")
        _regular(control / "writer.lock")
        from library_manager.studio_managed_move import _fixture_marker_evidence
        authorized_roots, marker_evidence = _fixture_marker_evidence(root)
        media: dict[str, Path] = {}
        if set(authorized_roots) != {item.root_id for item in config.library_roots}:
            raise ValueError("Fixture root set changed.")
        for configured in config.library_roots:
            expected = authorized_roots[configured.root_id]
            actual, _ = _safe_root(configured.path)
            if not configured.enabled or canonical_absolute_path_key(expected) != canonical_absolute_path_key(actual):
                raise ValueError("Fixture root mapping changed.")
            for reserved in (control, receipts, config_path, database, root / MARKER, *media.values()):
                if path_is_equal_or_beneath(actual, reserved) or path_is_equal_or_beneath(reserved, actual):
                    raise ValueError("Fixture media roots overlap control data or another root.")
            media[configured.root_id] = actual
        if not media:
            raise ValueError("No fixture media roots.")
        config_sha256 = hashlib.sha256(config_path.read_bytes()).hexdigest()
        if known is not None:
            # A local active worker already proved the exact fixture database.
            # Status/cancel must remain usable while its guarded transaction
            # holds SQLite's writer lock. Pin the same file and marker instead.
            if (known.root != root or known.database != database
                    or known.database_file_identity != database_file_identity
                    or known.config_sha256 != config_sha256 or known.marker_evidence != marker_evidence):
                raise ValueError("The active fixture identity changed.")
            catalog_identity = known.catalog_identity
        else:
            db = ReadOnlySQLite(database)
            with db.read_snapshot() as conn:
                checkpoint = fixture_checkpoint_module(conn).inspect_guarded_operation_checkpoint_schema_connection(conn)
                if not inspect_asset_identity_schema_connection(conn, checkpoint_version=checkpoint["schema_version"]).get("schema_ready"):
                    raise ValueError("Fixture identity writer schema is unavailable.")
            if not checkpoint.get("schema_ready"):
                raise ValueError("A maintained fixture checkpoint schema is required.")
            catalog_identity = checkpoint["database_identity_sha256"]
        return FixtureContext(root, config, database, control, config_sha256, catalog_identity,
                              database_file_identity, marker_evidence, media)
    except (ValueError, OSError, RuntimeError, sqlite3.Error, KeyError, TypeError) as exc:
        raise FixtureOperationsUnavailable("Fixture file operations blocked: " + str(exc)) from exc


def _filename(source_name: str, asset_id: str, request: dict, index: int) -> str:
    source = PureWindowsPath(source_name)
    mode = request["rename_mode"]
    if mode == "keep":
        proposed = source_name
    elif mode == "uuid":
        proposed = validate_asset_id(asset_id) + source.suffix
    elif mode == "name":
        if len(request["file_ids"]) != 1 or not request.get("new_name"):
            raise ValueError("Individual rename requires one file and a new filename.")
        proposed = request["new_name"]
    elif mode == "batch":
        pattern = request.get("pattern") or ""
        values = {"stem": source.stem, "index": f"{index:03d}", "uuid": validate_asset_id(asset_id), "ext": source.suffix}
        fields = list(string.Formatter().parse(pattern))
        if not pattern or any(field is not None and (field not in values or spec or conversion)
                              for _, field, spec, conversion in fields):
            raise ValueError("Batch naming supports only {stem}, {index}, {uuid}, and {ext}.")
        proposed = pattern.format_map(values)
    else:
        raise ValueError("Unknown rename mode.")
    relative = canonicalize_relative_path(proposed)
    if PureWindowsPath(relative.canonical_path).name != relative.canonical_path:
        raise ValueError("A filename must be a single path component.")
    if PureWindowsPath(proposed).suffix.casefold() != source.suffix.casefold():
        raise ValueError("Renaming must preserve the current file extension.")
    return relative.canonical_path


def _folder_plan(root: Path, root_id: str, folder: str, create: bool) -> list[dict]:
    missing = []
    parent = root
    for component in PureWindowsPath(folder).parts if folder else ():
        candidate = parent / component
        if missing or _destination_absent(candidate):
            if not create:
                raise ValueError("Destination folder does not exist. Select Create destination folders.")
            missing.append({"root_id": root_id, "relative_path": str(candidate.relative_to(root))})
        else:
            _safe_existing_parent(root, candidate / "probe")
        parent = candidate
    return missing


def _stored_original(db: ReadOnlySQLite, file_id: int, fallback: str) -> str:
    columns = {row["name"] for row in db.fetch_all("PRAGMA table_info(files)")}
    if "original_filename" in columns:
        row = db.fetch_one("SELECT original_filename FROM files WHERE file_id=?", (file_id,))
        if row and row["original_filename"]:
            return str(row["original_filename"])
    row = db.fetch_one(
        "SELECT p.prepared_payload FROM guarded_operation_checkpoints p JOIN guarded_operations o "
        "ON p.operation_id=o.operation_id WHERE p.checkpoint_type='prepared' AND o.operation_kind=? "
        "AND p.range_start_file_id=? AND p.range_end_file_id=? ORDER BY p.recorded_at,p.sequence_number LIMIT 1",
        (MOVE_OPERATION_KIND, file_id, file_id),
    )
    if row:
        move = parse_prepared_move(row["prepared_payload"])
        return PureWindowsPath(move["source"]["relative_path"]).name
    return fallback


def plan_moves(context: FixtureContext, operation_id: str, request: dict) -> dict:
    from library_manager.studio_managed_move import detect_move_sidecars

    ids = request["file_ids"]
    if not 1 <= len(ids) <= MAX_MOVES or len(set(ids)) != len(ids) or any(type(i) is not int or i <= 0 for i in ids):
        raise ValueError("Select distinct registered file IDs.")
    action = request["action"]
    root_id = request.get("destination_root_id")
    if action == "move" and root_id not in context.roots:
        raise ValueError("Select a configured destination root.")
    if action == "rename" and (root_id is not None or request.get("folder") not in (None, "") or request.get("create_folders")):
        raise ValueError("Rename retains each file's current root and folder.")
    if action == "rename" and request["rename_mode"] == "keep":
        raise ValueError("Select a rename mode.")
    db = context.db
    resolver = CurrentFileLocationResolver(db, context.config)
    roots = LibraryRootResolver(db, context.config)
    folder = canonicalize_relative_path(request["folder"]).canonical_path if request.get("folder") else ""
    # Only the Process Person controller can supply this sealed per-file manifest.
    person = request.get("person_manifest")
    if person is not None:
        if action != "move" or request["rename_mode"] != "keep" or set(person) != {str(i) for i in ids}:
            raise ValueError("Invalid Process Person membership.")
        from library_manager.studio_consolidation import verify_inventories
        verify_inventories(context, person, request.get("person_history"))

    def destination_folder(fid, source_relative):
        if action != "move":
            return str(PureWindowsPath(source_relative).parent)
        if person is None:
            return folder
        destination = canonicalize_relative_path(person[str(fid)]["destination"]).canonical_path
        parent = PureWindowsPath(destination).parent
        if not parent.is_relative_to(PureWindowsPath(folder)):
            raise ValueError("Process Person destination escaped its reviewed folder.")
        return str(parent)

    moves, folders, blocked, collisions = [], {}, [], []
    locations = resolver.resolve_file_ids_with_errors(sorted(ids))
    identities = {}
    authoritative_hashes = {}
    with db.read_snapshot() as connection:
        has_hashes = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='asset_hashes'"
        ).fetchone() is not None
        file_columns = {row["name"] for row in connection.execute("PRAGMA table_info(files)").fetchall()}
        original_column = "f.original_filename" if "original_filename" in file_columns else "NULL"
        ordered_ids = sorted(ids)
        for offset in range(0, len(ordered_ids), 400):
            chunk = ordered_ids[offset:offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = connection.execute(
                "SELECT ai.file_id,ai.asset_id,f.path,f.filename, " + original_column + " AS original_filename, "
                "CASE WHEN " + original_column + " IS NULL OR " + original_column + "='' THEN "
                "(SELECT p.prepared_payload FROM guarded_operation_checkpoints p "
                "JOIN guarded_operations o ON p.operation_id=o.operation_id "
                "WHERE p.checkpoint_type='prepared' AND o.operation_kind=? "
                "AND p.range_start_file_id=f.file_id AND p.range_end_file_id=f.file_id "
                "ORDER BY p.recorded_at,p.sequence_number LIMIT 1) END AS original_payload "
                "FROM asset_identities ai JOIN files f ON f.file_id=ai.file_id "
                "WHERE f.file_id IN (" + placeholders + ")",
                [MOVE_OPERATION_KIND, *chunk],
            ).fetchall()
            identities.update({row["file_id"]: dict(row) for row in rows})
            if has_hashes:
                rows = connection.execute(
                    "SELECT file_id,content_hash FROM asset_hashes WHERE hash_algorithm='sha256' "
                    "AND status IN ('ok','ready','verified') AND file_id IN (" + placeholders + ")",
                    chunk,
                ).fetchall()
                for row in rows:
                    authoritative_hashes.setdefault(row["file_id"], []).append(row["content_hash"])
    candidate_paths = {}
    for index, fid in enumerate(sorted(ids), 1):
        source = locations.locations.get(fid)
        row = identities.get(fid)
        if source is None or row is None:
            continue
        try:
            uid = validate_asset_id(row["asset_id"])
            destination_id = root_id if action == "move" else source.logical_root_id
            parent = destination_folder(fid, source.canonical_relative_path)
            parent = "" if parent == "." else parent
            name = _filename(PureWindowsPath(source.canonical_relative_path).name, uid, request, index)
            relative = canonicalize_relative_path(str(PureWindowsPath(parent) / name)).canonical_path
            candidate_paths[fid] = str(join_root_relative(context.roots[destination_id], relative))
        except (KeyError, OSError, RuntimeError, ValueError):
            continue
    destination_owners = {}
    unique_paths = list(dict.fromkeys(candidate_paths.values()))
    with db.read_snapshot() as connection:
        for offset in range(0, len(unique_paths), 400):
            chunk = unique_paths[offset:offset + 400]
            values = ",".join("(?)" for _ in chunk)
            rows = connection.execute(
                "WITH candidates(path) AS (VALUES " + values + ") "
                "SELECT path,(SELECT file_id FROM files WHERE files.path=candidates.path LIMIT 1) AS owner "
                "FROM candidates", chunk,
            ).fetchall()
            destination_owners.update({row["path"]: row["owner"] for row in rows})
    resolved_destination_roots = {}
    destinations, source_keys = set(), set()
    for index, fid in enumerate(sorted(ids), 1):
        try:
            if fid in locations.errors:
                raise locations.errors[fid]
            source = locations.locations[fid]
            row = identities.get(fid)
            if row is None:
                raise ValueError("File has no authoritative registered UUID.")
            uid = validate_asset_id(row["asset_id"])
            if source.logical_root_id not in context.roots:
                raise ValueError("Source is outside the marked fixture roots.")
            details = _regular(source.path)
            sidecars = detect_move_sidecars(source.path)
            if sidecars:
                raise ValueError("Unsupported associated sidecar(s): " + ", ".join(path.name for path in sidecars))
            with resolver.open_resolved(source) as verified:
                sha = _sha256_verified(verified)
            if _stat_evidence(filesystem_io_path(source.path).lstat()) != _stat_evidence(details):
                raise ValueError("The source changed during preview.")
            hashes = authoritative_hashes.get(fid, [])
            if hashes and any(not isinstance(item, str) or item.lower() != sha for item in hashes):
                raise ValueError("Current source bytes differ from authoritative hash evidence. Review the modified file first.")
            dest_root_id = root_id if action == "move" else source.logical_root_id
            dest_root = context.roots[dest_root_id]
            parent = destination_folder(fid, source.canonical_relative_path)
            parent = "" if parent == "." else parent
            proposed_name = _filename(PureWindowsPath(source.canonical_relative_path).name, uid, request, index)
            relative = canonicalize_relative_path(str(PureWindowsPath(parent) / proposed_name)).canonical_path
            if person is not None:
                expected = person[str(fid)]
                if (expected["root_id"] != source.logical_root_id or expected["relative_path"] != source.canonical_relative_path
                        or expected["asset_id"] != uid or expected["sha256"] != sha or expected["destination"] != relative):
                    raise ValueError("Source evidence changed since Process Person review.")
            for creation in _folder_plan(dest_root, dest_root_id, parent, bool(request["create_folders"])):
                folders[(creation["root_id"], creation["relative_path"])] = creation
            destination = join_root_relative(dest_root, relative)
            key = canonical_absolute_path_key(destination)
            if key == canonical_absolute_path_key(source.path):
                raise ValueError("The proposed destination is the current location.")
            if key in destinations or not _destination_absent(destination):
                raise ValueError("Destination filename collision.")
            compat_owner = destination_owners.get(str(destination))
            if compat_owner is not None and compat_owner != fid:
                raise ValueError("The proposed destination is already registered.")
            resolution = resolved_destination_roots.get(dest_root_id)
            if resolution is None:
                resolution = roots.resolve(dest_root_id, require_database=True, require_enabled=True)
                resolved_destination_roots[dest_root_id] = resolution
            collisions.append((fid, resolution.database_root_name, canonicalize_relative_path(relative).identity_key))
            destinations.add(key)
            source_keys.add(canonical_absolute_path_key(source.path))
            moves.append({"file_id": fid, "asset_id": uid,
                    "old_root_id": source.logical_root_id, "old_relative_path": source.canonical_relative_path,
                    "old_stored_path": str(row["path"]), "source_identity": _stat_evidence(details),
                    "content_sha256": sha, "size_bytes": details.st_size,
                    "destination_root_id": dest_root_id, "destination_relative_path": relative,
                    "original_filename": (str(row["original_filename"]) if row["original_filename"] else
                        PureWindowsPath(parse_prepared_move(row["original_payload"])["source"]["relative_path"]).name
                        if row["original_payload"] is not None else PureWindowsPath(source.canonical_relative_path).name)})
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            blocked.append({"file_id": fid, "reason": str(exc)})
    if source_keys & destinations:
        blocked.append({"reason": "A destination overlaps another selected source location."})
    with db.read_snapshot() as conn:
        guards = v2_guards(conn) if fixture_checkpoint_module(conn) is v2 else None
        for name, fid, relative in ManagedFileMoveExecutor._destination_conflicts(conn, collisions):
            blocked.append({"file_id": fid, "reason": f"Registered destination collision in {name}: {relative}"})
    return {"version": PLAN_VERSION, "operation_id": operation_id, "request": request,
            "configuration_sha256": context.config_sha256, "catalog_identity": context.catalog_identity,
            "marker_evidence": context.marker_evidence,
            **({"v2_guards": guards} if guards is not None else {}),
            "moves": moves, "folder_creations": sorted(folders.values(), key=lambda row: (row["root_id"], len(PureWindowsPath(row["relative_path"]).parts), row["relative_path"])),
            "blocked": blocked}


def _atomic_json(path: Path, payload: dict, *, exclusive: bool = False) -> None:
    data = _canonical_bytes(payload)
    if exclusive:
        with path.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        return
    if not _destination_absent(path):
        _regular(path)
    tmp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    with tmp.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(.025)


def _operation_dir(context: FixtureContext, operation_id: str) -> Path:
    validate_asset_id(operation_id)
    path = context.control / operation_id
    if not path.is_dir():
        raise KeyError(operation_id)
    _safe_root(path)
    return path


def _manifest(plan: dict) -> dict:
    return {"moves": [{key: move[key] for key in ("file_id", "destination_root_id", "destination_relative_path")}
                      for move in plan["moves"]]}


def _read_plan(context: FixtureContext, operation_id: str) -> tuple[Path, dict]:
    directory = _operation_dir(context, operation_id)
    plan = _read_json(directory / "plan.json")
    if (plan.get("version") != PLAN_VERSION or plan.get("operation_id") != operation_id
            or plan.get("configuration_sha256") != context.config_sha256
            or plan.get("catalog_identity") != context.catalog_identity
            or plan.get("marker_evidence") != context.marker_evidence
            or plan.get("blocked") or _read_json(directory / "manifest.json") != _manifest(plan)):
        raise ValueError("The recorded plan no longer matches this fixture.")
    return directory, plan


def _public(plan: dict, state: dict, **options: Any) -> dict:
    return {"operation_id": plan["operation_id"], "preview_digest": _digest(plan),
            "moves": plan["moves"], "folder_creations": plan["folder_creations"], "blocked": plan["blocked"],
            **state, **options, "fixture_only": True}


def _engine_request(context: FixtureContext, directory: Path, operation_id: str, digest: str | None = None) -> ManagedFileMoveRequest:
    return ManagedFileMoveRequest(database_path=context.database, manifest_path=directory / "manifest.json",
                                  config_path=context.config.config_path, apply=digest is not None,
                                  preview_digest=digest, acknowledgement=MOVE_ACKNOWLEDGEMENT if digest else None,
                                  operation_id=operation_id, requested_by="Studio fixture operator",
                                  reason="Reviewed fixture file operation", profile="fixture", timeout_seconds=3600)


def _ledger(context: FixtureContext, operation_id: str) -> dict | None:
    with closing(_open_readonly(context.database)) as conn:
        if not conn.execute("SELECT 1 FROM guarded_operations WHERE operation_id=?", (operation_id,)).fetchone():
            return None
        operation = fixture_checkpoint_module(conn).inspect_guarded_operation(conn, operation_id)
        if not operation.get("chain_valid") or operation.get("operation_kind") != MOVE_OPERATION_KIND:
            raise ValueError("The guarded movement checkpoint chain is invalid.")
        count = conn.execute("SELECT count(*) FROM guarded_operation_checkpoints WHERE operation_id=? AND checkpoint_type='committed'", (operation_id,)).fetchone()[0]
        return dict(operation, files_moved=count)


@contextmanager
def _writer_lease(context: FixtureContext):
    """Serialize fixture controller processes, in addition to the mover's DB lock."""
    from library_manager.managed_file_move import _create_file_handle, _close_windows_handle
    lock = context.control / "writer.lock"
    _regular(lock)
    handle = _create_file_handle(lock, access=0x80000000, share=0,
                                 flags=0x80 | 0x00200000, classification="fixture_writer_busy")
    try:
        yield
    finally:
        _close_windows_handle(handle)


def _check_created(context: FixtureContext, state: dict) -> set[tuple[str, str]]:
    keys = set()
    for folder in state.get("created_folders", []):
        path = join_root_relative(context.roots[folder["root_id"]], folder["relative_path"])
        _safe_existing_parent(context.roots[folder["root_id"]], path / "probe")
        if _directory_identity(path) != folder["identity"]:
            raise ValueError("A previously created destination folder changed identity.")
        keys.add((folder["root_id"], folder["relative_path"]))
    return keys


def _revalidate_plan(context: FixtureContext, plan: dict, state: dict) -> None:
    current = plan_moves(context, plan["operation_id"], plan["request"])
    created = _check_created(context, state)
    approved = {(row["root_id"], row["relative_path"]) for row in plan["folder_creations"]}
    outstanding = {(row["root_id"], row["relative_path"]) for row in current["folder_creations"]}
    if (current["blocked"] or current["moves"] != plan["moves"] or current.get("v2_guards") != plan.get("v2_guards") or not created <= approved
            or outstanding != approved - created):
        raise ValueError("Source, destination, sidecar or folder evidence changed. A new preview is required.")


def _create_folders(context: FixtureContext, directory: Path, plan: dict, state: dict, cancelled) -> None:
    created = _check_created(context, state)
    for folder in plan["folder_creations"]:
        if cancelled():
            raise InterruptedError("Cancellation requested.")
        key = (folder["root_id"], folder["relative_path"])
        if key in created:
            continue
        root = context.roots[folder["root_id"]]
        path = join_root_relative(root, folder["relative_path"])
        _safe_existing_parent(root, path)
        from library_manager.studio_managed_move import _lease_directory_chain
        with ExitStack() as stack:
            _lease_directory_chain(stack, path.parent, add_file=True)
            if not _destination_absent(path):
                raise ValueError("An unowned destination folder appeared after preview.")
            filesystem_io_path(path).mkdir(exist_ok=False)
            fact = dict(folder, identity=_directory_identity(path))
            state.setdefault("created_folders", []).append(fact)
            _atomic_json(directory / "state.json", state)


def _verify_engine_preview(plan: dict, result: dict) -> str:
    if result.get("status") != "preview" or not result.get("preview_digest"):
        raise ValueError("Guarded mover preview blocked: " + str(result.get("failure_classification", "unavailable")))
    descriptor = result.get("descriptor")
    digest = result["preview_digest"]
    if not isinstance(descriptor, dict) or _digest(descriptor) != digest:
        raise ValueError("Guarded mover descriptor is invalid.")
    if descriptor.get("v2_backup_authorization", {}).get("guards") != plan.get("v2_guards"):
        raise ValueError("Guarded catalog generation differs from the approved Studio preview.")
    actual = descriptor.get("moves", [])
    if len(actual) != len(plan["moves"]):
        raise ValueError("Guarded mover selected different files.")
    for expected, move in zip(plan["moves"], actual):
        src, dst = move["source"], move["destination"]
        if (move["file_id"] != expected["file_id"] or move["asset_id"] != expected["asset_id"]
                or src["logical_root_id"] != expected["old_root_id"]
                or src["relative_path"] != expected["old_relative_path"]
                or src["stored_path"] != expected["old_stored_path"]
                or src["filesystem_identity"] != expected["source_identity"]
                or src["content_sha256"] != expected["content_sha256"]
                or dst["logical_root_id"] != expected["destination_root_id"]
                or dst["relative_path"] != expected["destination_relative_path"]):
            raise ValueError("Guarded move evidence differs from the approved Studio preview.")
    return digest


@dataclass
class RunningOperation:
    context: FixtureContext
    cancellation: threading.Event
    progress: dict
    message: str = ""


class FixtureOperationRegistry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._active: dict[tuple[str, str], RunningOperation] = {}

    def read_context(self, profile: str) -> FixtureContext:
        # Use an active operation's already-validated catalog identity solely
        # for read/cancel routes, never for initiating a new writer.
        with self._lock:
            known = next((job.context for job in self._active.values()), None)
        return fixture_context(profile, known=known)

    def preview(self, context: FixtureContext, request: dict) -> dict:
        operation_id = str(uuid4())
        plan = plan_moves(context, operation_id, request)
        if plan["blocked"]:
            return _public(plan, {"status": "blocked", "message": "Review the blocking evidence.", "recovery_required": False})
        directory = context.control / operation_id
        directory.mkdir(exist_ok=False)
        _atomic_json(directory / "plan.json", plan, exclusive=True)
        _atomic_json(directory / "manifest.json", _manifest(plan), exclusive=True)
        state = {"status": "previewed", "progress": {"completed": 0, "total": len(plan["moves"]), "phase": "preview"},
                 "message": "Review the exact destination paths and confirm.", "recovery_required": False}
        if not plan["folder_creations"]:
            from library_manager.studio_managed_move import StudioManagedMoveExecutor
            engine = StudioManagedMoveExecutor(fixture_root=context.root)
            result = engine.preview(_engine_request(context, directory, operation_id))
            try:
                _verify_engine_preview(plan, result)
            except ValueError as exc:
                state.update(status="blocked", message=str(exc))
                _atomic_json(directory / "state.json", state, exclusive=True)
                return _public(plan, state, blocked=[{"reason": str(exc)}])
            _atomic_json(directory / "engine_preview.json", result, exclusive=True)
        _atomic_json(directory / "state.json", state, exclusive=True)
        return _public(plan, state, status="ready")

    def status(self, context: FixtureContext, operation_id: str) -> dict:
        directory, plan = _read_plan(context, operation_id)
        with self._lock:
            state = _read_json(directory / "state.json")
            running = self._active.get((str(context.root), operation_id))
            if running:
                return _public(plan, state, status="running", progress=dict(running.progress),
                               message=running.message or "Managed operation running.")
            if any(root == str(context.root) for root, _ in self._active):
                return _public(plan, state)
        operation = _ledger(context, operation_id)
        if operation:
            engine_digest = _verify_engine_preview(plan, _read_json(directory / "engine_preview.json"))
            if operation["descriptor_sha256"] != engine_digest:
                raise ValueError("Guarded ledger does not match the approved preview.")
            state["progress"] = {"completed": operation["files_moved"], "total": len(plan["moves"]),
                                 "phase": operation["head_checkpoint_type"]}
            if operation["lifecycle"] == "complete":
                state.update(status="complete", recovery_required=False, message="All mappings committed and verified.")
            elif operation["lifecycle"] == "active":
                state.update(status="paused" if state.get("status") != "indeterminate" else "indeterminate",
                             recovery_required=True, message=state.get("message") or "Resume the same guarded operation.")
        elif state["status"] == "running":
            state.update(status="paused", recovery_required=True,
                         message="Service stopped before guarded initialization. Create and confirm a fresh preview.")
        return _public(plan, state)

    def list(self, context: FixtureContext) -> dict:
        items = []
        for directory in context.control.iterdir():
            if not directory.is_dir() or _is_reparse(directory.lstat()):
                continue
            try:
                items.append(self.status(context, directory.name))
            except (ValueError, KeyError, OSError, sqlite3.Error):
                continue
        return {"items": items}

    def start(self, context: FixtureContext, operation_id: str, digest: str, acknowledgement: str, *, resume: bool) -> dict:
        directory, plan = _read_plan(context, operation_id)
        if acknowledgement != MOVE_ACKNOWLEDGEMENT or digest != _digest(plan):
            raise ValueError("The exact preview digest and explicit acknowledgement are required.")
        key = (str(context.root), operation_id)
        with self._lock:
            if any(root == key[0] for root, _ in self._active):
                raise RuntimeError("A fixture file operation is already running.")
            status = self.status(context, operation_id)
            if (resume and status["status"] not in {"paused", "indeterminate"}) or (not resume and status["status"] != "previewed"):
                raise RuntimeError("Operation is not ready for this action.")
            state = _read_json(directory / "state.json")
            state.update(status="running", message="Managed operation running.")
            _atomic_json(directory / "state.json", state)
            self._active[key] = RunningOperation(context, threading.Event(), dict(status["progress"]))
            threading.Thread(target=self._run, args=(context, directory, plan, key, resume), daemon=True,
                             name="studio-fixture-file-operation").start()
            return self.status(context, operation_id)

    def cancel(self, context: FixtureContext, operation_id: str) -> dict:
        with self._lock:
            running = self._active.get((str(context.root), operation_id))
            if running:
                running.cancellation.set()
                running.message = "Cancellation requested; stopping at a safe checkpoint."
            return self.status(context, operation_id)

    def _run(self, context: FixtureContext, directory: Path, plan: dict, key: tuple[str, str], resume: bool) -> None:
        from library_manager.studio_managed_move import StudioManagedMoveExecutor

        running = self._active[key]
        state = _read_json(directory / "state.json")

        def progress(update: dict) -> None:
            with self._lock:
                if "files_moved" in update:
                    running.progress["completed"] = update["files_moved"]
                if "phase" in update:
                    running.progress["phase"] = update["phase"]
                if "batch_number" in update:
                    running.progress["batch_number"] = update["batch_number"]
        try:
            with _writer_lease(context):
                fresh = fixture_context("fixture")
                if (fresh.config_sha256 != context.config_sha256 or fresh.catalog_identity != context.catalog_identity
                        or fresh.marker_evidence != context.marker_evidence):
                    raise ValueError("Fixture changed while awaiting execution.")
                person = plan["request"].get("person_manifest")
                inventory = None
                if person is not None:
                    seals = plan["request"].get("person_history")
                    inventory = ApprovedInventory(person, (seals,) if isinstance(seals, dict) else tuple(seals or ()))
                engine = StudioManagedMoveExecutor(fixture_root=context.root, cancelled=running.cancellation.is_set,
                                                   progress=progress, inventory=inventory, plan_sha256=_digest(plan))
                operation_id = plan["operation_id"]
                ledger = _ledger(context, operation_id)
                if resume and ledger is None:
                    raise ValueError("No guarded authorization was recorded. Create and confirm a fresh preview.")
                if not resume and ledger is not None:
                    raise ValueError("The guarded operation requires resume.")
                engine_path = directory / "engine_preview.json"
                if ledger is None:
                    _revalidate_plan(context, plan, state)
                    _create_folders(context, directory, plan, state, running.cancellation.is_set)
                    if running.cancellation.is_set():
                        raise InterruptedError("Cancellation requested.")
                    if _destination_absent(engine_path):
                        engine_preview = engine.preview(_engine_request(context, directory, operation_id))
                        engine_digest = _verify_engine_preview(plan, engine_preview)
                        _atomic_json(engine_path, engine_preview, exclusive=True)
                    else:
                        engine_digest = _verify_engine_preview(plan, _read_json(engine_path))
                    result = engine.apply(_engine_request(context, directory, operation_id, engine_digest))
                else:
                    engine_digest = _verify_engine_preview(plan, _read_json(engine_path))
                    if ledger["descriptor_sha256"] != engine_digest:
                        raise ValueError("Guarded authorization does not match the reviewed preview.")
                    result = engine.resume(_engine_request(context, directory, operation_id, engine_digest))
                state["engine_result"] = {k: v for k, v in result.items() if k != "descriptor"}
                if result["status"] in {"complete", "already_complete"}:
                    state.update(status="complete", recovery_required=False, message="All mappings committed and verified.")
                else:
                    ledger = _ledger(context, operation_id)
                    recovery = bool(ledger and ledger["lifecycle"] == "active") or bool(state.get("created_folders")) or running.cancellation.is_set()
                    state.update(status="indeterminate" if result["status"] == "indeterminate" else ("paused" if recovery else "blocked"),
                                 recovery_required=recovery, message=str(result.get("failure_classification", "Guarded operation stopped.")))
        except InterruptedError as exc:
            state.update(status="paused", recovery_required=True, message=str(exc))
        except Exception as exc:
            try:
                ledger = _ledger(context, plan["operation_id"])
                recovery = bool(ledger and ledger["lifecycle"] == "active") or bool(state.get("created_folders"))
            except Exception:
                recovery = True
            state.update(status="paused" if recovery else "blocked", recovery_required=recovery, message=str(exc))
        finally:
            state["progress"] = dict(running.progress)
            try:
                with self._lock:
                    _atomic_json(directory / "state.json", state)
            finally:
                with self._lock:
                    self._active.pop(key, None)


def file_history(context: FixtureContext, file_id: int) -> dict:
    db = context.db
    current = db.fetch_one("SELECT f.root_name,f.relative_path,f.filename,ai.asset_id FROM files f JOIN asset_identities ai ON ai.file_id=f.file_id WHERE f.file_id=?", (file_id,))
    if current is None:
        raise KeyError(file_id)
    original = _stored_original(db, file_id, current["filename"])
    rows = db.fetch_all(
        "SELECT p.operation_id,p.batch_number,p.prepared_payload,p.recorded_at FROM guarded_operation_checkpoints p "
        "JOIN guarded_operations o ON p.operation_id=o.operation_id WHERE p.checkpoint_type='prepared' AND "
        "o.operation_kind=? AND p.range_start_file_id=? AND p.range_end_file_id=? ORDER BY p.recorded_at,p.sequence_number",
        (MOVE_OPERATION_KIND, file_id, file_id),
    )
    stage_records = {}
    with db.read_snapshot() as connection:
        for offset in range(0, len(rows), 300):
            chunk = rows[offset:offset + 300]
            predicates = " OR ".join("(operation_id=? AND batch_number=?)" for _ in chunk)
            parameters = [value for row in chunk for value in (row["operation_id"], row["batch_number"])]
            for stage in connection.execute(
                "SELECT operation_id,batch_number,checkpoint_type,recorded_at "
                "FROM guarded_operation_checkpoints WHERE " + predicates, parameters
            ).fetchall():
                key = (stage["operation_id"], stage["batch_number"])
                stage_records.setdefault(key, {})[stage["checkpoint_type"]] = stage["recorded_at"]
    items = []
    for row in rows:
        ledger = _ledger(context, row["operation_id"])
        move = parse_prepared_move(row["prepared_payload"])
        src, dst = move["source"], move["destination"]
        stages = stage_records.get((row["operation_id"], row["batch_number"]), {})
        committed = "committed" in stages
        mapping = "mapping_applied" in stages
        if src["logical_root_id"] == dst["logical_root_id"] and PureWindowsPath(src["relative_path"]).parent == PureWindowsPath(dst["relative_path"]).parent:
            kind = "rename"
        elif PureWindowsPath(src["relative_path"]).name != PureWindowsPath(dst["relative_path"]).name:
            kind = "move_and_rename"
        else:
            kind = "move"
        items.append({"operation_id": row["operation_id"], "file_id": file_id, "asset_id": move["asset_id"],
                      "original_filename": original, "old_root_id": src["logical_root_id"], "old_relative_path": src["relative_path"],
                      "destination_root_id": dst["logical_root_id"], "destination_relative_path": dst["relative_path"],
                      "operation_type": kind, "timestamp": stages.get("committed", row["recorded_at"]),
                      "verification_status": "verified_committed" if committed else ("mapping_applied" if mapping else "prepared"),
                      "recovery_status": "committed" if committed else ("resume_required" if ledger["lifecycle"] == "active" else ledger["lifecycle"])})
    return {"items": items, "current": current, "original_filename": original}
