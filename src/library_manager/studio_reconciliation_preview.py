"""Fresh, read-only reconciliation review and v2-compatible manifest proposal.

This is a Studio review digest. The separate guarded adapter must generate
its own deployment preview, obtain approval and revalidate under its lock.
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
import stat
import time
from typing import Any

from library_manager.asset_identity import validate_asset_id
from library_manager.asset_reconciliation import (
    AssetLocationReconciliationService, AssetReconciliationRequest, LocationSpec,
)
from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.managed_file_move import (
    ManagedFileMoveExecutor, _physical_namespace_bindings, _safe_root,
)
from library_manager.path_identity import (
    canonical_absolute_path_key, canonicalize_relative_path, join_root_relative, path_is_equal_or_beneath,
)
from library_manager.root_resolution import LibraryRootResolver
from library_manager.studio_library_scan import read_embedded_uuid
from library_manager.studio_scan_jobs import ScanJob, catalog_state

LOGGER = logging.getLogger(__name__)
CANDIDATES = frozenset({"potentially_moved", "potentially_renamed"})


def _claim(db: ReadOnlySQLite, file_id: int) -> dict[str, Any]:
    rows = db.fetch_all(
        "SELECT f.file_id,f.path,f.root_name,f.relative_path,f.size_bytes,f.mtime_ns,"
        "ai.asset_id,h.content_hash,h.status,h.size_bytes AS hash_size,h.source_mtime_ns "
        "FROM files f JOIN asset_identities ai ON ai.file_id=f.file_id "
        "JOIN asset_hashes h ON h.file_id=f.file_id AND h.hash_algorithm='sha256' WHERE f.file_id=?",
        (file_id,),
    )
    if len(rows) != 1:
        raise ValueError("A unique authoritative identity and current exact hash are required.")
    row = dict(rows[0])
    validate_asset_id(row["asset_id"])
    sha = row["content_hash"]
    if (not isinstance(sha, str) or len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha)
            or row["status"] != "ok" or row["hash_size"] != row["size_bytes"]
            or row["source_mtime_ns"] != row["mtime_ns"]):
        raise ValueError("The authoritative exact hash is missing, stale or invalid.")
    owners = db.fetch_all(
        "SELECT file_id FROM asset_hashes WHERE hash_algorithm='sha256' AND content_hash=? AND status='ok'",
        (sha,),
    )
    if [owner["file_id"] for owner in owners] != [file_id]:
        raise ValueError("The stored SHA-256 has multiple or conflicting registered owners.")
    return row


def _result(status: str, *, accepted: list | None = None, blocked: list | None = None,
            manifest: dict | None = None, digest: str | None = None) -> dict[str, Any]:
    return {
        "status": status, "accepted": accepted or [], "blocked": blocked or [],
        "manifest": manifest, "preview_digest": digest,
        "digest_kind": "studio_location_review.v1", "read_only": True, "apply_enabled": False,
        "database_written": False, "media_written": False,
        "message": "A separate guarded v2 deployment preview and explicit approval are required.",
    }


def _fresh_candidate(db: ReadOnlySQLite, config: AppConfig, row: dict[str, Any],
                     service: AssetLocationReconciliationService) -> tuple[dict, dict, dict]:
    if row["classification"] not in CANDIDATES or not row.get("file_id"):
        raise ValueError("Only a unique moved or renamed candidate can be reviewed for location repair.")
    file_id = int(row["file_id"])
    evidence = row["evidence"]
    claim = _claim(db, file_id)
    asset_id = claim["asset_id"]
    digest = claim["content_hash"]
    if (evidence.get("asset_id") != asset_id
            or evidence.get("database_sha256") != digest
            or evidence.get("old_stored_path") != claim["path"]
            or evidence.get("source_root_name") != claim["root_name"]):
        raise ValueError("Authoritative identity, old location or stored SHA-256 changed since scanning.")
    root_id = row["root_id"]
    if row.get("old_root_id") != root_id:
        raise ValueError("Cross-root repair needs a separately reviewed guarded workflow.")
    old = canonicalize_relative_path(row["old_relative_path"]).canonical_path
    new = canonicalize_relative_path(row["relative_path"]).canonical_path
    root = LibraryRootResolver(db, config).resolve(root_id, require_database=True, require_enabled=True)
    if root.database_root_name != claim["root_name"] or claim["relative_path"] != old:
        raise ValueError("The old registered location no longer matches the scan.")
    safe_root, _ = _safe_root(root.filesystem_root)
    old_path = join_root_relative(safe_root, old)
    path = join_root_relative(safe_root, new)
    if canonical_absolute_path_key(old_path) == canonical_absolute_path_key(path):
        raise ValueError("The old and proposed paths identify the same location.")
    if len(str(old_path).encode("utf-16-le")) // 2 >= 260:
        raise ValueError("The old path is too long to prove absent with the guarded Windows workflow.")
    facts = service.preview(AssetReconciliationRequest(
        file_id=file_id, asset_id=asset_id,
        source=LocationSpec(root_id=root_id, relative_path=old),
        destination=LocationSpec(root_id=root_id, relative_path=new, observed_asset_id=asset_id),
        verify_sha256=True,
    ))
    source = facts.get("source") or {}
    destination = facts.get("destination") or {}
    if (facts["status"] == "blocked" or source.get("status") != "missing"
            or destination.get("status") != "regular_file" or facts["destination_occupants"]
            or destination.get("sha256") != digest or not destination.get("sha256_computed")
            or facts["possible_match_count"] != 1
            or facts["possible_matches"][0]["file_id"] != file_id
            or (facts.get("identity") or {}).get("asset_id") != asset_id):
        raise ValueError("Fresh identity, exact content, absent-source or destination-ownership proof failed.")
    expected_stat = (destination["device"], destination["inode"], destination["size_bytes"],
                     destination["mtime_ns"], destination["ctime_ns"])
    if (destination["size_bytes"] != evidence.get("size_bytes")
            or destination["mtime_ns"] != evidence.get("mtime_ns")
            or destination["size_bytes"] != claim["size_bytes"]
            or destination["mtime_ns"] != claim["mtime_ns"]):
        raise ValueError("Destination size or modification time changed or disagrees with the stored hash.")
    observation = read_embedded_uuid(path)
    if observation.get("status") != "present" or observation.get("asset_id") != asset_id:
        raise ValueError("A fresh, consistent embedded file UUID is required by the v2 repair adapter.")
    details = path.lstat()
    observed_stat = (details.st_dev, details.st_ino, details.st_size, details.st_mtime_ns, details.st_ctime_ns)
    if (observed_stat != expected_stat or not stat.S_ISREG(details.st_mode)
            or details.st_nlink != 1 or int(getattr(details, "st_file_attributes", 0)) & 0x400):
        raise ValueError("The destination's physical file identity changed or is unsafe.")
    if service._resolve_and_inspect_location(LocationSpec(root_id=root_id, relative_path=old),
                                             verify_sha256=False)["status"] != "missing":
        raise ValueError("The old file reappeared or its absence is no longer proven.")
    manifest = {
        "file_id": file_id, "asset_id": asset_id, "source_root_name": claim["root_name"],
        "source_relative_path": old, "stored_path": claim["path"], "destination_root_id": root_id,
        "destination_relative_path": new, "sha256": digest, "size_bytes": details.st_size,
        "mtime_ns": details.st_mtime_ns,
    }
    move = {
        "file_id": file_id,
        "destination": {
            "filesystem_root": str(safe_root), "absolute_path": str(path), "relative_path": new,
            "database_root_name": claim["root_name"],
            "relative_identity": canonicalize_relative_path(new).identity_key,
        },
    }
    return manifest, move, claim


def preview_reconciliation(job: ScanJob, rows: list[dict[str, Any]], config: AppConfig) -> dict[str, Any]:
    """Recheck fresh catalog and media proofs, then produce the exact manifest shape."""
    db = ReadOnlySQLite(job.db_path, query_timeout_ms=120_000, operation_deadline=time.monotonic() + 180)
    accepted, blocked, repairs, moves, claims = [], [], [], [], []
    try:
        current = catalog_state(db)
        if job.config != config or current != job.catalog:
            raise ValueError("The configuration or catalog location generation changed. Run a new scan.")
        if (current["checkpoint_version"] != 2 or current["generation"] is None
                or current["active_operations"] != 0):
            raise ValueError("A ready v2 location namespace with no active guarded operations is required.")
        service = AssetLocationReconciliationService(db, config, lookup_only=True)
        file_ids, uuids, hashes, destinations = set(), set(), set(), set()
        for row in rows:
            try:
                manifest, move, claim = _fresh_candidate(db, config, row, service)
                fid, uid, digest = manifest["file_id"], manifest["asset_id"], manifest["sha256"]
                destination = canonical_absolute_path_key(move["destination"]["absolute_path"])
                if fid in file_ids or uid in uuids or digest in hashes or destination in destinations:
                    raise ValueError("Multiple selected rows claim the same identity, hash or destination.")
                repairs.append(manifest)
                moves.append(move)
                claims.append(claim)
                file_ids.add(fid)
                uuids.add(uid)
                hashes.add(digest)
                destinations.add(destination)
                accepted.append({"index": row["index"], "file_id": fid, "repair": manifest})
            except (ValueError, OSError, RuntimeError) as exc:
                blocked.append({"index": row["index"], "reason": str(exc)})
        if blocked:
            return _result("blocked", accepted=accepted, blocked=blocked)
        # Reuse the moved-file physical namespace and collision guards; these
        # include other configured roots that alias the same destination.
        for configured in config.library_roots:
            if any(path_is_equal_or_beneath(move["destination"]["absolute_path"], configured.path)
                   for move in moves):
                _safe_root(configured.path)
        requests = list(_physical_namespace_bindings(db.db_path, config, moves, prepared_file_ids=set()))
        requests.extend((claim["file_id"], claim["root_name"],
                         canonicalize_relative_path(claim["relative_path"]).identity_key) for claim in claims)
        with db.read_snapshot() as conn:
            if ManagedFileMoveExecutor._destination_conflicts(conn, requests):
                raise ValueError("A proposed location collides with an authoritative database path.")
        for move, claim in zip(moves, claims):
            if db.fetch_one("SELECT file_id FROM files WHERE path=?", (move["destination"]["absolute_path"],)):
                raise ValueError("A proposed absolute compatibility path is already registered.")
            if _claim(db, claim["file_id"]) != claim:
                raise ValueError("Authoritative location or hash evidence changed during preview.")
        if catalog_state(db) != current:
            raise ValueError("The catalog location generation changed while previewing.")
        manifest = {"repairs": sorted(repairs, key=lambda repair: repair["file_id"])}
        payload = {"version": "studio_location_review.v1", "catalog": current, "manifest": manifest}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return _result("ready", accepted=accepted, manifest=manifest, digest=digest)
    except (ValueError, OSError, RuntimeError) as exc:
        return _result("blocked", blocked=[{"reason": str(exc)}])
    except Exception:
        LOGGER.exception("Studio reconciliation preview failed")
        return _result("blocked", blocked=[{"reason": "Fresh reconciliation evidence could not be verified."}])
