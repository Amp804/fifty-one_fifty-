"""Actual fixture-backed managed operation API and durable history regressions."""
from contextlib import closing
import os
import json
from pathlib import Path, PureWindowsPath
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
from library_manager.file_location import filesystem_io_path

from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from library_manager.api import studio_file_operations
from library_manager.config import load_config
from library_manager.studio_file_operations import FixtureOperationRegistry
from library_manager.managed_file_move import MOVE_ACKNOWLEDGEMENT, _digest
from library_manager.studio_managed_move import StudioManagedMoveExecutor
from tests.studio_fixture_paths import STUDIO_TEMP_ROOT
from tools.create_studio_move_fixture import create_move_fixture


LOCATION = {"path","root_name","relative_path","parent_folder","top_folder","filename","stem","extension"}


class ManagedOperationApiTests(unittest.TestCase):
    checkpoint_version = 1

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=STUDIO_TEMP_ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "fixture"
        self.config_path = create_move_fixture(self.root, count=12, checkpoint_version=self.checkpoint_version)
        self.config = load_config(self.config_path)
        self.db = self.config.database.fixture_path
        self.env = patch.dict(os.environ, {
            "LIBRARY_MANAGER_CONFIG": str(self.config_path),
            "STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS": "1",
            "STUDIO_FIXTURE_OPERATIONS_ROOT": str(self.root),
            "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
            "HF_HUB_OFFLINE": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.registry = patch.object(studio_file_operations, "operations", FixtureOperationRegistry())
        self.registry.start()
        self.addCleanup(self.registry.stop)
        self.client = TestClient(create_app(studio_fixture=True))
        self.addCleanup(self.client.close)

    def row(self, fid):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            return dict(conn.execute("SELECT f.*,ai.asset_id FROM files f JOIN asset_identities ai ON ai.file_id=f.file_id WHERE f.file_id=?", (fid,)).fetchone())

    def protected(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            tables = ("asset_identities","asset_hashes","face_embeddings","file_visual_embeddings","image_embeddings",
                      "pose_derived_regions","identities","identity_aliases","file_identity_links","image_tags",
                      "file_captions","perceptual_duplicate_candidates")
            return {
                "files": [{key: row[key] for key in row.keys() if key not in LOCATION}
                          for row in conn.execute("SELECT * FROM files ORDER BY file_id")],
                **{table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in tables},
            }

    def data(self, method, suffix, body=None, code=200):
        url = "/studio/file-operations" + suffix + ("&" if "?" in suffix else "?") + "profile=fixture"
        response = self.client.request(method, url, json=body)
        self.assertEqual(response.status_code, code, response.text)
        return response.json()["data"] if code == 200 else response.json()

    def preview(self, **body):
        return self.data("POST", "/preview", body)

    def apply(self, preview, *, resume=False):
        fid = preview["operation_id"]
        action = "resume" if resume else "apply"
        return self.data("POST", f"/{fid}/{action}", {"preview_digest": preview["preview_digest"],
                                                     "acknowledgement": MOVE_ACKNOWLEDGEMENT})

    def wait(self, operation_id):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            state = self.data("GET", f"/{operation_id}")
            if state["status"] != "running":
                return state
            time.sleep(.02)
        self.fail("Operation did not leave running state.")

    def test_fixture_gate_and_production_boundary(self):
        self.assertTrue(self.data("GET", "/capabilities")["enabled"])
        self.assertFalse(self.client.get("/studio/file-operations/capabilities?profile=production").json()["data"]["enabled"])
        request = {"file_ids": [5], "action": "rename", "rename_mode": "uuid"}
        self.assertEqual(self.client.post("/studio/file-operations/preview?profile=production", json=request).status_code, 403)
        with patch.dict(os.environ, {"STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS": "0"}):
            self.assertFalse(self.data("GET", "/capabilities")["enabled"])
            self.data("POST", "/preview", request, code=403)

    def test_apply_rechecks_fixture_authorization_after_preview(self):
        plan = self.preview(file_ids=[5], action="rename", rename_mode="uuid")
        route = f"/{plan['operation_id']}/apply"
        body = {"preview_digest": plan["preview_digest"], "acknowledgement": MOVE_ACKNOWLEDGEMENT}
        before = self.db.read_bytes()
        source = Path(self.row(5)["path"])
        source_bytes = source.read_bytes()
        with patch.dict(os.environ, {"STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS": "0"}):
            self.data("POST", route, body, code=403)
        with patch.dict(os.environ, {"STUDIO_FIXTURE_OPERATIONS_ROOT": ""}):
            self.data("POST", route, body, code=403)
        response = self.client.post("/studio/file-operations" + route, params={"profile": "production"}, json=body)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(source.read_bytes(), source_bytes)

    def test_batch_preview_retains_valid_entries_and_blocks_unknown_file(self):
        plan = self.preview(file_ids=[5, 999999], action="move",
                            destination_root_id="demo_destination", folder="people/example")
        self.assertEqual(plan["status"], "blocked")
        self.assertEqual([row["file_id"] for row in plan["moves"]], [5])
        self.assertEqual([row["file_id"] for row in plan["blocked"]], [999999])
        self.assertIn("999999", plan["blocked"][0]["reason"])
    def test_batch_preview_rejects_mismatched_authoritative_hash(self):
        with closing(sqlite3.connect(self.db)) as conn:
            changed = conn.execute(
                "UPDATE asset_hashes SET content_hash=? WHERE file_id=? AND hash_algorithm='sha256'",
                ("0" * 64, 5),
            ).rowcount
            self.assertGreater(changed, 0)
            conn.commit()
        plan = self.preview(file_ids=[5, 6], action="move",
                            destination_root_id="demo_destination", folder="people/example")
        self.assertEqual(plan["status"], "blocked")
        self.assertEqual([row["file_id"] for row in plan["moves"]], [6])
        self.assertEqual([row["file_id"] for row in plan["blocked"]], [5])
        self.assertIn("authoritative hash", plan["blocked"][0]["reason"])
    def test_multiple_move_new_folders_preserve_protected_rows_and_scanner(self):
        before = self.protected()
        old = {fid: self.row(fid) for fid in (5, 6)}
        media = {fid: Path(row["path"]).read_bytes() for fid, row in old.items()}
        new_dir = self.root / "destination_media" / "people" / "new-group" / "subfolder"
        plan = self.preview(file_ids=[5,6], action="move", destination_root_id="demo_destination",
                            folder="people/new-group/subfolder", create_folders=True)
        self.assertEqual(plan["status"], "ready", plan)
        self.assertFalse(new_dir.exists())
        self.assertEqual(len(plan["folder_creations"]), 2)
        self.data("POST", f"/{plan['operation_id']}/apply",
                  {"preview_digest": "0"*64, "acknowledgement": MOVE_ACKNOWLEDGEMENT}, code=422)
        self.apply(plan)
        state = self.wait(plan["operation_id"])
        self.assertEqual(state["status"], "complete", state)
        self.assertEqual(state["progress"]["completed"], 2)
        self.assertEqual(self.protected(), before)
        for fid in old:
            current = self.row(fid)
            self.assertEqual(current["asset_id"], old[fid]["asset_id"])
            self.assertEqual(current["original_filename"], old[fid]["original_filename"])
            self.assertFalse(Path(old[fid]["path"]).exists())
            self.assertEqual(Path(current["path"]).read_bytes(), media[fid])
            self.assertEqual(Path(current["path"]).parent, new_dir)
            history = self.data("GET", f"/history?file_id={fid}")
            self.assertEqual(len(history["items"]), 1)
            self.assertEqual(history["items"][0]["verification_status"], "verified_committed")
        scan = self.client.post("/studio/library-scans?profile=fixture", json={}).json()["data"]
        end = time.monotonic()+30
        while scan["status"] in ("queued","running") and time.monotonic()<end:
            time.sleep(.03)
            scan = self.client.get(f"/studio/library-scans/{scan['scan_id']}?profile=fixture").json()["data"]
        self.assertEqual(scan["status"], "complete", scan)
        self.assertEqual(scan["summary"]["counts"]["unchanged"], 12)
        self.assertEqual(scan["summary"]["counts"]["missing"], 0)

    def source_history(self, file_id):
        response = self.client.get(f"/studio/files/{file_id}/source-history?profile=fixture")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def test_history_fallback_survives_multiple_moves(self):
        before = self.row(5)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE files SET original_filename=NULL WHERE file_id=?", (5,))
            conn.commit()
        first = self.preview(file_ids=[5], action="rename", rename_mode="uuid")
        self.assertEqual(first["status"], "ready", first)
        self.apply(first)
        self.assertEqual(self.wait(first["operation_id"])["status"], "complete")
        second = self.preview(file_ids=[5], action="move", destination_root_id="demo_destination", folder="people/example")
        self.assertEqual(second["status"], "ready", second)
        self.assertEqual(second["moves"][0]["original_filename"], before["filename"])
        self.apply(second)
        self.assertEqual(self.wait(second["operation_id"])["status"], "complete")
        history = self.data("GET", "/history?file_id=5")
        self.assertEqual(history["original_filename"], before["filename"])
        self.assertEqual(len(history["items"]), 2)
        self.assertTrue(all(item["verification_status"] == "verified_committed" for item in history["items"]))
        origin = self.source_history(5)
        self.assertEqual(origin["origin"]["relative_path"], before["relative_path"])
        self.assertEqual(origin["origin"]["source"], "capture")
        self.assertEqual(len(origin["moves"]), 2)
        self.assertEqual({i["file_id"] for i in origin["items"]}, {1, 3, 7, 11})
        relocated = next(i for i in self.source_history(1)["items"] if i["file_id"] == 5)
        self.assertEqual(relocated["current_root_id"], "demo_destination")
        self.assertEqual(relocated["current_relative_path"], self.row(5)["relative_path"])
        self.assertNotIn(str(self.root), str(origin))
        # A legacy catalog may have committed checkpoints but no source inventory.
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TABLE source_links")
            conn.commit()
        earlier = self.source_history(5)
        self.assertEqual(earlier["origin"]["source"], "checkpoint")
        self.assertEqual(earlier["origin"]["relative_path"], before["relative_path"])
        self.assertEqual(earlier["items"], [])


    def test_uuid_and_batch_rename_and_history(self):
        before = self.protected()
        old = self.row(5)
        plan = self.preview(file_ids=[5], action="rename", rename_mode="uuid")
        self.assertEqual(plan["status"], "ready", plan)
        self.apply(plan)
        self.assertEqual(self.wait(plan["operation_id"])["status"], "complete")
        row = self.row(5)
        self.assertEqual(row["filename"], old["asset_id"]+PureWindowsPath(old["filename"]).suffix)
        self.assertEqual(row["original_filename"], old["filename"])
        duplicate = self.preview(file_ids=[1,7], action="rename", rename_mode="batch", pattern="same{ext}")
        self.assertEqual(duplicate["status"], "blocked")
        batch = self.preview(file_ids=[1,7], action="rename", rename_mode="batch", pattern="{stem}_{index}{ext}")
        self.assertEqual(batch["status"], "ready", batch)
        self.apply(batch)
        self.assertEqual(self.wait(batch["operation_id"])["status"], "complete")
        self.assertEqual(self.row(1)["filename"], "demo_landscape_001_001.jpg")
        self.assertEqual(self.row(7)["filename"], "demo_landscape_007_002.jpg")
        self.assertEqual(self.protected(), before)
        history = self.data("GET", "/history?file_id=5")["items"]
        self.assertEqual(history[0]["operation_type"], "rename")

    def test_sidecar_collision_and_stale_source_block(self):
        old = self.row(5)
        source = Path(old["path"])
        sidecar = source.with_suffix(".xmp")
        sidecar.write_text("synthetic", encoding="utf-8")
        blocked = self.preview(file_ids=[5], action="rename", rename_mode="uuid")
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("sidecar", blocked["blocked"][0]["reason"].lower())
        sidecar.unlink()
        destination = self.root / "destination_media" / "people" / "example" / source.name
        destination.write_bytes(b"preexisting synthetic content")
        collision = self.preview(file_ids=[5], action="move", destination_root_id="demo_destination", folder="people/example")
        self.assertEqual(collision["status"], "blocked")
        self.assertEqual(destination.read_bytes(), b"preexisting synthetic content")
        destination.unlink()
        plan = self.preview(file_ids=[5], action="move", destination_root_id="demo_destination", folder="people/example")
        self.assertEqual(plan["status"], "ready", plan)
        source.write_bytes(source.read_bytes()+b"external fixture change")
        self.apply(plan)
        result = self.wait(plan["operation_id"])
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(self.row(5)["path"], old["path"])
        self.assertFalse(destination.exists())

    def test_recover_after_filesystem_effect_precedes_failed_database_update(self):
        before = self.protected()
        old = self.row(5)
        source = Path(old["path"])
        contents = source.read_bytes()
        destination = self.root / "destination_media" / "people" / "example" / source.name
        plan = self.preview(file_ids=[5], action="move", destination_root_id="demo_destination", folder="people/example")
        self.assertEqual(plan["status"], "ready", plan)
        real = StudioManagedMoveExecutor._perform_physical_rename
        def interrupted(engine, move):
            real(engine, move)
            raise OSError("Synthetic interruption between physical move and mapping update.")
        with patch.object(StudioManagedMoveExecutor, "_perform_physical_rename", autospec=True, side_effect=interrupted):
            self.apply(plan)
            stopped = self.wait(plan["operation_id"])
        self.assertEqual(stopped["status"], "paused", stopped)
        self.assertTrue(stopped["recovery_required"])
        self.assertFalse(source.exists())
        self.assertEqual(destination.read_bytes(), contents)
        self.assertEqual(self.row(5)["path"], old["path"])
        self.assertEqual(self.source_history(5)["moves"], [])
        unavailable = [r for r in self.source_history(1)["items"] if r["relative_path"] == old["relative_path"]]
        self.assertEqual(unavailable[0]["status"], "unverified")
        self.assertIsNone(unavailable[0]["file_id"])
        with patch.object(studio_file_operations, "operations", FixtureOperationRegistry()):
            state = self.data("GET", f"/{plan['operation_id']}")
            self.assertEqual(state["status"], "paused", state)
            self.apply(state, resume=True)
            final = self.wait(plan["operation_id"])
            self.assertEqual(final["status"], "complete", final)
            self.assertEqual(self.row(5)["path"], str(destination))
            self.assertEqual(self.data("GET", "/history?file_id=5")["items"][0]["verification_status"], "verified_committed")
        self.assertEqual(self.protected(), before)

    def test_cancel_and_status_during_guarded_effect_then_restart_resume(self):
        plan = self.preview(file_ids=[5,6], action="move", destination_root_id="demo_destination", folder="people/example")
        self.assertEqual(plan["status"], "ready", plan)
        entered, release = threading.Event(), threading.Event()
        real = StudioManagedMoveExecutor._perform_physical_rename
        def delayed(engine, move):
            entered.set()
            if not release.wait(10):
                raise OSError("Synthetic synchronization timeout.")
            return real(engine, move)
        with patch.object(StudioManagedMoveExecutor, "_perform_physical_rename", autospec=True, side_effect=delayed):
            self.apply(plan)
            try:
                self.assertTrue(entered.wait(8))
                self.assertEqual(self.data("GET", f"/{plan['operation_id']}")["status"], "running")
                self.assertTrue(self.data("GET", "/capabilities")["enabled"])
                self.assertEqual(self.data("POST", f"/{plan['operation_id']}/cancel")["status"], "running")
            finally:
                release.set()
            stopped = self.wait(plan["operation_id"])
        self.assertEqual(stopped["status"], "paused", stopped)
        self.assertLess(stopped["progress"]["completed"], 2)
        with patch.object(studio_file_operations, "operations", FixtureOperationRegistry()):
            self.apply(self.data("GET", f"/{plan['operation_id']}"), resume=True)
            final = self.wait(plan["operation_id"])
            self.assertEqual(final["status"], "complete", final)
            self.assertEqual(final["progress"]["completed"], 2)

    def test_linked_secondary_fixture_root_and_cross_volume_protocol(self):
        secondary = Path(self.tmp.name) / "secondary"
        media_root = secondary / "external_media"
        media_root.mkdir(parents=True)
        marker_path = self.root / "studio_fixture_operations.json"
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        marker["fixture_id"] = str(uuid4())
        del marker["roots"]["demo_destination"]
        marker["external_roots"] = {"demo_destination": {"sandbox": str(secondary), "media": "external_media"}}
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["library_roots"][1]["path"] = str(media_root)
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE roots SET path=? WHERE root_name='demo_destination'", (str(media_root),))
        self.assertFalse(self.data("GET", "/capabilities")["enabled"])
        (secondary / "studio_fixture_media.json").write_text(json.dumps({
            "schema": "studio.fixture-media-root.v1", "fixture_id": marker["fixture_id"],
            "primary_fixture_root": str(self.root), "root_id": "demo_destination", "media": "external_media",
        }), encoding="utf-8")
        self.assertTrue(self.data("GET", "/capabilities")["enabled"])
        original = self.row(5)
        source = Path(original["path"])
        data, mtime = source.read_bytes(), source.stat().st_mtime_ns
        before = self.protected()
        init = StudioManagedMoveExecutor.__init__
        def forced(engine, *args, **kwargs):
            # Both disposable sandboxes are on G:. Exercise the real transfer
            # protocol while injecting only the volume-classification decision.
            init(engine, *args, volume_check=lambda first, second: False, **kwargs)
        with patch.object(StudioManagedMoveExecutor, "__init__", autospec=True, side_effect=forced):
            plan = self.preview(file_ids=[5], action="move", destination_root_id="demo_destination",
                                folder="cross/verified", create_folders=True)
            self.assertEqual(plan["status"], "ready", plan)
            self.apply(plan)
            result = self.wait(plan["operation_id"])
        self.assertEqual(result["status"], "complete", result)
        destination = media_root / "cross" / "verified" / source.name
        self.assertFalse(source.exists())
        self.assertEqual(destination.read_bytes(), data)
        self.assertEqual(destination.stat().st_mtime_ns, mtime)
        self.assertEqual(self.row(5)["path"], str(destination))
        self.assertEqual(self.protected(), before)

    def test_long_unicode_rename_remains_available_in_studio(self):
        old = self.row(5)
        content = Path(old["path"]).read_bytes()
        # Keep this above MAX_PATH even when the canonical temp parent is short.
        path_without_stem = Path(old["path"]).with_name(".jpg")
        stem_length = max(160, 261 - len(str(path_without_stem)))
        filename = "長" * stem_length + ".jpg"
        plan = self.preview(file_ids=[5], action="rename", rename_mode="name", new_name=filename)
        self.assertEqual(plan["status"], "ready", plan)
        self.apply(plan)
        result = self.wait(plan["operation_id"])
        self.assertEqual(result["status"], "complete", result)
        current = self.row(5)
        self.assertGreater(len(current["path"]), 260)
        self.assertEqual(filesystem_io_path(Path(current["path"])).read_bytes(), content)
        detail = self.client.get("/studio/files/5?profile=fixture")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertTrue(detail.json()["data"]["available"], detail.text)
        thumbnail = self.client.get("/studio/files/5/thumbnail?profile=fixture&size=256")
        self.assertEqual(thumbnail.status_code, 200, thumbnail.text[:150] if thumbnail.status_code != 200 else "")
        self.assertEqual(self.data("GET", "/history?file_id=5")["items"][0]["asset_id"], old["asset_id"])
        restore = self.preview(file_ids=[5], action="rename", rename_mode="name", new_name=old["filename"])
        self.assertEqual(restore["status"], "ready", restore)
        self.apply(restore)
        self.assertEqual(self.wait(restore["operation_id"])["status"], "complete")

    def test_restart_retains_completed_operation_and_history(self):
        plan = self.preview(file_ids=[5], action="rename", rename_mode="name", new_name="reviewed.jpg")
        self.assertEqual(plan["status"], "ready", plan)
        self.apply(plan)
        self.assertEqual(self.wait(plan["operation_id"])["status"], "complete")
        with patch.object(studio_file_operations, "operations", FixtureOperationRegistry()):
            result = self.data("GET", f"/{plan['operation_id']}")
            self.assertEqual(result["status"], "complete", result)
            self.assertEqual(result["moves"], plan["moves"])
            self.assertEqual(self.data("GET", "/history?file_id=5")["items"][0]["destination_relative_path"].split("\\")[-1], "reviewed.jpg")


class ManagedOperationV2ApiTests(ManagedOperationApiTests):
    checkpoint_version = 2

    @unittest.skipUnless(os.name == "nt", "Windows fixture cross-volume protocol")
    def test_v2_cross_volume_collision_restart_reuses_backup_and_receipt(self):
        from library_manager.guarded_operation_checkpoint_v2 import inspect_guarded_operation

        before = self.protected()
        source = Path(self.row(5)["path"])
        destination = self.root / "destination_media" / "people" / "example" / source.name
        original = source.read_bytes()
        init = StudioManagedMoveExecutor.__init__

        def collide(phase, _source, target):
            if phase == "transfer_copied":
                with target.open("xb") as competitor:
                    competitor.write(b"synthetic competitor")

        def forced(engine, *args, **kwargs):
            init(engine, *args, volume_check=lambda *_: False, transfer_hook=collide, **kwargs)

        with patch.object(StudioManagedMoveExecutor, "__init__", autospec=True, side_effect=forced):
            plan = self.preview(file_ids=[5], action="move", destination_root_id="demo_destination",
                                folder="people/example")
            self.assertEqual(plan["status"], "ready", plan)
            self.apply(plan)
            stopped = self.wait(plan["operation_id"])
        self.assertEqual(stopped["status"], "paused", stopped)
        self.assertTrue(stopped["recovery_required"])
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(destination.read_bytes(), b"synthetic competitor")
        self.assertEqual(self.row(5)["path"], str(source))
        backup, = (self.root / "studio_move_backups").glob("*.sqlite")
        receipt, = (self.root / "studio_move_receipts").glob("*.json")
        evidence = backup.read_bytes(), receipt.read_bytes()
        with closing(sqlite3.connect(self.db)) as conn:
            operation = inspect_guarded_operation(conn, plan["operation_id"])
            self.assertTrue(operation["chain_valid"])
            self.assertEqual(operation["head_checkpoint_type"], "prepared")

        destination.unlink()  # Only the competitor created by this fixture.
        with patch.object(studio_file_operations, "operations", FixtureOperationRegistry()):
            self.apply(self.data("GET", f"/{plan['operation_id']}"), resume=True)
            result = self.wait(plan["operation_id"])
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(result["engine_result"]["backup_created"])
        self.assertEqual(list(backup.parent.glob("*.sqlite")), [backup])
        self.assertEqual((backup.read_bytes(), receipt.read_bytes()), evidence)
        self.assertFalse(source.exists())
        self.assertEqual(destination.read_bytes(), original)
        self.assertEqual(self.row(5)["path"], str(destination))
        self.assertEqual(self.protected(), before)
        with closing(sqlite3.connect(self.db)) as conn:
            final = inspect_guarded_operation(conn, plan["operation_id"])
            self.assertTrue(final["chain_valid"])
            self.assertEqual(final["lifecycle"], "complete")
            self.assertEqual(final["provenance"], operation["provenance"])

    def test_v2_generation_stale_preview_and_verified_backup(self):
        from library_manager.guarded_operation_checkpoint_v2 import inspect_guarded_operation
        old = self.row(5)
        stale = self.preview(file_ids=[6], action="rename", rename_mode="uuid")
        fresh = self.preview(file_ids=[5], action="rename", rename_mode="uuid")
        self.apply(fresh)
        result = self.wait(fresh["operation_id"])
        self.assertEqual(result["status"], "complete", result)
        self.assertTrue(result["engine_result"]["backup_created"])
        receipt = result["engine_result"]["backup"]
        self.assertTrue(receipt["postpublication_verified"])
        backup = self.root / "studio_move_backups" / receipt["name"]
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("SELECT path FROM files WHERE file_id=5").fetchone()[0], old["path"])
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertIsNone(conn.execute("PRAGMA foreign_key_check").fetchone())
        with closing(sqlite3.connect(self.db)) as conn:
            operation = inspect_guarded_operation(conn, fresh["operation_id"])
            self.assertTrue(operation["chain_valid"])
            self.assertEqual(operation["lifecycle"], "complete")
        # Reusing an executor after idempotent resume must preview the new,
        # current generation instead of inheriting the prior recovery generation.
        from library_manager.studio_file_operations import fixture_context, _engine_request
        context = fixture_context("fixture")
        directory = context.control / fresh["operation_id"]
        engine_digest = json.loads((directory / "engine_preview.json").read_text())["preview_digest"]
        resume_request = _engine_request(context, directory, fresh["operation_id"], engine_digest)
        rejected = StudioManagedMoveExecutor(context.root).resume(resume_request)
        self.assertEqual(rejected["failure_classification"], "move_approval_mismatch")
        executor = StudioManagedMoveExecutor(context.root, plan_sha256=fresh["preview_digest"])
        self.assertEqual(executor.resume(resume_request)["status"], "already_complete")
        next_request = _engine_request(context, context.control / stale["operation_id"], stale["operation_id"])
        reused = executor.preview(next_request)
        current = StudioManagedMoveExecutor(context.root).preview(next_request)
        self.assertEqual(reused["status"], "preview")
        self.assertEqual(reused["preview_digest"], current["preview_digest"])
        self.apply(stale)
        self.assertEqual(self.wait(stale["operation_id"])["status"], "blocked")
        self.assertEqual(len(list(backup.parent.glob("*.sqlite"))), 1)

    def test_v2_exact_schema_gate(self):
        self.assertTrue(self.data("GET", "/capabilities")["enabled"])
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DROP TRIGGER trg_guarded_checkpoints_authorize_insert")
        self.assertFalse(self.data("GET", "/capabilities")["enabled"])
        self.data("POST", "/preview", {"file_ids": [5], "action": "rename", "rename_mode": "uuid"}, code=403)

    def test_v2_resume_requires_guarded_initialization(self):
        from library_manager import studio_file_operations as controller

        plan = self.preview(file_ids=[5], action="rename", rename_mode="uuid")
        old = self.row(5)
        with patch.object(controller, "_create_folders", side_effect=InterruptedError("pause")):
            self.apply(plan)
            self.assertEqual(self.wait(plan["operation_id"])["status"], "paused")
        with (patch.object(studio_file_operations, "operations", FixtureOperationRegistry()),
              patch.object(controller, "_create_folders") as create_folders):
            self.apply(plan, resume=True)
            rejected = self.wait(plan["operation_id"])
        self.assertIn("No guarded authorization was recorded", rejected["message"])
        create_folders.assert_not_called()
        self.assertEqual(self.row(5), old)
        self.assertTrue(Path(old["path"]).exists())
        self.assertEqual(list((self.root / "studio_move_backups").glob("*.sqlite")), [])

    def test_v2_resume_refuses_changed_backup_and_reuses_verified_backup(self):
        old = self.row(5)
        plan = self.preview(file_ids=[5], action="rename", rename_mode="uuid")
        with patch.object(StudioManagedMoveExecutor, "_perform_physical_rename",
                          side_effect=OSError("Synthetic interruption before move")):
            self.apply(plan)
            stopped = self.wait(plan["operation_id"])
        self.assertEqual(stopped["status"], "paused", stopped)
        with closing(sqlite3.connect(self.db)) as conn:
            receipt = json.loads(conn.execute("SELECT provenance FROM guarded_operations WHERE operation_id=?",
                                              (plan["operation_id"],)).fetchone()[0])
        self.assertEqual(receipt["kind"], "move")
        plan_path, = self.root.glob(f"*/{plan['operation_id']}/plan.json")
        saved_plan = plan_path.read_text(encoding="utf-8")
        substituted = json.loads(saved_plan)
        substituted["request"]["rename_mode"] = "keep"
        plan_path.write_text(json.dumps(substituted), encoding="utf-8")
        with patch.object(StudioManagedMoveExecutor, "_perform_physical_rename") as rename:
            self.apply(stopped | {"preview_digest": _digest(substituted)}, resume=True)
            rejected = self.wait(plan["operation_id"])
        self.assertEqual((rejected["status"], rejected["message"]), ("paused", "move_approval_mismatch"))
        rename.assert_not_called()
        self.assertEqual(self.row(5), old)
        plan_path.write_text(saved_plan, encoding="utf-8")
        backups = list((self.root / "studio_move_backups").glob("*.sqlite"))
        self.assertEqual(len(backups), 1)
        backup = backups[0]
        original = backup.read_bytes()
        backup.write_bytes(original + b"synthetic corruption")
        self.apply(stopped, resume=True)
        refused = self.wait(plan["operation_id"])
        self.assertEqual(refused["status"], "paused", refused)
        self.assertEqual(refused["message"], "recovery_backup_unverified")
        self.assertEqual(self.row(5)["path"], old["path"])
        self.assertTrue(Path(old["path"]).exists())
        backup.write_bytes(original)
        self.apply(refused, resume=True)
        complete = self.wait(plan["operation_id"])
        self.assertEqual(complete["status"], "complete", complete)
        self.assertFalse(complete["engine_result"]["backup_created"])
        self.assertEqual(list(backup.parent.glob("*.sqlite")), backups)


if __name__ == "__main__":
    unittest.main()
