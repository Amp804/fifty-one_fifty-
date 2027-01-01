"""Source evidence for a single reviewed inventory. No connection or commit authority."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import PureWindowsPath
import re
import sqlite3

from library_manager.asset_identity import validate_asset_id
from library_manager.path_identity import canonicalize_relative_path


@dataclass(frozen=True)
class SourceItem:
    root_id: str
    relative_path: str
    size_bytes: int
    mtime_ns: int
    sha256: str | None
    file_id: int | None = None
    asset_id: str | None = None
    download_event: str | None = None
    downloaded_at: str | None = None
    target_root_id: str | None = None
    target_relative_path: str | None = None


def inventory_positions(locations):
    """Use exact parent spelling. Enumeration order is not a download timestamp."""
    parents = [(root, str(PureWindowsPath(path).parent)) for root, path in locations]
    totals, seen = Counter(parents), Counter()
    for key in parents:
        seen[key] += 1
        yield (key[1] if key[1] != "." else None), seen[key], totals[key]


TARGET_INDEX = "CREATE INDEX source_destination ON source_items(registration_root,registration_path)"
SOURCE_SCHEMA = (
    """CREATE TABLE source_inventories (
        job_id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, policy TEXT NOT NULL,
        manifest_sha256 TEXT NOT NULL)""",
    """CREATE TABLE source_items (
        id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES source_inventories(job_id),
        item_key INTEGER NOT NULL, root_id TEXT NOT NULL, parent TEXT, relative_path TEXT NOT NULL,
        sequence INTEGER NOT NULL, size_bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
        sha256 TEXT, download_event TEXT, downloaded_at TEXT,
        registration_root TEXT NOT NULL, registration_path TEXT NOT NULL,
        UNIQUE(job_id,item_key), UNIQUE(job_id,root_id,relative_path))""",
    """CREATE INDEX source_folder ON source_items(job_id,root_id,parent,sequence)""",
    """CREATE INDEX source_download ON source_items(job_id,download_event)
                    WHERE download_event IS NOT NULL""",
    """CREATE TABLE source_links (
        item_id INTEGER PRIMARY KEY REFERENCES source_items(id), file_id INTEGER NOT NULL,
        asset_id TEXT NOT NULL, linked_at TEXT NOT NULL)""",
    "CREATE INDEX source_asset ON source_links(asset_id,file_id,item_id)",
)


def install_fixture_schema(conn: sqlite3.Connection):
    """Called only during synthetic catalog construction, never while browsing."""
    if not conn.in_transaction:
        raise ValueError("An enclosing fixture transaction is required.")
    for statement in (*SOURCE_SCHEMA, TARGET_INDEX):
        conn.execute(statement)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _link(conn, item_id, file_id, asset_id):
    validate_asset_id(asset_id)
    if not conn.execute("SELECT 1 FROM asset_identities a JOIN files f ON a.file_id=f.file_id "
                        "WHERE a.file_id=? AND a.asset_id=?", (file_id, asset_id)).fetchone():
        raise ValueError("The registered file and UUID do not match.")
    conn.execute("INSERT INTO source_links VALUES(?,?,?,?)", (item_id, file_id, asset_id, _now()))


def inventory_manifest(items: list[SourceItem], root_names: dict[str, str]) -> str:
    """Use the original inventory.v1 serialization for both capture and read-only checks."""
    return hashlib.sha256(json.dumps([root_names, [vars(i) for i in items]], sort_keys=True).encode()).hexdigest()


def verify_registered_content(conn: sqlite3.Connection, items: list[SourceItem]) -> None:
    registered = [item for item in items if item.file_id is not None]
    if not registered:
        return
    columns = {row[1] for row in conn.execute("PRAGMA main.table_info(asset_hashes)")}
    if not {"file_id", "hash_algorithm", "content_hash", "status"} <= columns:
        raise ValueError("Authoritative catalog SHA-256 evidence is unavailable.")
    for item in registered:
        hashes = conn.execute(
            "SELECT content_hash FROM main.asset_hashes WHERE file_id=? AND hash_algorithm='sha256' COLLATE NOCASE "
            "AND status IN ('ok','ready','verified')", (item.file_id,),
        ).fetchall()
        if not hashes or not item.sha256 or not re.fullmatch("[0-9a-f]{64}", item.sha256):
            raise ValueError("An existing source has no verifiable authoritative catalog SHA-256.")
        if any(not isinstance(row[0], str) or row[0].lower() != item.sha256 for row in hashes):
            raise ValueError("Current source bytes conflict with authoritative catalog SHA-256 evidence.")


def capture(conn: sqlite3.Connection, job_id: str, items: list[SourceItem], *, root_names: dict[str, str]):
    """Append a complete source set before any change, with 1-based job-local keys."""
    if not conn.in_transaction or not job_id or not items:
        raise ValueError("Capture needs a transaction, a job ID and a nonempty inventory.")
    manifest = inventory_manifest(items, root_names)
    previous = conn.execute("SELECT manifest_sha256 FROM source_inventories WHERE job_id=?", (job_id,)).fetchone()
    if previous:
        if previous[0] != manifest:
            raise ValueError("A different inventory already uses this job ID.")
        return
    verify_registered_content(conn, items)
    positions = inventory_positions((i.root_id, i.relative_path) for i in items)
    conn.execute("SAVEPOINT capture_source")
    try:
        conn.execute("INSERT INTO source_inventories VALUES(?,?,?,?)", (job_id, _now(), "inventory.v1", manifest))
        for key, (item, (parent, sequence, _)) in enumerate(zip(items, positions), 1):
            canonicalize_relative_path(item.relative_path)
            if (not root_names.get(item.root_id) or not item.root_id or any(c in item.root_id for c in "\\/:")
                    or item.size_bytes < 0 or (item.file_id is None) != (item.asset_id is None)
                    or (item.sha256 is not None and not re.fullmatch("[0-9a-f]{64}", item.sha256))
                    or (item.download_event is not None and not item.download_event.strip())
                    or (item.downloaded_at is not None and not datetime.fromisoformat(item.downloaded_at).tzinfo)):
                raise ValueError("Invalid source evidence.")
            if (item.target_root_id is None) != (item.target_relative_path is None):
                raise ValueError("A planned destination needs both root and relative path.")
            target_root = root_names.get(item.target_root_id or item.root_id)
            target_path = item.relative_path if item.target_relative_path is None else item.target_relative_path
            if not target_root or item.target_root_id == "":
                raise ValueError("Unknown registration root.")
            canonicalize_relative_path(target_path)
            row = conn.execute(
                "INSERT INTO source_items(job_id,item_key,root_id,parent,relative_path,sequence,"
                "size_bytes,mtime_ns,sha256,download_event,downloaded_at,registration_root,registration_path) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, key, item.root_id, parent, item.relative_path, sequence, item.size_bytes,
                 item.mtime_ns, item.sha256, item.download_event, item.downloaded_at, target_root, target_path))
            if item.asset_id is not None:
                if not conn.execute("SELECT 1 FROM files WHERE file_id=? AND root_name=? AND relative_path=?",
                                    (item.file_id, root_names[item.root_id], item.relative_path)).fetchone():
                    raise ValueError("Source location mismatch.")
                _link(conn, row.lastrowid, item.file_id, item.asset_id)
    except Exception:
        conn.execute("ROLLBACK TO capture_source")
        raise
    finally:
        conn.execute("RELEASE capture_source")


def bind_registered_item(conn, job_id, item_key, *, file_id, asset_id, database_root_name,
                         registered_relative_path, verified_sha256):
    """Link a pending item using the guarded registration result, never a hash search."""
    if not conn.in_transaction:
        raise ValueError("Binding requires the registration transaction.")
    row = conn.execute(
        "SELECT i.id,i.sha256,l.file_id,l.asset_id,i.registration_root,i.registration_path FROM source_items i "
        "LEFT JOIN source_links l ON l.item_id=i.id WHERE i.job_id=? AND i.item_key=?",
        (job_id, item_key)).fetchone()
    if not row or not row[1] or row[1] != verified_sha256:
        raise ValueError("Source item missing or content evidence changed.")
    if (row[4], row[5]) != (database_root_name, registered_relative_path):
        raise ValueError("Registration differs from the reviewed destination.")
    if row[2] is not None:
        if (row[2], row[3]) != (file_id, asset_id):
            raise ValueError("Source item already linked to another asset.")
        return
    current = conn.execute(
        "SELECT 1 FROM files WHERE file_id=? AND root_name=? AND relative_path=?",
        (file_id, database_root_name, registered_relative_path)).fetchone()
    if not current:
        raise ValueError("Registration location mismatch.")
    _link(conn, row[0], file_id, asset_id)
