"""Bind approved source evidence to guarded file registration without owning a writer."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import sqlite3

from library_manager import source_history as history
from library_manager.path_identity import PathIdentityError, canonicalize_relative_path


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
    root_id: str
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


def _pending(conn, job_id, root_id, root_name, candidates):
    job = conn.execute(
        "SELECT policy,manifest_sha256 FROM source_inventories WHERE job_id=?", (job_id,)
    ).fetchone()
    if not job or job[0] not in (history.LEGACY_POLICY, history.INVENTORY_POLICY):
        raise SourceHistoryConflict("The requested source inventory is missing or unsupported.")
    rows = conn.execute(
        "SELECT i.*,l.file_id,l.asset_id FROM source_items i LEFT JOIN source_links l ON l.item_id=i.id "
        "WHERE i.job_id=? ORDER BY i.item_key LIMIT 1001", (job_id,)
    ).fetchall()
    if not rows or len(rows) > 1000:
        raise SourceHistoryConflict("Source inventory is empty or exceeds the Process Person limit.")
    targets = {}
    for row in rows:
        if job[0] == history.INVENTORY_POLICY and row["registration_path"] == "":
            continue
        target = (row["registration_root"], row["registration_path"])
        if target in targets:
            raise SourceHistoryConflict("Source inventory has ambiguous registration destinations.")
        targets[target] = row
    bindings = []
    for path, sha, size in candidates:
        row = targets.get((root_name, path))
        if row and job[0] == history.LEGACY_POLICY and row["relative_path"] == path:
            raise SourceHistoryConflict("The legacy inventory does not establish an explicit destination.")
        if (not row or row["file_id"] is not None or not sha
                or row["sha256"] != sha or row["size_bytes"] != size):
            raise SourceHistoryConflict("A proposed file differs from its pending source entry.")
        bindings.append((path, row["item_key"], sha, size))
    return SourceRegistration(job_id, root_id, root_name, tuple(bindings),
                              _digest([tuple(job), [tuple(row) for row in rows]]))


def _legacy_observation_inventory(conn, job_id, manifest, root_id, root_name, check_deadline):
    """Prove a legacy in-place capture against its original, unmodified manifest."""
    rows = conn.execute(
        "SELECT i.*,l.file_id,l.asset_id,l.linked_at FROM source_items i "
        "LEFT JOIN source_links l ON l.item_id=i.id WHERE i.job_id=? ORDER BY i.item_key LIMIT 1001", (job_id,),
    ).fetchall()
    if not rows or len(rows) > 1000 or any(
        (row["root_id"], row["registration_root"], row["registration_path"]) !=
        (root_id, root_name, row["relative_path"]) for row in rows
    ):
        return False
    items = [history.SourceItem(root_id, row["relative_path"], row["size_bytes"], row["mtime_ns"],
                                row["sha256"], download_event=row["download_event"],
                                downloaded_at=row["downloaded_at"]) for row in rows]
    names = {root_id: root_name}
    if history.inventory_manifest(items, names) == manifest:
        return True
    # Existing companions were linked during capture, before newly allocated files.
    # Link timestamps only order the candidates. The original manifest must match exactly.
    linked = sorted((row["linked_at"], index) for index, row in enumerate(rows) if row["file_id"] is not None)
    for _, index in linked:
        if check_deadline is not None:
            check_deadline()
        row = rows[index]
        items[index] = replace(items[index], file_id=row["file_id"], asset_id=row["asset_id"])
        if history.inventory_manifest(items, names) == manifest:
            return True
    return False


def _reject_pending_targets(conn, root_id, root_name, paths, *, reconciliation=None, check_deadline=None):
    if not paths:
        return
    if check_deadline is not None:
        check_deadline()
    try:
        proposed_keys = {canonicalize_relative_path(path).identity_key for path in paths}
    except PathIdentityError as exc:
        raise SourceHistoryConflict("A proposed destination has invalid path evidence.") from exc
    if len(proposed_keys) != len(paths):
        raise SourceHistoryConflict("Proposed destinations share a canonical path.")

    # Only bindings verified by _pending can claim a literal reservation.
    authorized = {
        (reconciliation.job_id, key, path) for path, key, _, _ in reconciliation.bindings
    } if reconciliation is not None else set()
    # Read pending destinations once per batch. The root and nonempty path range
    # can use source_destination and exclude inventory.v2 observations.
    observations = set()
    for job_id, item_key, policy, manifest, source_path, destination in conn.execute(
        "SELECT i.job_id,i.item_key,j.policy,j.manifest_sha256,i.relative_path,i.registration_path FROM source_items i "
        "LEFT JOIN source_links l ON l.item_id=i.id LEFT JOIN source_inventories j ON j.job_id=i.job_id "
        "WHERE i.registration_root=? AND i.registration_path>'' AND l.item_id IS NULL",
        (root_name,),
    ):
        if check_deadline is not None:
            check_deadline()
        if job_id in observations:
            continue
        try:
            destination_key = canonicalize_relative_path(destination).identity_key
        except PathIdentityError as exc:
            raise SourceHistoryConflict("A pending destination has invalid path evidence.") from exc
        if destination_key not in proposed_keys:
            continue
        if (job_id, item_key, destination) in authorized:
            continue
        # Legacy intent is proven from the original, literal inventory evidence.
        if policy == history.LEGACY_POLICY and source_path == destination:
            if _legacy_observation_inventory(conn, job_id, manifest, root_id, root_name, check_deadline):
                observations.add(job_id)
                continue
            raise SourceHistoryConflict("The destination has legacy source evidence with ambiguous intent.")
        if reconciliation is not None:
            raise SourceHistoryConflict("A destination has competing pending source evidence.")
        raise SourceHistoryConflict("A destination has pending source evidence. Supply its source_history_job_id.")
    if check_deadline is not None:
        check_deadline()


def registration_job_id(operation_id: str) -> str:
    return "registration:" + operation_id


def plan_registration(db, *, operation_id, source_job_id, root_id, root_name,
                      rows, proposed, compute_hashes, deadline=None, check_deadline=None) -> SourceRegistration | None:
    """Run during preview and fresh apply. A legacy catalog never gains tables here."""
    with db.read_snapshot(deadline=deadline) as conn:
        if not _installed(conn):
            if source_job_id is not None:
                raise SourceHistoryConflict("Source history is not installed in this catalog.")
            return None
        if not proposed:
            if source_job_id is not None:
                _pending(conn, source_job_id, root_id, root_name, [])
            return None
        if not compute_hashes or not root_id or not root_name:
            raise SourceHistoryConflict("Source history requires a resolved root and compute_hashes=true.")
        if len(rows) > 1000:
            raise SourceHistoryConflict("Limit a source inventory to 1,000 files.")
        if any(type(r.get("size_bytes")) is not int or r["size_bytes"] < 0 for r in rows):
            raise SourceHistoryConflict("Source history requires verified file sizes.")
        reconciliation = None
        if source_job_id is not None:
            candidates = [(r["relative_path"], r.get("_registration_sha256"), r["size_bytes"]) for r in proposed]
            reconciliation = _pending(conn, source_job_id, root_id, root_name, candidates)

        _reject_pending_targets(conn, root_id, root_name, [r["relative_path"] for r in proposed],
                                reconciliation=reconciliation, check_deadline=check_deadline)
        if reconciliation is not None:
            return reconciliation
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
        return SourceRegistration(job_id, root_id, root_name, tuple(bindings),
                                  _digest([asdict(item) for item in items]), tuple(items), tuple(companions))


def apply_registration(conn, plan: SourceRegistration, root_name: str, rows, identities, *, check_deadline=None) -> int:
    """Called after guarded allocation, before final filesystem checks and commit."""
    if not conn.in_transaction or plan.root_name != root_name or not _installed(conn, writing=True):
        raise SourceHistoryConflict("Source history is unavailable in this registration transaction.")
    expected = {path: (key, sha, size) for path, key, sha, size in plan.bindings}
    if len(expected) != len(plan.bindings) or len(expected) != len(rows) or len(rows) != len(identities):
        raise SourceHistoryConflict("Registration membership changed after source review.")
    before = conn.total_changes
    try:
        reconciliation = None
        if not plan.capture_items:
            candidates = [(path, sha, size) for path, _, sha, size in plan.bindings]
            reconciliation = _pending(conn, plan.job_id, plan.root_id, root_name, candidates)
            if reconciliation != plan:
                raise SourceHistoryConflict("The reviewed source inventory changed before registration.")
        _reject_pending_targets(conn, plan.root_id, root_name, expected,
                                reconciliation=reconciliation, check_deadline=check_deadline)
        if plan.capture_items:
            if conn.execute("SELECT 1 FROM source_inventories WHERE job_id=?", (plan.job_id,)).fetchone():
                raise SourceHistoryConflict("Source inventory changed after preview.")
            history.capture(conn, plan.job_id, list(plan.capture_items),
                            root_names={plan.root_id: root_name})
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
