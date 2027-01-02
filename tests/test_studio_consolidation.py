"""Exercise marked v2 Process Person preparation and real managed move recovery."""
from base64 import urlsafe_b64encode
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from library_manager import studio_consolidation as consolidation, studio_move_v2
from library_manager.api.app import create_app
from library_manager.api import studio_file_operations as files, studio_person_preview as previews
from library_manager.config import load_config
from library_manager.managed_file_move import MOVE_ACKNOWLEDGEMENT, _digest
from library_manager.source_history import read_inventory_evidence
from library_manager.studio_consolidation import ACKNOWLEDGEMENT
from library_manager.studio_file_operations import FixtureOperationRegistry
from library_manager.studio_managed_move import StudioManagedMoveExecutor
from library_manager.studio_scan_jobs import ScanJobRegistry
from tests.studio_fixture_paths import STUDIO_TEMP_ROOT
from tools.create_studio_person_fixture import create_person_fixture


class ConsolidationTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(dir=STUDIO_TEMP_ROOT))
        self.root = Path(temp) / "sample"
        config = create_person_fixture(self.root)
        self.db = load_config(config).database.fixture_path
        self.source = self.root / "synthetic_media" / "set_1"
        self.destination = self.root / "destination_media" / "people" / "example"
        self.enterContext(patch.dict(os.environ, {
            "LIBRARY_MANAGER_CONFIG": str(config), "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
            "STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS": "1", "STUDIO_FIXTURE_OPERATIONS_ROOT": str(self.root),
        }))
        self.enterContext(patch.object(files, "operations", FixtureOperationRegistry()))
        self.enterContext(patch.object(previews, "jobs", ScanJobRegistry()))
        self.enterContext(patch("library_manager.studio_person_preview._metadata_read",
                                lambda paths: {p: {"status": "absent"} for p in paths}))
        self.client = self.enterContext(TestClient(create_app(studio_fixture=True)))
        self.selection = {"label": "Sample", "in_place": False, "recursive": True,
                          "sources": [{"root_id": "demo", "folder": "set_1"}],
                          "destination": {"root_id": "demo_destination", "folder": "people/example"}}

    def api(self, path, body=None, code=200, profile="fixture"):
        r = self.client.request("GET" if body is None else "POST", "/studio/"+path,
                                params={"profile": profile}, json=body)
        self.assertEqual(r.status_code, code, r.text)
        return r.json()["data"] if code == 200 else r.json()

    def wait(self, path):
        deadline = time.monotonic() + 50
        while time.monotonic() < deadline:
            state = self.api(path)
            if state["status"] not in {"queued", "running"}:
                return state
            time.sleep(.04)
        self.fail("Timed out waiting for Studio")

    def preview(self):
        scan = self.api("person-previews", self.selection)
        path = "person-previews/" + scan["scan_id"]
        job = self.wait(path)
        self.assertEqual(job["status"], "complete", job)
        if "consolidation" not in job["summary"]:
            blocked = [item for item in self.api(path + "/results")["items"]
                       if item["classification"] == "blocked"]
            self.fail(f"Consolidation unavailable. Job: {job!r}. Blocked items: {blocked!r}")
        review = job["summary"]["consolidation"]
        return path + "/prepare", {"selection": self.selection, "preview_digest": review["digest"],
                                    "acknowledgement": ACKNOWLEDGEMENT}

    def rows(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return {r[0]: r[1:] for r in conn.execute(
                "SELECT file_id,asset_id,root_name,relative_path FROM files JOIN asset_identities USING(file_id)")}

    def backups(self):
        return set((self.root / "studio_move_backups").glob("*.sqlite"))

    def history(self, database=None):
        with closing(sqlite3.connect((database or self.db).as_uri() + "?mode=ro", uri=True)) as conn:
            return tuple(conn.execute(query).fetchall() for query in (
                "SELECT * FROM source_inventories ORDER BY job_id",
                "SELECT * FROM source_items ORDER BY id",
                "SELECT * FROM source_links ORDER BY item_id",
            ))

    def test_preview_reports_fixture_context_block(self):
        with patch.dict(os.environ, {"STUDIO_FIXTURE_OPERATIONS_ROOT": ""}):
            scan = self.api("person-previews", self.selection)
            job = self.wait("person-previews/" + scan["scan_id"])
        self.assertEqual(job["status"], "complete", job)
        self.assertNotIn("consolidation", job["summary"])
        self.assertEqual(job["summary"]["preparation_issue"],
                         "Fixture file operations blocked: Missing fixture sandbox.")

    def test_source_only_capture_then_read_only_restart(self):
        self.selection["sources"][0]["folder"] = "setX1"
        original, files_before = self.history(), self.rows()
        first = self.api(*self.preview())
        self.assertEqual(first["registered"], 0)
        backup = self.root / "studio_move_backups" / first["backup"]
        self.assertEqual(self.backups(), {backup})
        self.assertEqual(self.history(backup), original)
        recorded = self.history()
        self.assertEqual([len(a) - len(b) for a, b in zip(recorded, original)], [1, 6, 6])
        with (patch.object(files, "operations", FixtureOperationRegistry()),
              patch.object(previews, "jobs", ScanJobRegistry()),
              patch.object(consolidation, "_backup", side_effect=AssertionError("unexpected backup")),
              patch.object(consolidation, "_capture_registered", side_effect=AssertionError("unexpected capture")),
              patch.object(consolidation, "_register", side_effect=AssertionError("unexpected registration")),
              closing(sqlite3.connect(self.db)) as watcher):
            version = watcher.execute("PRAGMA data_version").fetchone()
            retry = self.api(*self.preview())
            self.assertEqual(watcher.execute("PRAGMA data_version").fetchone(), version)
        self.assertIsNone(retry["backup"])
        self.assertEqual(retry["planned_moves"], 6)
        self.assertNotEqual(first["operation_id"], retry["operation_id"])
        self.assertEqual(self.backups(), {backup})
        self.assertEqual(self.history(), recorded)
        self.assertEqual(self.rows(), files_before)
        self.assertFalse(list(self.destination.iterdir()))

    def test_source_only_capture_requires_catalog_hash(self):
        self.selection["sources"][0]["folder"] = "setX1"
        with closing(sqlite3.connect(self.db)) as conn:
            fid, path = conn.execute("SELECT file_id,path FROM files WHERE parent_folder='setX1' "
                                     "ORDER BY file_id LIMIT 1").fetchone()
        source = Path(path)
        stamp = source.stat()
        current = source.read_bytes()
        source.write_bytes(current[:-1] + bytes([current[-1] ^ 1]))
        os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual((source.stat().st_size, source.stat().st_mtime_ns),
                         (stamp.st_size, stamp.st_mtime_ns))
        for evidence in ("conflicting", "missing"):
            with self.subTest(evidence=evidence), closing(sqlite3.connect(self.db)) as conn:
                if evidence == "missing":
                    source.write_bytes(current)
                    os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                    conn.execute("DELETE FROM asset_hashes WHERE file_id=?", (fid,))
                    conn.commit()
                before = tuple(conn.iterdump())
                rejected = self.api(*self.preview(), code=422)
                self.assertIn("authoritative", rejected["detail"])
                self.assertEqual(tuple(conn.iterdump()), before)
                self.assertFalse(self.backups())

    def test_source_only_capture_rehashes_before_linking(self):
        self.selection["sources"][0]["folder"] = "setX1"
        before = self.history()
        prepare = self.preview()
        capture = consolidation._capture_registered

        def replace_before_capture(context, items, root_names, job_id, *, check_backup):
            item = items[0]
            path = context.roots[item.root_id] / item.relative_path
            stamp = path.stat()
            data = path.read_bytes()
            path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            return capture(context, items, root_names, job_id, check_backup=check_backup)

        with patch.object(consolidation, "_capture_registered", side_effect=replace_before_capture):
            rejected = self.api(*prepare, code=422)
        self.assertIn("source changed before capture", rejected["detail"])
        self.assertEqual(self.history(), before)
        backup, = self.backups()
        self.assertEqual(self.history(backup), before)

    def test_retry_move_uses_current_backup_and_recovers_only_with_its_receipt(self):
        first = self.api(*self.preview())
        self.assertEqual(first["registered"], 1)
        registered = self.rows()
        initial_history = self.history()
        # Registration linked its own inventory. The first person-only job is still a write.
        second = self.api(*self.preview())
        self.assertEqual(second["registered"], 0)
        self.assertEqual(self.history(self.root / "studio_move_backups" / second["backup"]), initial_history)
        recorded = self.history()
        self.assertEqual(len(recorded[2]), len(initial_history[2]) + 7)
        retry = self.api(*self.preview())
        self.assertIsNone(retry["backup"])
        self.assertEqual(self.history(), recorded)
        previous = self.backups()
        self.assertEqual(len(previous), 2)
        op = "file-operations/" + retry["operation_id"]
        approval = {"acknowledgement": MOVE_ACKNOWLEDGEMENT, "preview_digest": self.api(op)["preview_digest"]}
        # An unrelated commit does not advance the file location generation.
        with closing(sqlite3.connect(self.db)) as conn, conn:
            generation = conn.execute("SELECT generation FROM file_location_namespace_state").fetchone()[0]
            conn.execute("UPDATE image_embeddings SET status='intervening' WHERE file_id=5")
        with patch.object(StudioManagedMoveExecutor, "_perform_physical_rename", side_effect=OSError("pause")):
            self.api(op+"/apply", approval)
            paused = self.wait(op)
        self.assertEqual(paused["status"], "paused", paused)
        self.assertTrue(paused["recovery_required"])
        backup, = self.backups() - previous
        self.assertEqual(self.history(backup), recorded)
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("SELECT status FROM image_embeddings WHERE file_id=5").fetchone()[0],
                             "intervening")
        with closing(sqlite3.connect(self.db)) as conn:
            receipt = json.loads(conn.execute("SELECT provenance FROM guarded_operations WHERE operation_id=?",
                                              (retry["operation_id"],)).fetchone()[0])
        data = backup.read_bytes()
        plan = self.saved_plan(retry["operation_id"])
        request = plan["request"]
        inventory_sha = _digest({"manifest": request["person_manifest"], "seals": request["person_history"]})
        inventory_digest = urlsafe_b64encode(bytes.fromhex(inventory_sha)).decode().rstrip("=")
        proof = _digest({"plan_sha256": _digest(plan), "inventory_sha256": inventory_digest})
        self.assertEqual(receipt, {"backup_name": backup.name, "sha256": hashlib.sha256(data).hexdigest(),
                                   "generation": generation, "kind": "person",
                                   "proof": urlsafe_b64encode(bytes.fromhex(proof)).decode().rstrip("=")})
        backup.write_bytes(data + b"damaged")
        with patch.object(files, "operations", FixtureOperationRegistry()):
            self.api(op+"/resume", approval)
            refused = self.wait(op)
            self.assertEqual((refused["status"], refused["message"]), ("paused", "recovery_backup_unverified"))
            self.assertEqual(self.rows(), registered)
            backup.write_bytes(data)
            self.api(op+"/resume", approval)
            done = self.wait(op)
        self.assertEqual(done["status"], "complete", done)
        self.assertFalse(done["recovery_required"])
        self.assertFalse(done["engine_result"]["backup_created"])
        self.assertEqual(self.backups(), previous | {backup})
        self.assertEqual(self.history(), recorded)
        self.assertEqual({i: r[0] for i, r in self.rows().items()}, {i: r[0] for i, r in registered.items()})
        self.assertTrue((self.source / "hold.mp4").is_file())
        self.assertTrue((self.destination / "new.jpg").is_file())

    def test_history_drift_without_generation_change_blocks_retry_and_apply(self):
        self.selection["sources"][0]["folder"] = "setX1"
        self.api(*self.preview())
        retry = self.api(*self.preview())
        op = "file-operations/" + retry["operation_id"]
        approval = {"acknowledgement": MOVE_ACKNOWLEDGEMENT, "preview_digest": self.api(op)["preview_digest"]}
        path, body = self.preview()
        # The earlier synthetic import still links these files. It cannot stand in for this job.
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM source_links WHERE item_id=(SELECT min(id) FROM source_items "
                         "WHERE job_id LIKE 'person-%')")
        self.api(path, body, 422)
        self.api(op+"/apply", approval)
        self.assertEqual(self.wait(op)["status"], "blocked")
        self.assertEqual(len(self.backups()), 1)
        self.assertFalse(list(self.destination.iterdir()))

    def test_registration_inventory_requires_deferred_companion(self):
        self.assert_registration_history_blocks_apply(
            "DELETE FROM source_items WHERE job_id LIKE 'registration:%' AND relative_path LIKE '%hold.mp4'"
        )

    def test_registration_inventory_rejects_changed_membership(self):
        self.assert_registration_history_blocks_apply(
            "UPDATE source_items SET relative_path='set_1\\replacement.mp4' "
            "WHERE job_id LIKE 'registration:%' AND relative_path LIKE '%hold.mp4'"
        )

    def test_mixed_inventory_rejects_older_link_as_substitute(self):
        self.selection["sources"].append({"root_id": "demo", "folder": "setX1"})
        self.assert_registration_history_blocks_apply(
            "DELETE FROM source_links WHERE item_id IN (SELECT id FROM source_items "
            "WHERE job_id LIKE 'registration:%' AND relative_path LIKE '%demo_landscape_009.jpg')",
            older_link=True,
        )

    def test_registration_inventory_rejects_link_to_different_file_and_uuid(self):
        self.assert_registration_history_blocks_apply(
            "UPDATE source_links SET (file_id,asset_id)=(SELECT file_id,asset_id FROM asset_identities "
            "WHERE file_id=3) WHERE item_id=(SELECT id FROM source_items WHERE job_id LIKE 'registration:%' "
            "AND relative_path LIKE '%demo_landscape_001.jpg')"
        )

    def test_prepare_rejects_registration_drift_before_creating_move_plan(self):
        register = consolidation._register

        def alter_registered_inventory(*args, **kwargs):
            added = register(*args, **kwargs)
            with closing(sqlite3.connect(self.db)) as conn, conn:
                self.assertEqual(conn.execute("DELETE FROM source_items WHERE job_id LIKE 'registration:%' "
                                              "AND relative_path LIKE '%hold.mp4'").rowcount, 1)
            return added

        with patch.object(consolidation, "_register", side_effect=alter_registered_inventory):
            rejected = self.api(*self.preview(), code=422)
        self.assertIn("Source inventory", rejected["detail"])
        self.assertFalse(self.api("file-operations")["items"])
        self.assertFalse(list(self.destination.iterdir()))

    def assert_registration_history_blocks_apply(self, mutation, *, older_link=False):
        result = self.api(*self.preview())
        self.assertEqual(result["registered"], 1)
        op = "file-operations/" + result["operation_id"]
        saved = self.api(op)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            if older_link:
                self.assertIsNotNone(conn.execute(
                    "SELECT 1 FROM source_items current JOIN source_links cl ON cl.item_id=current.id "
                    "JOIN source_links ol ON ol.file_id=cl.file_id AND ol.asset_id=cl.asset_id "
                    "JOIN source_items older ON older.id=ol.item_id AND older.id<current.id "
                    "WHERE current.job_id LIKE 'registration:%' AND current.relative_path LIKE '%demo_landscape_009.jpg' "
                    "AND (older.root_id,older.relative_path,older.sha256)="
                    "(current.root_id,current.relative_path,current.sha256)"
                ).fetchone())
            self.assertEqual(conn.execute(mutation).rowcount, 1)
        self.api(op + "/apply", {"acknowledgement": MOVE_ACKNOWLEDGEMENT,
                                 "preview_digest": saved["preview_digest"]})
        stopped = self.wait(op)
        self.assertEqual(stopped["status"], "blocked", stopped["message"])
        self.assertIn("Source inventory", stopped["message"])
        self.assertFalse(list(self.destination.iterdir()))

    def saved_plan_path(self, operation_id):
        context = consolidation.fixture_context("fixture")
        return context.control / operation_id / "plan.json"

    def saved_plan(self, operation_id):
        return json.loads(self.saved_plan_path(operation_id).read_bytes())

    def media(self):
        return {path.relative_to(self.root): path.read_bytes()
                for name in ("synthetic_media", "destination_media")
                for path in (self.root / name).rglob("*") if path.is_file()}

    def test_inventory_change_between_studio_validation_and_initialization(self):
        (self.destination / "child").mkdir()
        result = self.api(*self.preview())
        op = "file-operations/" + result["operation_id"]
        approval = {"acknowledgement": MOVE_ACKNOWLEDGEMENT, "preview_digest": self.api(op)["preview_digest"]}
        before, media, backups = self.rows(), self.media(), self.backups()
        inventories, items, links = self.history()
        initialize = studio_move_v2.initialize_v2
        removed = []

        def intervene(*args, **kwargs):
            # A second connection commits before the backup watcher can see the original state.
            with closing(sqlite3.connect(self.db, timeout=0)) as writer, writer:
                removed.extend(writer.execute(
                    "DELETE FROM source_items WHERE job_id LIKE 'registration:%' "
                    "AND relative_path LIKE '%hold.mp4' RETURNING id"
                ).fetchall())
            return initialize(*args, **kwargs)

        with patch.object(studio_move_v2, "initialize_v2", side_effect=intervene) as boundary:
            self.api(op + "/apply", approval)
            stopped = self.wait(op)
        boundary.assert_called_once()
        self.assertEqual(len(removed), 1)
        self.assertEqual((stopped["status"], stopped["message"]), ("blocked", "source_inventory_changed"))
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.media(), media)
        self.assertEqual(self.backups(), backups)
        self.assertEqual(self.history(), (inventories, [row for row in items if row[0] != removed[0][0]], links))
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM guarded_operations WHERE operation_id=?",
                                           (result["operation_id"],)).fetchone())

    def test_initialization_checks_inventory_under_writer_exclusion(self):
        result = self.api(*self.preview())
        op = "file-operations/" + result["operation_id"]
        approval = {"acknowledgement": MOVE_ACKNOWLEDGEMENT, "preview_digest": self.api(op)["preview_digest"]}
        verify = studio_move_v2.ApprovedInventory.verify
        locked = []

        def check(inventory, conn):
            if isinstance(conn, studio_move_v2.v2.GuardedReadConnection) and not locked:
                self.assertTrue(conn.in_transaction)
                with closing(sqlite3.connect(self.db, timeout=0)) as writer:
                    with self.assertRaises(sqlite3.OperationalError) as error:
                        writer.execute("BEGIN IMMEDIATE")
                    self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                locked.append(True)
            return verify(inventory, conn)

        with (patch.object(studio_move_v2.ApprovedInventory, "verify", check),
              patch.object(StudioManagedMoveExecutor, "_perform_physical_rename", side_effect=OSError("pause"))):
            self.api(op + "/apply", approval)
            stopped = self.wait(op)
        self.assertEqual(locked, [True])
        self.assertEqual((stopped["status"], stopped["progress"]["phase"]), ("paused", "prepared"))

    def test_inventory_changes_at_recovery_mapping_boundary(self):
        result = self.api(*self.preview())
        op = "file-operations/" + result["operation_id"]
        approval = {"acknowledgement": MOVE_ACKNOWLEDGEMENT, "preview_digest": self.api(op)["preview_digest"]}
        apply_location = StudioManagedMoveExecutor._apply_database_location

        def pause_after_first_mapping(engine, conn, operation_id, batch, move, **kwargs):
            if batch == 2:
                raise OSError("Pause before the second physical move")
            return apply_location(engine, conn, operation_id, batch, move, **kwargs)

        with patch.object(StudioManagedMoveExecutor, "_apply_database_location", pause_after_first_mapping):
            self.api(op + "/apply", approval)
            self.assertEqual(self.wait(op)["progress"]["completed"], 1)
        before, media, backups, history = self.rows(), self.media(), self.backups(), self.history()
        mutations = [
            ("source_items", "sequence", 999, "relative_path LIKE '%hold.mp4'"),
            ("source_items", "download_event", "changed", "relative_path LIKE '%hold.mp4'"),
            ("source_links", "(file_id,asset_id)",
             (3, before[3][0]), "relative_path LIKE '%demo_landscape_001.jpg'"),
        ]
        for table, column, value, predicate in mutations:
            with self.subTest(column=column):
                values = value if isinstance(value, tuple) else (value,)
                item = "SELECT id FROM source_items WHERE job_id LIKE 'registration:%' AND " + predicate
                key = "item_id" if table == "source_links" else "id"
                placeholders = "(?,?)" if len(values) == 2 else "?"
                update = f"UPDATE {table} SET {column}={placeholders} WHERE {key}=({item})"
                select = f"SELECT {column.strip('()')} FROM {table} WHERE {key}=({item})"

                def intervene(engine, conn, operation_id, batch, move, **kwargs):
                    # The controller and engine have already accepted resume.
                    if not previous:
                        with closing(sqlite3.connect(self.db, timeout=0)) as writer, writer:
                            previous.append(writer.execute(select).fetchone())
                            self.assertEqual(writer.execute(update, values).rowcount, 1)
                    return apply_location(engine, conn, operation_id, batch, move, **kwargs)

                previous = []
                with (patch.object(files, "operations", FixtureOperationRegistry()),
                      patch.object(StudioManagedMoveExecutor, "_apply_database_location", intervene)):
                    self.api(op + "/resume", approval)
                    stopped = self.wait(op)
                self.assertEqual(len(previous), 1)
                self.assertEqual(stopped["status"], "paused", stopped)
                self.assertTrue(stopped["recovery_required"])
                self.assertEqual(stopped["message"], "source_inventory_changed")
                self.assertEqual(stopped["progress"]["completed"], 1)
                self.assertEqual(self.rows(), before)
                self.assertEqual(self.media(), media)
                self.assertEqual(self.backups(), backups)
                with closing(sqlite3.connect(self.db)) as writer, writer:
                    self.assertEqual(writer.execute(select).fetchone(), values)
                    writer.execute(update, previous[0])
                self.assertEqual(self.history(), history)

        rename = StudioManagedMoveExecutor._perform_physical_rename

        def require_writer_exclusion(engine, move):
            with closing(sqlite3.connect(self.db, timeout=0)) as writer:
                with self.assertRaises(sqlite3.OperationalError) as error:
                    writer.execute("BEGIN IMMEDIATE")
                self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            return rename(engine, move)

        with (patch.object(files, "operations", FixtureOperationRegistry()),
              patch.object(StudioManagedMoveExecutor, "_perform_physical_rename",
                           autospec=True, side_effect=require_writer_exclusion) as physical_move):
            self.api(op + "/resume", approval)
            resumed = self.wait(op)
            self.assertEqual(resumed["status"], "complete")
        self.assertEqual(physical_move.call_count, resumed["progress"]["total"] - 1)
        self.assertEqual(self.history(), history)
        self.assertEqual(self.backups(), backups)

    def test_resume_rejects_resealed_plan_even_if_it_matches_live_inventory(self):
        operation_id = self.api(*self.preview())["operation_id"]
        op = "file-operations/" + operation_id
        plan_path = self.saved_plan_path(operation_id)
        plan = self.saved_plan(operation_id)
        approval = {"acknowledgement": MOVE_ACKNOWLEDGEMENT, "preview_digest": _digest(plan)}
        with patch.object(StudioManagedMoveExecutor, "_perform_physical_rename", side_effect=OSError("pause")):
            self.api(op + "/apply", approval)
            self.assertEqual(self.wait(op)["status"], "paused")
        before, media, backups = self.rows(), self.media(), self.backups()

        seal, = plan["request"]["person_history"]
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE source_inventories SET recorded_at='changed' WHERE job_id=?", (seal["job_id"],))
            del seal["records"]
            seal["records"], _ = read_inventory_evidence(conn, seal)
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        with patch.object(files, "operations", FixtureOperationRegistry()):
            self.api(op + "/resume", approval | {"preview_digest": _digest(plan)})
            stopped = self.wait(op)
        self.assertEqual((stopped["status"], stopped["message"]), ("paused", "move_approval_mismatch"))
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.media(), media)
        self.assertEqual(self.backups(), backups)

    def paused_legacy_person_move(self, *, bound):
        operation_id = self.api(*self.preview())["operation_id"]
        op = "file-operations/" + operation_id
        plan = self.saved_plan(operation_id)
        approval = {"acknowledgement": MOVE_ACKNOWLEDGEMENT, "preview_digest": _digest(plan)}
        initialize = studio_move_v2.v2.initialize_guarded_operation

        def initialize_legacy(conn, *, provenance, **kwargs):
            receipt = json.loads(provenance)
            del receipt["kind"], receipt["proof"]
            if bound:
                request = plan["request"]
                receipt["inventory_sha256"] = studio_move_v2.ApprovedInventory(
                    request["person_manifest"], tuple(request["person_history"])).receipt_digest
            return initialize(conn, provenance=json.dumps(receipt), **kwargs)

        with (patch.object(studio_move_v2.v2, "initialize_guarded_operation", initialize_legacy),
              patch.object(StudioManagedMoveExecutor, "_perform_physical_rename", side_effect=OSError("pause"))):
            self.api(op + "/apply", approval)
            paused = self.wait(op)
            self.assertEqual((paused["status"], paused["progress"]["phase"]), ("paused", "prepared"), paused["message"])
        return operation_id, op, plan, approval

    def test_resume_rejects_unbound_legacy_receipt_with_removed_person_fields(self):
        operation_id, op, plan, approval = self.paused_legacy_person_move(bound=False)
        before, media, backups = self.rows(), self.media(), self.backups()
        stripped = deepcopy(plan)
        del stripped["request"]["person_manifest"], stripped["request"]["person_history"]
        for candidate in (stripped, plan):
            self.saved_plan_path(operation_id).write_text(json.dumps(candidate), encoding="utf-8")
            with (patch.object(files, "operations", FixtureOperationRegistry()),
                  patch.object(StudioManagedMoveExecutor, "_perform_physical_rename") as rename):
                self.api(op + "/resume", approval | {"preview_digest": _digest(candidate)})
                stopped = self.wait(op)
            self.assertEqual((stopped["status"], stopped["message"]), ("paused", "legacy_move_authorization_unproven"))
            rename.assert_not_called()
            self.assertEqual(stopped["progress"]["phase"], "prepared")
            self.assertEqual(self.rows(), before)
            self.assertEqual(self.media(), media)
            self.assertEqual(self.backups(), backups)

    def test_resume_legacy_person_receipt_with_bound_inventory(self):
        _, op, _, approval = self.paused_legacy_person_move(bound=True)
        backups = self.backups()
        with patch.object(files, "operations", FixtureOperationRegistry()):
            self.api(op + "/resume", approval)
            resumed = self.wait(op)
        self.assertEqual(resumed["status"], "complete", resumed)
        self.assertEqual(self.backups(), backups)

    def test_resume_rejects_missing_or_altered_inventory_before_next_move(self):
        operation_id = self.api(*self.preview())["operation_id"]
        op = "file-operations/" + operation_id
        plan = self.saved_plan(operation_id)
        approval = {"acknowledgement": MOVE_ACKNOWLEDGEMENT, "preview_digest": _digest(plan)}
        rename = StudioManagedMoveExecutor._perform_physical_rename

        def pause_at_second_move(engine, move):
            if move["file_id"] != plan["moves"][0]["file_id"]:
                raise OSError("Pause at the second move")
            return rename(engine, move)

        with patch.object(StudioManagedMoveExecutor, "_perform_physical_rename", pause_at_second_move):
            self.api(op + "/apply", approval)
            self.assertEqual(self.wait(op)["progress"]["completed"], 1)
        before, media, backups, history = self.rows(), self.media(), self.backups(), self.history()

        missing = deepcopy(plan)
        del missing["request"]["person_history"]
        altered = deepcopy(plan)
        altered["request"]["person_history"][0]["records"] = []
        stripped = deepcopy(plan)
        del stripped["request"]["person_manifest"], stripped["request"]["person_history"]
        with patch.object(files, "operations", FixtureOperationRegistry()):
            for candidate in (missing, altered, stripped):
                self.saved_plan_path(operation_id).write_text(json.dumps(candidate), encoding="utf-8")
                with patch.object(StudioManagedMoveExecutor, "_perform_physical_rename") as physical_move:
                    self.api(op + "/resume", approval | {"preview_digest": _digest(candidate)})
                    stopped = self.wait(op)
                self.assertEqual((stopped["status"], stopped["message"]), ("paused", "move_approval_mismatch"))
                self.assertEqual(stopped["progress"]["completed"], 1)
                physical_move.assert_not_called()
                self.assertEqual(self.rows(), before)
                self.assertEqual(self.media(), media)
                self.assertEqual(self.backups(), backups)
                self.assertEqual(self.history(), history)
            self.saved_plan_path(operation_id).write_text(json.dumps(plan), encoding="utf-8")
            self.api(op + "/resume", approval)
            resumed = self.wait(op)
        self.assertEqual(resumed["status"], "complete", resumed)
        self.assertEqual({i: r[0] for i, r in self.rows().items()}, {i: r[0] for i, r in before.items()})
        self.assertEqual(self.backups(), backups)
        self.assertEqual(self.history(), history)

    def test_registration_inventory_is_rechecked_after_restart(self):
        self.selection["sources"].append({"root_id": "demo", "folder": "setX1"})
        result = self.api(*self.preview())
        self.assertEqual(result["planned_moves"], 13)
        op = "file-operations/" + result["operation_id"]
        approval = {"acknowledgement": MOVE_ACKNOWLEDGEMENT, "preview_digest": self.api(op)["preview_digest"]}
        rename = StudioManagedMoveExecutor._perform_physical_rename

        def interrupt(engine, move):
            rename(engine, move)
            raise OSError("Pause after physical rename")

        with patch.object(StudioManagedMoveExecutor, "_perform_physical_rename", interrupt):
            self.api(op + "/apply", approval)
            self.assertEqual(self.wait(op)["status"], "paused")
        original = self.history()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            companion = conn.execute("SELECT id,sequence FROM source_items WHERE job_id LIKE 'registration:%' "
                                     "AND relative_path LIKE '%hold.mp4'").fetchone()
            conn.execute("UPDATE source_items SET sequence=999 WHERE id=?", (companion[0],))
        with patch.object(files, "operations", FixtureOperationRegistry()):
            self.api(op + "/resume", approval)
            stopped = self.wait(op)
            self.assertEqual(stopped["status"], "paused", stopped["message"])
            self.assertTrue(stopped["recovery_required"])
            self.assertEqual(stopped["message"], "source_inventory_changed")
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute("UPDATE source_items SET sequence=? WHERE id=?", (companion[1], companion[0]))
            self.api(op + "/resume", approval)
            self.assertEqual(self.wait(op)["status"], "complete")
        self.assertEqual(self.history(), original)

    def test_changed_deferred_item_requires_new_capture_and_corruption_blocks_retry(self):
        self.api(*self.preview())
        self.api(*self.preview())
        (self.source / "hold.mp4").write_bytes(b"new deferred evidence")
        result = self.api(*self.preview())
        self.assertEqual(result["registered"], 0)
        self.assertIsNotNone(result["backup"])
        self.assertEqual(len(self.backups()), 3)
        path, body = self.preview()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE source_items SET sequence=999 WHERE relative_path LIKE '%hold.mp4'")
        self.api(path, body, 422)
        self.assertEqual(len(self.backups()), 3)

    def test_intervening_commit_during_backup_stops_source_only_capture(self):
        self.selection["sources"][0]["folder"] = "setX1"
        before = self.history()
        real = studio_move_v2.verified_fixture_backup

        def intervene(*args):
            result = real(*args)
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute("UPDATE image_embeddings SET status='changed' WHERE file_id=5")
            return result

        with patch.object(studio_move_v2, "verified_fixture_backup", intervene):
            self.api(*self.preview(), code=422)
        self.assertEqual(self.history(), before)
        self.assertFalse(list(self.destination.iterdir()))

    def assert_stale_backup_blocks_preparation(self):
        database = self.db
        connect = sqlite3.connect
        with closing(connect(database)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        path, body = self.preview()
        before, history = self.rows(), self.history()
        committed = False

        def embedding_status(database):
            with closing(connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
                return conn.execute("SELECT status FROM image_embeddings WHERE file_id=5").fetchall()

        original_status = embedding_status(self.db)

        class InterveningConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                nonlocal committed
                if sql == "BEGIN IMMEDIATE" and not committed:
                    # A separate writer commits at the exact boundary before SQLite takes the lock.
                    with closing(connect(database, timeout=0)) as other, other:
                        other.execute("UPDATE image_embeddings SET status='changed' WHERE file_id=5")
                    committed = True
                return super().execute(sql, parameters)

        def connect_with_intervention(target, *args, **kwargs):
            if target in (database, database.as_uri() + "?mode=rw"):
                kwargs["factory"] = InterveningConnection
            return connect(target, *args, **kwargs)

        with patch.object(sqlite3, "connect", connect_with_intervention):
            rejected = self.api(path, body, code=422)
        self.assertEqual(rejected["detail"], "Fixture changed during backup. Refresh the preview.")
        self.assertTrue(committed)
        self.assertNotEqual(embedding_status(self.db), original_status)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.history(), history)
        backup, = self.backups()
        self.assertEqual(embedding_status(backup), original_status)
        self.assertEqual(self.history(backup), history)
        self.assertFalse(self.api("file-operations")["items"])
        self.assertFalse(list(self.destination.iterdir()))

    def test_intervening_commit_at_writer_lock_stops_registration(self):
        self.assert_stale_backup_blocks_preparation()

    def test_intervening_commit_at_writer_lock_stops_source_only_capture(self):
        self.selection["sources"][0]["folder"] = "setX1"
        self.assert_stale_backup_blocks_preparation()

    def test_approval_restart_and_nested_move(self):
        before = self.rows()
        path, body = self.preview()
        self.assertEqual(before, self.rows())
        self.assertFalse(list((self.root / "studio_move_backups").iterdir()))
        self.api(path, body, 403, "production")
        self.api(path, body | {"acknowledgement": "no"}, 422)
        self.api(path, body | {"preview_digest": "0"*64}, 422)
        result = self.api(path, body)
        self.api(path, body, 422)
        self.assertEqual((result["registered"], result["planned_moves"]), (1, 7))
        self.assertTrue((self.source / "new.jpg").exists())
        self.assertFalse(list(self.destination.iterdir()))
        self.assertTrue((self.root / "studio_move_backups" / result["backup"]).is_file())
        registered = self.rows()
        new_id, = registered.keys() - before.keys()
        self.assertEqual(registered[new_id][1], "demo")
        self.assertEqual(self.api(f"files/{new_id}/source-history")["origin"]["relative_path"], r"set_1\new.jpg")
        op = "file-operations/" + result["operation_id"]
        plan = self.api(op)
        approval = {"acknowledgement": MOVE_ACKNOWLEDGEMENT, "preview_digest": plan["preview_digest"]}
        real = StudioManagedMoveExecutor._perform_physical_rename

        def pause(engine, move):
            real(engine, move)
            raise OSError("Simulated pause after first physical change")

        with patch.object(StudioManagedMoveExecutor, "_perform_physical_rename", pause):
            self.api(op+"/apply", approval)
            stopped = self.wait(op)
            self.assertEqual(stopped["status"], "paused", stopped["message"])
        with patch.object(files, "operations", FixtureOperationRegistry()):
            self.api(op+"/resume", approval)
            done = self.wait(op)
            self.assertEqual(done["status"], "complete", done["message"])
        after = self.rows()
        self.assertEqual({fid: v[0] for fid, v in registered.items()}, {fid: v[0] for fid, v in after.items()})
        self.assertEqual(after[new_id][1:], ("demo_destination", r"people\example\new.jpg"))
        self.assertTrue((self.destination / "child" / "demo_landscape_009.jpg").is_file())
        self.assertTrue((self.source / "hold.mp4").is_file())
        self.assertEqual(after[2], before[2])
        history = self.api(f"files/{new_id}/source-history")
        self.assertEqual(len(history["moves"]), 1)
        self.assertEqual(history["origin"]["relative_path"], r"set_1\new.jpg")
        self.assertIn("unregistered", {i["status"] for i in history["items"]})

    def test_stale_or_changed_selection_cannot_register(self):
        before = self.rows()
        path, body = self.preview()
        other = self.selection | {"label": "Different"}
        self.api(path, body | {"selection": other}, 422)
        path, body = self.preview()
        (self.source / "new.jpg").write_bytes(b"changed")
        self.api(path, body, 409)
        self.assertEqual(before, self.rows())
        self.assertFalse(list(self.destination.iterdir()))

    def test_mixed_sources_and_changed_history_block_move(self):
        self.selection["sources"].append({"root_id": "demo", "folder": "setX1"})
        path, body = self.preview()
        op = "file-operations/" + self.api(path, body)["operation_id"]
        saved = self.api(op)
        self.assertEqual(len(saved["moves"]), 13)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM source_links WHERE file_id=1")
            conn.commit()
        self.api(op+"/apply", {"acknowledgement": MOVE_ACKNOWLEDGEMENT,
                               "preview_digest": saved["preview_digest"]})
        self.assertEqual(self.wait(op)["status"], "blocked")
        self.assertFalse(list(self.destination.iterdir()))

    def test_failed_backup_never_starts_registration(self):
        before = self.rows()
        path, body = self.preview()
        with patch("library_manager.studio_move_v2.verified_fixture_backup", side_effect=RuntimeError("stop")):
            self.api(path, body, 409)
        self.assertEqual(self.rows(), before)
        self.assertFalse(list(self.destination.iterdir()))

    def test_two_new_scopes_partial_registration_then_retry(self):
        from PIL import Image
        from library_manager import studio_consolidation

        other = self.source.parent / "setX1"
        Image.new("RGB", (18, 18), "#61aaff").save(other / "second.jpg")
        self.selection["sources"].append({"root_id": "demo", "folder": "setX1"})
        before = self.rows()
        path, body = self.preview()
        real = studio_consolidation._register

        def stop_second(*args, prior_commit, **kwargs):
            if prior_commit:
                raise RuntimeError("Simulated interruption between scoped commits")
            return real(*args, prior_commit=False, **kwargs)

        with patch.object(studio_consolidation, "_register", stop_second):
            self.api(path, body, 409)
        registered = self.rows()
        self.assertEqual(len(registered), len(before) + 1)
        self.assertTrue((self.source / "new.jpg").is_file())
        self.assertFalse(list(self.destination.iterdir()))
        path, body = self.preview()
        result = self.api(path, body)
        self.assertEqual(result["registered"], 1)
        self.assertEqual(result["planned_moves"], 14)
        after = self.rows()
        self.assertEqual({i: after[i] for i in registered}, registered)
        self.assertFalse(list(self.destination.iterdir()))

    def test_both_scopes_register_before_one_manifest(self):
        from PIL import Image

        other = self.source.parent / "setX1"
        Image.new("RGB", (24, 24), "#7788ff").save(other / "other.jpg")
        self.selection["sources"].append({"root_id": "demo", "folder": "setX1"})
        original_history = self.history()
        path, body = self.preview()
        result = self.api(path, body)
        self.assertEqual(result["registered"], 2)
        self.assertEqual(result["planned_moves"], 14)
        backup = self.root / "studio_move_backups" / result["backup"]
        self.assertEqual(self.backups(), {backup})
        self.assertEqual(self.history(backup), original_history)
        self.assertFalse(list(self.destination.iterdir()))
        self.assertEqual(len(self.api("file-operations")["items"]), 1)
