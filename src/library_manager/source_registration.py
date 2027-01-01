"""Bind approved source evidence to guarded file registration without owning a writer."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import sqlite3

from library_manager import source_history as history


class SourceHistoryConflict(RuntimeError):
    """No source association is safe for this entire batch."""


def _digest(value) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


_TABLES = "('source_inventories','source_items','source_links')"


def _installed(conn, *, writing=False) -> bool:
    rows = conn.execute(
        f"SELECT sql FROM main.sqlite_master WHERE lower(tbl_name) IN {_TABLES} AND sql IS NOT NULL"
    ).fetchall()
    if not rows:
        return False
    # Earlier inventories lack the optional destination lookup index.
    if {r[0] for r in rows} - {history.TARGET_INDEX} != set(history.SOURCE_SCHEMA):
        raise SourceHistoryConflict("Source history schema is incomplete, modified or has triggers.")
    if writing and conn.execute(
        f"SELECT 1 FROM sqlite_temp_master WHERE lower(tbl_name) IN {_TABLES} LIMIT 1"
    ).fetchone():
        raise SourceHistoryConflict("Temporary objects interfere with source history.")
    return True


@dataclass(frozen=True)
class SourceRegistration:
    job_id: str
    root_name: str
    # Literal registration path, stable 1-based source key, verified content and size.
    bindings: tuple[tuple[str, int, str, int], ...]
    inventory_digest: str
    capture_items: tuple[history.SourceItem, ...] = ()
    companion_checks: tuple[dict, ...] = ()

    def summary(self) -> dict:
        return {
            "mode": "capture" if self.capture_items else "reconcile",
            "job_id": self.job_id,
            "inventory_digest": self.inventory_digest,
            "binding_digest": _digest(self.bindings),
            "planned_links": len(self.bindings),
        }


def _pending(conn, job_id, root_name, candidates):
    job = conn.execute(
        "SELECT policy,manifest_sha256 FROM source_inventories WHERE job_id=?", (job_id,)
    ).fetchone()
    if not job or job[0] != "inventory.v1":
        raise SourceHistoryConflict("The requested source inventory is missing or unsupported.")
    rows = conn.execute(
        "SELECT i.*,l.file_id,l.asset_id FROM source_items i LEFT JOIN source_links l ON l.item_id=i.id "
        "WHERE i.job_id=? ORDER BY i.item_key LIMIT 1001", (job_id,)
    ).fetchall()
    if not rows or len(rows) > 1000:
        raise SourceHistoryConflict("Source inventory is empty or exceeds the Process Person limit.")
    targets = {}
    for row in rows:
        target = (row["registration_root"], row["registration_path"])
        if target in targets:
            raise SourceHistoryConflict("Source inventory has ambiguous registration destinations.")
        targets[target] = row
    bindings = []
    for path, sha, size in candidates:
        row = targets.get((root_name, path))
        if (not row or row["file_id"] is not None or not sha
                or row["sha256"] != sha or row["size_bytes"] != size):
            raise SourceHistoryConflict("A proposed file differs from its pending source entry.")
        bindings.append((path, row["item_key"], sha, size))
    return SourceRegistration(job_id, root_name, tuple(bindings),
                              _digest([tuple(job), [tuple(row) for row in rows]]))


def _reject_pending_targets(conn, root_name, paths):
    # A new in-place import must never steal a pending pre-move destination.
    for offset in range(0, len(paths), 300):
        batch = paths[offset:offset + 300]
        marks = ",".join("?" for _ in batch)
        if conn.execute(
            "SELECT 1 FROM source_items i LEFT JOIN source_links l ON l.item_id=i.id "
            f"WHERE i.registration_root=? AND i.registration_path IN ({marks}) AND l.item_id IS NULL LIMIT 1",
            (root_name, *batch),
        ).fetchone():
            raise SourceHistoryConflict("A destination has pending source evidence. Supply its source_history_job_id.")


def registration_job_id(operation_id: str) -> str:
    return "registration:" + operation_id


def plan_registration(db, *, operation_id, source_job_id, root_id, root_name,
                      rows, proposed, compute_hashes) -> SourceRegistration | None:
    """Run during preview and fresh apply. A legacy catalog never gains tables here."""
    with db.read_snapshot() as conn:
        if not _installed(conn):
            if source_job_id is not None:
                raise SourceHistoryConflict("Source history is not installed in this catalog.")
            return None
        if not proposed:
            if source_job_id is not None:
                _pending(conn, source_job_id, root_name, [])
            return None
        if not compute_hashes or not root_id or not root_name:
            raise SourceHistoryConflict("Source history requires a resolved root and compute_hashes=true.")
        if len(rows) > 1000:
            raise SourceHistoryConflict("Limit a source inventory to 1,000 files.")
        if any(type(r.get("size_bytes")) is not int or r["size_bytes"] < 0 for r in rows):
            raise SourceHistoryConflict("Source history requires verified file sizes.")
        if source_job_id is not None:
            candidates = [(r["relative_path"], r.get("_registration_sha256"), r["size_bytes"]) for r in proposed]
            return _pending(conn, source_job_id, root_name, candidates)

        _reject_pending_targets(conn, root_name, [r["relative_path"] for r in proposed])
        job_id = registration_job_id(operation_id)
        if conn.execute("SELECT 1 FROM source_inventories WHERE job_id=?", (job_id,)).fetchone():
            raise SourceHistoryConflict("This registration already has a source inventory. Use a new operation ID.")
        items, bindings, companions = [], [], []
        for key, row in enumerate(rows, 1):
            path, sha = row["relative_path"], row.get("_registration_sha256")
            if not sha or not row.get("_filesystem_evidence"):
                raise SourceHistoryConflict("The complete source inventory could not be verified.")
            fid, uid = None, None
            if row["classification"] == "unchanged":
                fid = row["existing_file_id"]
                identity = conn.execute(
                    "SELECT a.asset_id FROM asset_identities a JOIN files f ON a.file_id=f.file_id "
                    "WHERE f.file_id=? AND f.root_name=? AND f.relative_path=?", (fid, root_name, path)
                ).fetchone()
                if not identity:
                    raise SourceHistoryConflict("Existing source identity or location is unavailable.")
                uid = identity[0]
            elif row["classification"] == "new":
                bindings.append((path, key, sha, row["size_bytes"]))
            if row["classification"] != "new":
                companions.append({
                    "path": row["path"], "relative_path": path, "size_bytes": row["size_bytes"],
                    "mtime_ns": row["mtime_ns"], "_expected_sha256": sha,
                    "_filesystem_evidence": dict(row["_filesystem_evidence"]),
                })
            items.append(history.SourceItem(root_id, path, row["size_bytes"], row["mtime_ns"], sha, fid, uid))
        try:
            history.verify_registered_content(conn, items)
        except ValueError as exc:
            raise SourceHistoryConflict(str(exc)) from exc
        return SourceRegistration(job_id, root_name, tuple(bindings),
                                  _digest([asdict(item) for item in items]), tuple(items), tuple(companions))


def apply_registration(conn, plan: SourceRegistration, root_name: str, rows, identities) -> int:
    """Called after guarded allocation, before final filesystem checks and commit."""
    if not conn.in_transaction or plan.root_name != root_name or not _installed(conn, writing=True):
        raise SourceHistoryConflict("Source history is unavailable in this registration transaction.")
    expected = {path: (key, sha, size) for path, key, sha, size in plan.bindings}
    if len(expected) != len(plan.bindings) or len(expected) != len(rows) or len(rows) != len(identities):
        raise SourceHistoryConflict("Registration membership changed after source review.")
    before = conn.total_changes
    try:
        if plan.capture_items:
            _reject_pending_targets(conn, root_name, list(expected))
            if conn.execute("SELECT 1 FROM source_inventories WHERE job_id=?", (plan.job_id,)).fetchone():
                raise SourceHistoryConflict("Source inventory changed after preview.")
            history.capture(conn, plan.job_id, list(plan.capture_items),
                            root_names={plan.capture_items[0].root_id: root_name})
        else:
            candidates = [(path, sha, size) for path, _, sha, size in plan.bindings]
            if _pending(conn, plan.job_id, root_name, candidates) != plan:
                raise SourceHistoryConflict("The reviewed source inventory changed before registration.")
        for row, identity in zip(rows, identities, strict=True):
            path = row["relative_path"]
            binding = expected.pop(path, None)
            if not binding or binding[1:] != (row.get("_expected_sha256"), row["size_bytes"]):
                raise SourceHistoryConflict("Source path or content changed during registration.")
            # The allocated record and its first exact hash commit together. A retry can
            # then verify this file as an existing source using the same catalog evidence.
            inserted = conn.execute(
                "INSERT INTO main.asset_hashes(file_id,hash_algorithm,content_hash,size_bytes,source_mtime_ns,status) "
                "SELECT ?,'sha256',?,?,?,'ok' WHERE NOT EXISTS "
                "(SELECT 1 FROM main.asset_hashes WHERE file_id=?)",
                (identity["file_id"], binding[1], row["size_bytes"], row["mtime_ns"], identity["file_id"]),
            )
            if inserted.rowcount != 1:
                raise SourceHistoryConflict("The allocated file ID already has catalog hash evidence.")
            history.bind_registered_item(
                conn, plan.job_id, binding[0], file_id=identity["file_id"], asset_id=identity["asset_id"],
                database_root_name=root_name, registered_relative_path=path, verified_sha256=binding[1],
            )
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise SourceHistoryConflict("Source history verification failed. Registration was stopped.") from exc
    return conn.total_changes - before
