"""Exercise marked v2 Process Person preparation and real managed move recovery."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from library_manager.api import studio_file_operations as files, studio_person_preview as previews
from library_manager.config import load_config
from library_manager.managed_file_move import MOVE_ACKNOWLEDGEMENT
from library_manager.studio_consolidation import ACKNOWLEDGEMENT
from library_manager.studio_file_operations import FixtureOperationRegistry
from library_manager.studio_managed_move import StudioManagedMoveExecutor
from library_manager.studio_scan_jobs import ScanJobRegistry
from tools.create_studio_person_fixture import create_person_fixture


class ConsolidationTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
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
        self.client = self.enterContext(TestClient(create_app()))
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
        review = job["summary"]["consolidation"]
        return path + "/prepare", {"selection": self.selection, "preview_digest": review["digest"],
                                    "acknowledgement": ACKNOWLEDGEMENT}

    def rows(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return {r[0]: r[1:] for r in conn.execute(
                "SELECT file_id,asset_id,root_name,relative_path FROM files JOIN asset_identities USING(file_id)")}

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

        def stop_second(*args, prior_commit):
            if prior_commit:
                raise RuntimeError("Simulated interruption between scoped commits")
            return real(*args, prior_commit=False)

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
        path, body = self.preview()
        result = self.api(path, body)
        self.assertEqual(result["registered"], 2)
        self.assertEqual(result["planned_moves"], 14)
        self.assertFalse(list(self.destination.iterdir()))
        self.assertEqual(len(self.api("file-operations")["items"]), 1)
