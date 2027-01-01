"""Studio manual-scan API and strict, read-only v2 reconciliation regression tests."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from library_manager.api.app import create_app
from library_manager.api import studio_scans
from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.studio_scan_jobs import ScanJobRegistry, catalog_state
from tests.test_studio_v2_lookup import install_synthetic_v2
from tests.studio_fixture_paths import STUDIO_TEMP_ROOT
from tools.create_studio_demo import create_demo


class ScanApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=STUDIO_TEMP_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.config_path = create_demo(Path(self.temporary.name) / "demo", 6)
        self.config = load_config(self.config_path)
        self.db_path = self.config.database.fixture_path
        self.root = self.config.library_roots[0].path
        self.file_id = 5
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("ALTER TABLE files ADD COLUMN mtime_ns INTEGER")
            conn.execute("ALTER TABLE files ADD COLUMN missing INTEGER NOT NULL DEFAULT 0")
            conn.execute("ALTER TABLE asset_hashes ADD COLUMN size_bytes INTEGER")
            conn.execute("ALTER TABLE asset_hashes ADD COLUMN source_mtime_ns INTEGER")
            for fid, relative in conn.execute("SELECT file_id,relative_path FROM files").fetchall():
                source = self.root / relative
                details = source.stat()
                conn.execute("UPDATE files SET size_bytes=?,mtime_ns=? WHERE file_id=?",
                             (details.st_size, details.st_mtime_ns, fid))
                conn.execute("UPDATE asset_hashes SET size_bytes=?,source_mtime_ns=?,content_hash=? WHERE file_id=?",
                             (details.st_size, details.st_mtime_ns, hashlib.sha256(source.read_bytes()).hexdigest(), fid))
            conn.commit()
            relative = conn.execute("SELECT relative_path FROM files WHERE file_id=?", (self.file_id,)).fetchone()[0]
            self.uid = conn.execute("SELECT asset_id FROM asset_identities WHERE file_id=?", (self.file_id,)).fetchone()[0]
            install_synthetic_v2(conn)
        self.old = self.root / relative
        self.new = self.root / "moved" / self.old.name
        self.new.parent.mkdir()
        self.old.rename(self.new)  # synthetic fixture only
        self.before_db = self.db_path.read_bytes()
        self.before_media = self.new.read_bytes()
        self.observation = {"status": "present", "asset_id": self.uid, "schema": "file_record_uuid.v1", "reason": None}
        self.env = patch.dict(os.environ, {"LIBRARY_MANAGER_CONFIG": str(self.config_path),
                                           "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE": "1",
                                           "HF_HUB_OFFLINE": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.registry = ScanJobRegistry()
        self.registry_patch = patch.object(studio_scans, "jobs", self.registry)
        self.registry_patch.start()
        self.addCleanup(self.registry_patch.stop)
        self.client = TestClient(create_app())

    def scan(self):
        def metadata(paths, *args, **kwargs):
            return {path: self.observation if path == self.new else
                    {"status": "absent", "asset_id": None, "schema": None, "reason": None} for path in paths}
        with patch("library_manager.studio_library_scan._metadata_read", side_effect=metadata):
            response = self.client.post("/studio/library-scans?profile=fixture",
                                        json={"root_id": "demo", "folder": "", "recursive": True})
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()["data"]
            deadline = time.monotonic() + 30
            while job["status"] in ("queued", "running") and time.monotonic() < deadline:
                time.sleep(0.01)
                job = self.client.get(f'/studio/library-scans/{job["scan_id"]}?profile=fixture').json()["data"]
            self.assertEqual(job["status"], "complete", job)
        data = self.client.get(f'/studio/library-scans/{job["scan_id"]}/results?profile=fixture').json()["data"]
        candidate = next(row for row in data["items"] if row.get("file_id") == self.file_id
                         and row["classification"] in ("potentially_moved", "potentially_renamed"))
        return job["scan_id"], candidate

    def preview(self, scan_id, index):
        with patch("library_manager.studio_reconciliation_preview.read_embedded_uuid", return_value=self.observation):
            response = self.client.post(f"/studio/library-scans/{scan_id}/preview?profile=fixture", json={"indices": [index]})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def test_scan_and_reconciliation_preview_preserve_catalog_and_media(self):
        scan_id, candidate = self.scan()
        preview = self.preview(scan_id, candidate["index"])
        self.assertEqual(preview["status"], "ready", preview)
        self.assertEqual(len(preview["preview_digest"]), 64)
        self.assertFalse(preview["apply_enabled"])
        repair = preview["manifest"]["repairs"][0]
        self.assertEqual(repair["file_id"], self.file_id)
        self.assertEqual(repair["asset_id"], self.uid)
        self.assertEqual(repair["sha256"], hashlib.sha256(self.before_media).hexdigest())
        self.assertEqual(self.db_path.read_bytes(), self.before_db)
        self.assertEqual(self.new.read_bytes(), self.before_media)
        self.assertFalse(self.old.exists())
        # Profile and origin boundaries apply to the nested scan endpoints.
        self.assertEqual(self.client.get(f"/studio/library-scans/{scan_id}?profile=production").status_code, 404)
        self.assertEqual(self.client.get(f"/studio/library-scans/{scan_id}?profile=fixture",
                                         headers={"Origin": "https://other.invalid"}).status_code, 403)
        self.assertEqual(self.client.post(f"/studio/library-scans/{scan_id}/preview?profile=fixture",
                                          json={"indices": [candidate["index"]] * 2}).status_code, 422)

    def test_stale_destination_bytes_and_reappearing_source_are_blocked(self):
        scan_id, candidate = self.scan()
        self.new.write_bytes(self.before_media + b"changed")
        changed = self.preview(scan_id, candidate["index"])
        self.assertEqual(changed["status"], "blocked", changed)
        self.assertIsNone(changed["manifest"])
        self.new.write_bytes(self.before_media)
        self.old.write_bytes(self.before_media)
        copied = self.preview(scan_id, candidate["index"])
        self.assertEqual(copied["status"], "blocked", copied)
        self.assertEqual(self.db_path.read_bytes(), self.before_db)

    def test_scan_cancel_and_partial_results_cannot_preview(self):
        started = threading.Event()
        def slow_scan(scanner, *args, cancelled, progress, **kwargs):
            progress({"phase": "inventory", "scanned_files": 1})
            started.set()
            while not cancelled():
                time.sleep(0.005)
            return {"summary": {"complete": False, "cancelled": True, "counts": {}}, "results": []}
        with patch("library_manager.studio_scan_jobs.LibraryScanner.scan", autospec=True, side_effect=slow_scan):
            response = self.client.post("/studio/library-scans?profile=fixture", json={})
            scan_id = response.json()["data"]["scan_id"]
            self.assertTrue(started.wait(5))
            second = self.client.post("/studio/library-scans?profile=fixture", json={})
            self.assertEqual(second.status_code, 409)
            self.assertEqual(self.client.post(f"/studio/library-scans/{scan_id}/cancel?profile=fixture").status_code, 200)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                result = self.client.get(f"/studio/library-scans/{scan_id}?profile=fixture").json()["data"]
                if result["status"] == "cancelled":
                    break
                time.sleep(0.01)
            self.assertEqual(result["status"], "cancelled")
            self.assertEqual(self.client.get(f"/studio/library-scans/{scan_id}/results?profile=fixture").status_code, 200)
            self.assertEqual(self.client.post(f"/studio/library-scans/{scan_id}/preview?profile=fixture",
                                              json={"indices": [0]}).status_code, 409)

    def test_changed_catalog_generation_blocks_stale_preview(self):
        scan_id, candidate = self.scan()
        before = catalog_state(ReadOnlySQLite(self.db_path))
        with patch("library_manager.studio_reconciliation_preview.catalog_state",
                   return_value=dict(before, generation=before["generation"] + 1)):
            result = self.preview(scan_id, candidate["index"])
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["manifest"])


if __name__ == "__main__":
    unittest.main()
