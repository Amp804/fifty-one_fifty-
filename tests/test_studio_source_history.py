"""Source preservation using generated photos and isolated synthetic catalogs."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import unittest
from uuid import uuid4

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.source_history import SourceItem, bind_registered_item, capture, install_fixture_schema
from library_manager.studio_person_preview import PersonPreview, Plan, Scope
from tests import test_studio_person_preview as preview_tests


class SourceHistoryTests(unittest.TestCase):
    def setUp(self):
        fixture = self.preview = preview_tests.PersonPreviewTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.db = fixture.library.db_path
        self.client = fixture.client
        self.roots = {"ingest_root": "ingest_root"}

    def history(self, fid, **params):
        result = self.client.get(f"/studio/files/{fid}/source-history", params={"profile": "fixture", **params})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["data"]

    def test_preview_capture_register_and_reopen(self):
        from library_manager.config import load_config

        fixture = self.preview
        names = ["sample/first.jpg", "sample/unknown.jpg", "sample/nested/separate.jpg"]
        for name in names:
            fixture.add(name, name.encode())
        fixture.seed(names[:1], 11000)
        before = fixture.snapshot()
        worker = PersonPreview(Plan("Example", (Scope("ingest_root", "sample"),), None, True),
                               load_config(), "fixture")
        with self.assertRaises(ValueError):
            worker.source_inventory()
        result = worker.run(ReadOnlySQLite(self.db), lambda: False, lambda _: None)
        self.assertEqual(result["summary"]["counts"], {"registered": 1, "eligible": 2})
        items = worker.source_inventory()
        by_name = {Path(i.relative_path).name: k for k, i in enumerate(items, 1)}
        key = by_name["unknown.jpg"]
        self.assertEqual(sorted(r["source_count"] for r in result["results"]), [1, 2, 2])
        self.assertNotIn(items[key-1].sha256, str(result["results"]))
        self.assertIsNone(self.history(11000)["origin"])
        self.assertEqual(before, fixture.snapshot())
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            install_fixture_schema(conn)
            capture(conn, "first", items, root_names=self.roots)
            capture(conn, "first", items, root_names=self.roots)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_items").fetchone()[0], 3)
            with self.assertRaises(ValueError):
                capture(conn, "first", items[::-1], root_names=self.roots)
            conn.commit()
        group = self.history(11000)
        self.assertEqual(len(group["items"]), 1)
        self.assertEqual(group["items"][0]["status"], "unregistered")
        self.assertIsNone(group["origin"]["downloaded_at"])
        self.assertNotIn(str(fixture.root), str(group))
        fixture.seed(names[1:2], 11001)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            uid = conn.execute("SELECT asset_id FROM asset_identities WHERE file_id=11001").fetchone()[0]
            link = dict(asset_id=uid, file_id=11001, verified_sha256=items[key-1].sha256,
                        database_root_name="ingest_root", registered_relative_path=items[key-1].relative_path)
            for change in (dict(asset_id=str(uuid4())), dict(verified_sha256="0"*64),
                           dict(registered_relative_path="wrong.jpg")):
                with self.assertRaises(ValueError):
                    bind_registered_item(conn, "first", key, **(link | change))
            bind_registered_item(conn, "first", key, **link)
            bind_registered_item(conn, "first", key, **link)
            with self.assertRaises(ValueError):
                bind_registered_item(conn, "first", key, **(link | dict(file_id=11000)))
            conn.commit()
        self.assertEqual(self.history(11001)["items"][0]["file_id"], 11000)
        self.assertEqual(self.history(11000)["items"][0]["file_id"], 11001)
        (fixture.root / names[1]).write_bytes(b"changed")
        self.assertEqual(self.history(11000)["items"][0]["status"], "unverified")
        with self.assertRaises(RuntimeError):
            worker.source_inventory()

    def test_events_are_explicit_and_membership_is_scoped(self):
        fixture = self.preview
        names = ["one.jpg", "two.jpg", "three.jpg", "other/four.jpg"]
        for name in names:
            fixture.add(name, b"same bytes")
        fixture.seed(names, 11000)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            install_fixture_schema(conn)
            rows = conn.execute("SELECT root_name,relative_path,size_bytes,mtime_ns,NULL,file_id,asset_id "
                                "FROM files JOIN asset_identities USING(file_id) WHERE file_id>=11000 ORDER BY file_id")
            items = [SourceItem(*row) for row in rows]
            for index in (0, 2, 3):
                items[index] = replace(items[index], download_event="event-a",
                                       downloaded_at="2026-12-01T08:30:00+00:00")
            with self.assertRaises(ValueError):
                capture(conn, "wrong", [items[0], replace(items[1], relative_path="../escape.jpg")],
                        root_names=self.roots)
            self.assertFalse(conn.execute("SELECT 1 FROM source_inventories").fetchone())
            capture(conn, "good", items, root_names=self.roots)
            conn.commit()
        self.assertEqual(self.history(11001)["items"], [])
        page = self.history(11000, limit=1)
        self.assertTrue(page["has_more"])
        self.assertTrue(page["items"][0]["same_download"])
        self.assertEqual(page["origin"]["download_event"], "event-a")
        self.assertEqual(self.history(11000, limit=1, offset=1)["items"][0]["file_id"], 11003)
        self.assertFalse(self.history(11000, limit=1, offset=1)["has_more"])
        self.assertEqual(self.client.get("/studio/files/11000/source-history?profile=fixture&limit=49").status_code, 422)

    def test_consolidated_pending_files_keep_original_group_after_registration(self):
        import hashlib
        from unittest.mock import patch
        from library_manager.config import load_config
        from library_manager.db.controlled_writer import ControlledSQLiteWriter
        from library_manager.ingestion_registration import IngestionRegistrationRequest

        fixture = self.preview
        first = fixture.add("incoming/alias_1.jpg", b"front")
        second = fixture.add("incoming/alias_2.jpg", b"back")
        worker = PersonPreview(Plan("Example", (Scope("ingest_root", "incoming"),),
                                    Scope("ingest_root", "reviewed"), True), load_config(), "fixture")
        worker.run(ReadOnlySQLite(self.db), lambda: False, lambda _: None)
        items = worker.source_inventory()
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            install_fixture_schema(conn)
            capture(conn, "consolidate", items, root_names=self.roots)
            conn.commit()
        # Simulate a later approved consolidation on generated media only.
        destination = fixture.root / "reviewed"
        destination.mkdir()
        for path in (first, second):
            path.rename(destination / path.name)
        first.parent.rmdir()
        confirmation = fixture.library.tok
        with patch("library_manager.ingestion_registration.ControlledSQLiteWriter", ControlledSQLiteWriter):
            result = fixture.library._register_preview_bound(IngestionRegistrationRequest(
                profile="fixture", root_id="ingest_root", folder="reviewed", compute_hashes=True,
                apply=True, confirmation_token=confirmation, operation_id="synthetic-history",
                requested_by="tester", reason="Verify preserved inventory on disposable files."))
        self.assertEqual(result["inserted_count"], 2, result)
        ids = []
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for key, item in enumerate(items, 1):
                fid, uid = conn.execute(
                    "SELECT file_id,asset_id FROM files JOIN asset_identities USING(file_id) "
                    "WHERE root_name=? AND relative_path=?", ("ingest_root", item.target_relative_path)).fetchone()
                digest = hashlib.sha256((fixture.root / item.target_relative_path).read_bytes()).hexdigest()
                bind_registered_item(conn, "consolidate", key, file_id=fid, asset_id=uid,
                                     database_root_name="ingest_root", verified_sha256=digest,
                                     registered_relative_path=item.target_relative_path)
                ids.append(fid)
            conn.commit()
        history = self.history(ids[0])
        self.assertEqual(history["origin"]["relative_path"], items[0].relative_path)
        self.assertEqual(history["items"][0]["relative_path"], items[1].relative_path)
        self.assertEqual(history["items"][0]["current_relative_path"], items[1].target_relative_path)
        self.assertEqual(history["items"][0]["file_id"], ids[1])
