"""Synthetic Process Person integration tests. No production roots or model calls."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from library_manager.api import studio_person_preview as api
from library_manager.api.app import create_app
from library_manager.asset_identity import insert_asset_identity, new_asset_id
from library_manager import studio_person_preview as preview
from library_manager.studio_library_scan import _metadata_read
from library_manager.studio_scan_jobs import ScanJobRegistry
from tests import test_ingestion_registration as fixtures


def folder(name):
    return {"root_id": "ingest_root", "folder": name}


def request(*sources, target=None):
    return {"label": "Example", "sources": list(map(folder, sources)),
            "in_place": target is None, "destination": folder(target) if target else None}


def absent(paths):
    return {path: {"status": "absent"} for path in paths}


class PersonPreviewFixture(unittest.TestCase):
    def setUp(self):
        self.library = fixtures.IngestionRegistrationTests()
        self.library.setUp()
        self.addCleanup(self.library.tearDown)
        self.root = self.library.root
        self.enterContext(patch.object(api, "jobs", ScanJobRegistry()))
        self.enterContext(patch("library_manager.ingestion_registration.ControlledSQLiteWriter",
                                side_effect=AssertionError("Preview tried to construct a writer")))
        self.client = self.enterContext(TestClient(create_app()))
        self.url = "/studio/person-previews"

    def add(self, name, content):
        return self.library._write_bytes(name, b"\xff\xd8\xff" + content)

    def seed(self, names, first, *, asset_id_factory=new_asset_id):
        with closing(sqlite3.connect(self.library.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            for i, name in enumerate(names, first):
                path = self.root / name
                details = path.stat()
                self.library._insert_file(
                    conn, file_id=i, path=path, relative_path=str(path.relative_to(self.root)),
                    size_bytes=details.st_size, mtime_ns=details.st_mtime_ns, image_pixels=1000,
                    filename=path.name, role="identity_registry", phase="unknown", missing=False,
                )
                insert_asset_identity(conn, i, asset_id_factory=asset_id_factory,
                                      assignment_source="synthetic_registration_test_backfill")
            conn.commit()

    def start(self, body):
        res = self.client.post(self.url+"?profile=fixture", json=body)
        self.assertEqual(res.status_code, 200, res.text)
        return self.url+"/"+res.json()["data"]["scan_id"]

    def wait(self, url):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            job = self.client.get(url+"?profile=fixture").json()["data"]
            if job["status"] not in {"queued", "running"}:
                self.assertNotEqual(job["status"], "failed", job)
                self.assertTrue(job["read_only"])
                return job
            time.sleep(0.025)
        self.fail("Preview did not finish")

    def page(self, url, **params):
        response = self.client.get(url+"/results", params={"profile": "fixture", **params})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def snapshot(self):
        return {str(p): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
                for p in self.library.repo_root.rglob("*") if p.is_file()}


class PersonPreviewExifToolTests(PersonPreviewFixture):
    def image(self, name, color):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with Image.new("RGB", (16, 16), color) as image:
            image.save(path)
        return path

    def write_claim(self, executable, path, asset_id, schema):
        config = Path(__file__).resolve().parents[1] / "config" / "exiftool_library_identity.config"
        result = subprocess.run(
            [executable, "-config", str(config), "-charset", "filename=UTF8", "-overwrite_original",
             f"-XMP-LibraryIdentity:FileRecordUUID={asset_id}",
             f"-XMP-LibraryIdentity:IdentitySchema={schema}", "-@", "-"],
            input=f"{path}\n", encoding="utf-8", capture_output=True, timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_embedded_claims_and_unicode_path_are_read_only(self):
        executable = shutil.which(os.environ.get("LIBRARY_MANAGER_EXIFTOOL") or "exiftool")
        if executable is None:
            self.skipTest("ExifTool unavailable (LIBRARY_MANAGER_EXIFTOOL or PATH)")
        self.enterContext(patch.dict(os.environ, {"LIBRARY_MANAGER_EXIFTOOL": executable}))

        source = "portraits_\u6771\u4eac"
        absent_path = self.image(f"{source}/absent.jpg", "red")
        matching = self.image(f"{source}/Caf\u00e9.jpg", "green")
        conflicting = self.image(f"{source}/conflicting.jpg", "blue")
        malformed = self.image(f"{source}/malformed.jpg", "yellow")
        wrong_schema = self.image(f"{source}/wrong-schema.jpg", "purple")
        catalog_id = "fbf2b93e-17e4-4a4e-b98b-38ae9e6cac62"
        schema = "file_record_uuid.v1"
        for path, claim, version in (
            (matching, catalog_id, schema),
            (conflicting, catalog_id, schema),
            (malformed, "not-a-uuid", schema),
            (wrong_schema, catalog_id, "file_record_uuid.unknown"),
        ):
            self.write_claim(executable, path, claim, version)

        def relative(path):
            return str(path.relative_to(self.root))

        self.seed([relative(matching)], 10000, asset_id_factory=lambda: catalog_id)
        self.seed(list(map(relative, (conflicting, malformed, wrong_schema))), 10001)
        paths = [absent_path, matching, conflicting, malformed, wrong_schema]
        claims = _metadata_read(paths)
        self.assertEqual(
            {path: row["status"] for path, row in claims.items()},
            dict(zip(paths, ("absent", "present", "present", "conflict", "conflict"))),
            claims,
        )
        self.assertEqual(claims[matching]["asset_id"], catalog_id)
        self.assertEqual(claims[conflicting]["asset_id"], catalog_id)
        before = self.snapshot()

        url = self.start(request(source))
        job = self.wait(url)
        self.assertEqual(job["summary"]["counts"], {"eligible": 1, "registered": 1, "blocked": 3}, job)
        items = {row["relative_path"]: row for row in self.page(url)["items"]}
        self.assertEqual(items[relative(absent_path)]["classification"], "eligible")
        registered = items[relative(matching)]
        self.assertEqual(registered["classification"], "registered")
        self.assertEqual(registered["file_id"], 10000)
        self.assertEqual(registered["asset_id"], catalog_id)
        self.assertEqual(registered["location_uri"], matching.as_uri())
        for path, reason in (
            (conflicting, "Identity claim needs reconciliation with the catalog."),
            (malformed, "Invalid embedded UUID or identity schema"),
            (wrong_schema, "Invalid embedded UUID or identity schema"),
        ):
            with self.subTest(path=path.name):
                self.assertEqual(items[relative(path)]["classification"], "blocked")
                self.assertEqual(items[relative(path)]["reason"], reason)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(_metadata_read(paths), claims)

    def test_missing_exiftool_blocks_preview_without_writes(self):
        self.image("source/item.jpg", "orange")
        missing = self.library.repo_root / "missing-exiftool"
        before = self.snapshot()
        with patch.dict(os.environ, {"LIBRARY_MANAGER_EXIFTOOL": str(missing)}):
            url = self.start(request("source"))
            job = self.wait(url)
            self.assertEqual(job["summary"]["counts"], {"blocked": 1}, job)
            item, = self.page(url)["items"]
            self.assertEqual(item["classification"], "blocked")
            self.assertEqual(item["reason"], "ExifTool or repository identity configuration unavailable")
        self.assertEqual(self.snapshot(), before)


class PersonPreviewTests(PersonPreviewFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(preview, "_metadata_read", absent))

    def test_mixed_folder_and_repeat_preview_are_read_only(self):
        names = [f"sample/file{i}.jpg" for i in range(752)]
        for name in names:
            self.add(name, name.encode())
        for i in range(25):
            self.add(f"sample/duplicate{i}.jpg", f"pair-{i%12}".encode())
        for i in range(14):
            self.add(f"sample/wrong{i}.png", f"wrong-{i}".encode())
        for i in range(2):
            self.library._write_bytes(f"sample/video{i}.mp4", b"video")
        self.seed(names[:291], 10000)
        for expected in (291, 752):
            if expected == 752:
                self.seed(names[291:], 10291)
            before = self.snapshot()
            url = self.start(request("sample"))
            job = self.wait(url)
            self.assertEqual(job["status"], "complete", job)
            self.assertEqual(job["result_count"], 793)
            summary = job["summary"]
            self.assertEqual(summary["counts"].get("eligible", 0), 752-expected, summary)
            self.assertEqual(summary["counts"]["registered"], expected)
            self.assertEqual(summary["counts"]["deferred"], 41)
            self.assertEqual(summary["proposed_moves"], 0)
            self.assertEqual(summary["duplicates"], 25)
            self.assertEqual(self.page(url, classification="duplicate")["total"], 25)
            held = self.page(url, classification="deferred", limit=100)["items"]
            self.assertEqual(sum("signature" in item["reason"] for item in held), 14)
            self.assertEqual(sum("extension is not" in item["reason"] for item in held), 2)
            self.assertEqual(len(self.page(url, offset=780)["items"]), 13)
            first = self.page(url, classification="registered")["items"][0]
            self.assertTrue(first["asset_id"])
            self.assertNotIn(str(self.root), str(held))
            self.assertEqual(self.snapshot(), before)

    def test_sources_collisions_cross_scope_duplicates_and_destination(self):
        self.add("a/file.jpg", b"one")
        self.add("b/FILE.jpg", b"two")
        self.add("a/second.jpg", b"same")
        self.add("b/third.jpg", b"same")
        self.add("a/unique.jpg", b"three")
        self.add("out/unique.jpg", b"existing")
        self.add("out/unrelated.jpg", b"four")
        before = self.snapshot()
        url = self.start(request("a", "b", target="out"))
        job = self.wait(url)
        self.assertTrue(job["summary"]["provisional"])
        self.assertEqual(job["summary"]["counts"], {"blocked": 3, "deferred": 2}, job)
        self.assertEqual(job["summary"]["duplicates"], 2)
        self.assertEqual(self.page(url)["total"], 5)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_scope_and_write_options(self):
        for body in [request(""), request("."), request("../x"), request("C:\\test"),
                     request("backups"), request("nested", "other"), request("nested") | {"apply": True},
                     request("nested") | {"sources": [{"root_id": "unknown", "folder": "x"}]}]:
            self.assertEqual(self.client.post(self.url+"?profile=fixture", json=body).status_code, 422)
        for body in [request("nested", "NESTED", target="out"),
                     request("nested", target="nested/out"), request("absent")]:
            job = self.wait(self.start(body))
            self.assertEqual(job["status"], "partial")
            self.assertEqual(job["result_count"], 0)
        self.assertFalse((self.root/"nested"/"out").exists())

    def test_unicode_paths_and_conflicting_claims(self):
        self.add("images/Caf\u00e9.jpg", b"c")
        self.add("images/Cafe\u0301.jpg", b"d")
        job = self.wait(self.start(request("images")))
        self.assertEqual(job["summary"]["counts"], {"blocked": 2}, job)
        self.add("claims/ok.jpg", b"f")
        with patch.object(preview, "_metadata_read", lambda paths: {
            p: {"status": "present", "asset_id": "unrecognized"} for p in paths
        }):
            url = self.start(request("claims"))
            self.wait(url)
            self.assertIn("reconciliation", self.page(url)["items"][0]["reason"])

    def test_stale_page_rejected_and_no_folder_created(self):
        path = self.add("source/item.jpg", b"one")
        url = self.start(request("source", target="new/destination"))
        summary = self.wait(url)["summary"]
        self.assertTrue(summary["create_folder"])
        self.assertFalse((self.root / "new").exists())
        self.assertEqual(self.page(url)["total"], 1)
        path.write_bytes(b"changed")
        res = self.client.get(url + "/results?profile=fixture")
        self.assertEqual(res.status_code, 409)
        self.assertIn("Refresh", res.json()["detail"])

    def test_relocated_root_preview_reads_discovery_path_and_rejects_replacement(self):
        legacy = self.add("source/item.jpg", b"original")
        self.seed(["source/item.jpg"], 10000)
        current_root = self.root.with_name("relocated")
        self.root.rename(current_root)
        current = current_root / "source" / legacy.name
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"decoy at the stored catalog path")
        config = json.loads(self.library.config_path.read_text(encoding="utf-8"))
        config["library_roots"][0].update(root_id="relocated_library", path=str(current_root))
        self.library.config_path.write_text(json.dumps(config), encoding="utf-8")
        selection = request("source")
        selection["sources"][0]["root_id"] = "relocated_library"

        before = self.snapshot()
        with patch.object(preview, "_metadata_read", side_effect=absent) as metadata:
            url = self.start(selection)
            job = self.wait(url)
            self.assertEqual(job["summary"]["counts"], {"registered": 1}, job)
            metadata.assert_called_once_with([current])
        item = self.page(url)["items"][0]
        self.assertEqual(item["file_id"], 10000)
        self.assertEqual(item["root_id"], "relocated_library")
        self.assertEqual(item["location_uri"], current.as_uri())
        self.assertEqual(self.snapshot(), before)

        details = current.stat()
        replacement = current_root / "replacement.jpg"
        replacement.write_bytes(current.read_bytes())
        os.utime(replacement, ns=(details.st_atime_ns, details.st_mtime_ns))
        replacement.replace(current)
        response = self.client.get(url + "/results?profile=fixture")
        self.assertEqual(response.status_code, 409, response.text)

    def test_cross_volume_and_inaccessible_file(self):
        self.add("source/item.jpg", b"one")
        resolve = preview.PersonPreview._resolve

        def other_device(worker, scope, destination=False):
            root, path, device, exists = resolve(worker, scope, destination)
            return root, path, device + int(destination), exists

        with patch.object(preview.PersonPreview, "_resolve", other_device):
            url = self.start(request("source", target="new"))
            self.wait(url)
            self.assertIn("Cross-volume", self.page(url)["items"][0]["reason"])
        with patch("library_manager.ingestion_preflight.IngestionPreflightService._before_file_retention",
                   side_effect=PermissionError):
            job = self.wait(self.start(request("source")))
            self.assertEqual(job["status"], "partial", job)
            self.assertEqual(job["summary"]["counts"].get("eligible", 0), 0)

    def test_cancel_cap_and_change(self):
        path = self.add("check/new.jpg", b"new")
        with patch.object(preview, "MAX_FILES", 0):
            job = self.wait(self.start(request("check")))
            self.assertEqual(job["status"], "partial", job)
        entered, release = threading.Event(), threading.Event()

        def pause(paths):
            entered.set()
            release.wait(10)
            return absent(paths)

        with patch.object(preview, "_metadata_read", pause):
            url = self.start(request("check"))
            try:
                self.assertTrue(entered.wait(10))
                self.assertEqual(self.client.get(url+"?profile=production").status_code, 404)
                self.assertEqual(self.client.get(url+"/results?profile=fixture").status_code, 409)
                self.assertEqual(self.client.post(url+"/cancel?profile=fixture").status_code, 200)
            finally:
                release.set()
            self.assertEqual(self.wait(url)["status"], "cancelled")

        def replace(paths):
            path.write_bytes(b"changed")
            return absent(paths)

        with patch.object(preview, "_metadata_read", replace):
            job = self.wait(self.start(request("check")))
            self.assertEqual(job["status"], "partial", job)
            self.assertIn("changed", job["error"])
