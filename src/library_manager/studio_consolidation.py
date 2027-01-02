"""Prepare a reviewed Process Person selection for the existing fixture mover.

Only UUID-backed files enter the mover. Registration runs in each original
folder before a second, independent approval of the exact move manifest.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from library_manager import studio_move_v2 as v2
from library_manager.file_location import open_verified_root_relative
from library_manager.ingestion_registration import (
    ControlledFileRegistrationService, REGISTRATION_CONFIRMATION_TOKEN,
)
from library_manager.managed_file_move import _digest, _open_readonly, _sha256_verified
from library_manager.source_history import (
    LEGACY_POLICY, capture, inventory_evidence, read_inventory_evidence, verify_registered_content,
)
from library_manager.source_registration import _installed, registration_job_id
from library_manager.studio_file_operations import (
    _regular, _writer_lease, fixture_context,
)
from library_manager.studio_managed_move import detect_move_sidecars
from library_manager.studio_person_preview import PersonPreview
from library_manager.studio_scan_jobs import catalog_state

ACKNOWLEDGEMENT = REGISTRATION_CONFIRMATION_TOKEN


def _review(context, worker, result):
    summary = result["summary"]
    if (worker.config != context.config or not worker.plan.destination or not summary["complete"]
            or summary["missing"] or summary["counts"].get("blocked")):
        raise ValueError("A complete consolidation preview without missing or blocked files is required.")
    state = catalog_state(context.db)
    if state["checkpoint_version"] != 2 or state["active_operations"] != 0:
        raise ValueError("An idle checkpoint-v2 fixture is required.")
    with context.db.read_snapshot() as conn:
        if not _installed(conn):
            raise ValueError("This catalog lacks source history.")
    inventory = worker.source_inventory()
    entries = []
    for raw, public, item in zip(worker.rows, result["results"], inventory, strict=True):
        kind = public["classification"]
        if (raw["classification"] == "new") != (kind == "eligible"):
            raise ValueError("Resolve excluded registration candidates before preparing this selection.")
        if kind != "deferred":
            path = Path(raw["path"])
            _regular(path)
            if detect_move_sidecars(path):
                raise ValueError("Review associated sidecars before preparing a move.")
        entries.append((kind, asdict(item), raw["_filesystem_evidence"]))
    moving = sum(kind != "deferred" for kind, *_ in entries)
    if not moving:
        raise ValueError("No files are ready to move.")
    digest = _digest({"policy": "fixture.consolidation.v1", "selection": asdict(worker.plan),
                      "entries": entries, "catalog": state, "config": context.config_sha256,
                      "registrations": [digest for _, digest in worker.registration_previews.values()],
                      "marker": context.marker_evidence, "new_destination": summary["create_folder"]})
    return {"digest": digest, "review_id": worker.review_id, "moves": moving,
            "register": summary["counts"].get("eligible", 0),
            "held": len(entries) - moving}


def preview_worker(worker):
    def run(db, cancelled, progress):
        if worker.profile == "fixture" and worker.plan.destination:
            worker.review_id = str(uuid4())
        result = worker.run(db, cancelled, progress)
        if worker.profile == "fixture" and worker.plan.destination:
            try:
                context = fixture_context("fixture")
                result["summary"]["consolidation"] = _review(context, worker, result)
            except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                result["summary"]["preparation_issue"] = str(exc)
        return result
    return run


def _check_context(context):
    fresh = fixture_context("fixture")
    if (fresh.database_file_identity != context.database_file_identity
            or fresh.config_sha256 != context.config_sha256 or fresh.marker_evidence != context.marker_evidence
            or fresh.catalog_identity != context.catalog_identity):
        raise ValueError("The reviewed fixture changed.")


@contextmanager
def _backup(context):
    deadline = time.monotonic() + 900
    engine = v2.backup_engine(context.config)
    directory = context.root / "studio_move_backups"
    engine.validate_destination(context.database, directory, deadline=deadline)
    with closing(_open_readonly(context.database)) as watcher:
        version = watcher.execute("PRAGMA data_version").fetchone()[0]
        facts = v2._snapshot(watcher, deadline)
        if v2._active(watcher):
            raise ValueError("Finish guarded recovery before preparing consolidation.")
        backup = v2.verified_fixture_backup(engine, context.database, directory, watcher, facts, deadline)

        def check_freshness():
            if watcher.execute("PRAGMA data_version").fetchone()[0] != version:
                raise ValueError("Fixture changed during backup. Refresh the preview.")

        check_freshness()
        yield backup["name"], check_freshness


def _register(context, worker, scope, rows, *, prior_commit, check_backup):
    service = ControlledFileRegistrationService(context.db, context.config)
    request, reviewed_digest = worker.registration_previews[scope]
    observed = []
    review = service.register(request, preview_rows=observed)

    def evidence(data):
        return [(r["relative_path"], r["classification"], r.get("_registration_sha256"),
                 r.get("existing_file_id"), r.get("_filesystem_evidence")) for r in data]

    # Earlier scope commits advance the generation. Rebuild the digest only
    # against the same literal membership, classifications and file evidence.
    if not prior_commit and review["registration_preview_digest"] != reviewed_digest:
        raise ValueError("The registration descriptor changed. Preview again.")
    expected = sum(row["classification"] == "new" for row in rows)
    if (review["status"] != "ok" or review["blocked_reasons"] or review["proposed_insert_count"] != expected
            or review.get("source_history", {}).get("planned_links") != expected
            or evidence(observed) != evidence(rows)):
        raise ValueError("Registration evidence changed. Refresh the source preview.")
    applied = service.register(
        replace(request, apply=True, confirmation_token=ACKNOWLEDGEMENT,
                preview_digest=review["registration_preview_digest"]),
        writer_precondition=check_backup,
    )
    if (applied["status"] != "ok" or applied.get("commit_status") != "committed"
            or applied.get("source_history", {}).get("committed_links") != expected):
        raise RuntimeError("Registration did not verify. Inspect the catalog and refresh the source preview.")
    return {pair["file_id"]: pair["asset_id"] for pair in applied["inserted_id_pairs"]}


def _require_capture_ready(context, conn, *, writing=False):
    if (not _installed(conn, writing=writing) or v2._active(conn)
            or v2.v2_guards(conn)["database_identity"] != context.catalog_identity):
        raise ValueError("The fixture is no longer ready for source capture.")


def _capture_registered(context, items, root_names, job_id, *, check_backup):
    """Registration is a no-op for an already indexed folder. Preserve that group too."""
    _check_context(context)
    with closing(sqlite3.connect(context.database.as_uri() + "?mode=rw", uri=True)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        if check_backup is not None:
            check_backup()
        _require_capture_ready(context, conn, writing=True)
        for item in items:
            if item.file_id is not None:
                with open_verified_root_relative(
                    context.roots[item.root_id], item.relative_path,
                    file_id=item.file_id, database_root_name=root_names[item.root_id],
                ) as verified:
                    if ((verified.size_bytes, verified.mtime_ns) != (item.size_bytes, item.mtime_ns)
                            or _sha256_verified(verified) != item.sha256):
                        raise ValueError("The source changed before capture. Refresh the preview.")
        capture(conn, job_id, items, root_names=root_names)


def _verify_inventories(conn, manifest, inventories):
    if not inventories or not _installed(conn):
        raise ValueError("Source inventory cannot be verified. Refresh the preview.")
    links, verified = [], []
    for evidence in inventories:
        observed = read_inventory_evidence(conn, evidence)
        if observed is None:
            raise ValueError("Source inventory is missing. Refresh the preview.")
        records, job_links = observed
        verified.append(dict(evidence, records=records))
        links.extend(job_links)
    expected = [(fid, item["asset_id"], item["root_id"], item["relative_path"], item["sha256"])
                for fid, item in manifest.items()]
    if sorted(links) != sorted(expected):
        raise ValueError("Source inventory does not cover the reviewed moves. Refresh the preview.")
    return verified


def verify_inventories(context, manifest, inventories):
    """Recheck the approved historical observations, even after files have moved."""
    # Older source-only plans can prove full coverage using their single seal.
    if isinstance(inventories, dict):
        inventories = [inventories]
    with context.db.read_snapshot() as conn:
        _verify_inventories(conn, manifest, inventories)


def _prepare_catalog(context, worker, inventory, names, expected):
    """Return early only for an exact, read-only repeat. All writers follow a verified backup."""
    registrations, recorded = [], []
    for scope in worker.plan.sources:
        source = context.roots[scope.root_id] / scope.folder
        group = [(row, item) for row, item in zip(worker.rows, inventory, strict=True)
                 if row["root_id"] == scope.root_id and row["source"] == source]
        items = [replace(item, target_root_id=None, target_relative_path=None) for _, item in group]
        if any(row["classification"] == "new" for row, _ in group):
            registrations.append((scope, [row for row, _ in group], items))
        else:
            recorded.extend(items)

    evidence = None
    if recorded:
        job_id = "person-" + _digest([names, [asdict(item) for item in recorded]])
        evidence = inventory_evidence(job_id, recorded, names)
        with context.db.read_snapshot() as conn:
            verify_registered_content(conn, recorded)
    if not registrations:
        if expected or len(recorded) != len(inventory) or not evidence:
            raise ValueError("Incomplete source membership. Refresh the preview.")
        with context.db.read_snapshot() as conn:
            _require_capture_ready(context, conn)
            stored = conn.execute("SELECT policy FROM source_inventories WHERE job_id=?", (job_id,)).fetchone()
            if stored and stored[0] == LEGACY_POLICY:
                evidence = inventory_evidence(job_id, recorded, names, policy=LEGACY_POLICY)
            unchanged = read_inventory_evidence(conn, evidence)
        if unchanged:
            worker.source_inventory()  # Recheck catalog and paths after proving membership.
            return None, {}, [], [dict(evidence, records=unchanged[0])]

    added, registration_jobs = {}, []
    with _backup(context) as (backup, check_backup):
        worker.source_inventory()  # Revalidate all observed paths after backup.
        for scope, rows, items in registrations:
            _check_context(context)
            allocated = _register(context, worker, scope, rows, prior_commit=bool(added), check_backup=check_backup)
            # The backup covers preparation's starting state. Our first commit
            # advances data_version, so later scopes use their existing guards.
            check_backup = None
            added.update(allocated)
            request, _ = worker.registration_previews[scope]
            registration_jobs.append((registration_job_id(request.operation_id), scope.root_id, items, allocated))
        if len(added) != expected:
            raise RuntimeError("Not all reviewed registrations were verified. Refresh the preview.")
        if evidence:
            for path in worker.observed:
                worker._verify(path)
            _capture_registered(context, recorded, names, evidence["job_id"], check_backup=check_backup)
    return backup, added, registration_jobs, [evidence] if evidence else []


def prepare(context, registry, plan, approved):
    with _writer_lease(context):
        _check_context(context)
        worker = PersonPreview(plan, context.config, "fixture")
        worker.review_id = approved["review_id"]
        result = worker.run(context.db, lambda: False, lambda _: None)
        if _review(context, worker, result) != approved:
            raise ValueError("The selected files or destination changed. Preview again.")
        inventory = worker.source_inventory()
        names = {root.root_id: worker.resolver.resolve(root.root_id, require_database=True,
                 require_enabled=True).database_root_name for root in plan.sources}
        backup, added, registration_jobs, inventories = _prepare_catalog(
            context, worker, inventory, names, approved["register"])
        manifest, bindings = {}, {}
        with context.db.read_snapshot() as conn:
            for public, item in zip(result["results"], inventory, strict=True):
                if public["classification"] == "deferred":
                    continue
                row = conn.execute(
                    "SELECT f.file_id,a.asset_id FROM files f JOIN asset_identities a ON a.file_id=f.file_id "
                    "WHERE f.root_name=? AND f.relative_path=?", (names[item.root_id], item.relative_path)
                ).fetchall()
                if len(row) != 1:
                    raise ValueError("Source location is no longer unique.")
                fid, uid = row[0]
                if ((item.asset_id and (item.file_id, item.asset_id) != (fid, uid))
                        or (not item.asset_id and added.get(fid) != uid)):
                    raise ValueError("Source UUID verification failed.")
                manifest[str(fid)] = dict(root_id=item.root_id, relative_path=item.relative_path,
                                          asset_id=uid, sha256=item.sha256, destination=item.target_relative_path)
                if not item.asset_id:
                    bindings[item.root_id, item.relative_path] = (fid, uid)
            for job_id, root_id, items, allocated in registration_jobs:
                scoped = {(item.root_id, item.relative_path): bindings[item.root_id, item.relative_path]
                          for item in items if (item.root_id, item.relative_path) in bindings}
                if dict(scoped.values()) != allocated:
                    raise ValueError("Source inventory registration identities changed. Refresh the preview.")
                inventories.append(inventory_evidence(job_id, items, {root_id: names[root_id]}, bindings=scoped))
            inventories = _verify_inventories(conn, manifest, inventories)
        if len(manifest) != approved["moves"]:
            raise ValueError("Reviewed move membership changed.")
        _check_context(context)
        operation = registry.preview(context, dict(
            action="move", file_ids=[int(fid) for fid in manifest], destination_root_id=plan.destination.root_id,
            folder=plan.destination.folder, rename_mode="keep", create_folders=True, person_manifest=manifest,
            person_history=inventories,
        ))
        if operation["status"] != "ready":
            raise RuntimeError("Registration finished. No files moved. Review move conflicts and preview again.")
        return {"operation_id": operation["operation_id"], "registered": len(added),
                "planned_moves": len(manifest), "backup": backup, "fixture_only": True}
