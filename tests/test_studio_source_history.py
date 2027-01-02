"""Source preservation using generated photos and isolated synthetic catalogs."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import unittest
from uuid import uuid4

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.source_history import SourceItem, bind_registered_item, capture, install_fixture_schema
from library_manager.source_registration import SourceHistoryConflict, _reject_pending_targets, plan_registration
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

    def seed_verified(self, names, first):
        self.preview.seed(names, first)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany("INSERT INTO asset_hashes(file_id,hash_algorithm,content_hash,status) "
                             "VALUES (?,'sha256',?,'ok')",
                             [(fid, sha256((self.preview.root / name).read_bytes()).hexdigest())
                              for fid, name in enumerate(names, first)])

    def test_preview_capture_register_and_reopen(self):
        from library_manager.config import load_config

        fixture = self.preview
        names = ["sample/first.jpg", "sample/unknown.jpg", "sample/nested/separate.jpg"]
        for name in names:
            fixture.add(name, name.encode())
        self.seed_verified(names[:1], 11000)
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
        self.seed_verified(names, 11000)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            install_fixture_schema(conn)
            rows = conn.execute("SELECT root_name,relative_path,files.size_bytes,mtime_ns,content_hash,file_id,asset_id "
                                "FROM files JOIN asset_identities USING(file_id) JOIN asset_hashes USING(file_id) "
                                "WHERE file_id>=11000 ORDER BY file_id")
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
                source_history_job_id="consolidate",
                requested_by="tester", reason="Verify preserved inventory on disposable files."))
        self.assertEqual(result["inserted_count"], 2, result)
        self.assertEqual(result["source_history"]["committed_links"], 2)
        self.assertEqual(result["source_history"]["mode"], "reconcile")
        with closing(sqlite3.connect(self.db)) as conn:
            ids = [r[0] for r in conn.execute(
                "SELECT l.file_id FROM source_links l JOIN source_items i ON i.id=l.item_id ORDER BY i.item_key")]
            self.assertEqual(len(ids), 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM source_inventories").fetchone()[0], 1)
        history = self.history(ids[0])
        self.assertEqual(history["origin"]["relative_path"], items[0].relative_path)
        self.assertEqual(history["items"][0]["relative_path"], items[1].relative_path)
        self.assertEqual(history["items"][0]["current_relative_path"], items[1].target_relative_path)
        self.assertEqual(history["items"][0]["file_id"], ids[1])

    def install_history(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            install_fixture_schema(conn)
            conn.commit()

    def register(self, **overrides):
        import os
        from unittest.mock import patch
        from library_manager.db.controlled_writer import ControlledSQLiteWriter
        from fastapi.testclient import TestClient
        from library_manager.api.writer_app import ACKNOWLEDGEMENT_ENV_VAR, ACKNOWLEDGEMENT_VALUE, create_app

        body = dict(root_id="ingest_root", folder="batch", compute_hashes=True, operation_id="source-apply",
                    requested_by="fixture", reason="Test guarded source preservation", sample_limit=1)
        body.update(overrides)
        if body.get("apply"):
            body["confirmation_token"] = self.preview.library.tok
        with patch.dict(os.environ, {ACKNOWLEDGEMENT_ENV_VAR: ACKNOWLEDGEMENT_VALUE}), patch(
            "library_manager.ingestion_registration.ControlledSQLiteWriter", ControlledSQLiteWriter
        ):
            with TestClient(create_app()) as writer:
                response = writer.post("/ingestion/register?profile=fixture", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def inventory_rows(self, operation_id):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(
                "SELECT j.*,i.*,l.* FROM source_inventories j JOIN source_items i USING(job_id) "
                "LEFT JOIN source_links l ON l.item_id=i.id WHERE j.job_id=? ORDER BY i.item_key",
                ("registration:" + operation_id,),
            ).fetchall()

    def capture_batch(self, operation_id):
        review = self.register(operation_id=operation_id)
        self.assertEqual(review["status"], "ok", review["blocked_reasons"])
        return self.register(operation_id=operation_id, apply=True,
                             preview_digest=review["registration_preview_digest"])

    def test_deferred_observations_do_not_reserve_future_registration(self):
        self.install_history()
        deferred = self.preview.add("batch/deferred.jpg", b"held")
        twin = self.preview.add("batch/twin.jpg", b"held")
        self.preview.add("batch/first.jpg", b"registered first")
        self.assertEqual(self.capture_batch("first")["inserted_count"], 1)
        first = self.inventory_rows("first")
        self.assertEqual(len(first), 3)

        self.preview.add("batch/second.jpg", b"registered second")
        self.assertEqual(self.capture_batch("second")["inserted_count"], 1)
        second = self.inventory_rows("second")
        self.assertEqual(len(second), 4)
        twin.unlink()
        self.assertTrue(deferred.exists())

        review = self.register(operation_id="later")
        self.assertEqual(review["status"], "ok", review["blocked_reasons"])
        self.assertEqual(self.register(operation_id="later", source_history_job_id="registration:first")
                         ["status"], "blocked")
        result = self.capture_batch("later")
        self.assertEqual(result["inserted_count"], 1)
        self.assertEqual(self.inventory_rows("first"), first)
        self.assertEqual(self.inventory_rows("second"), second)
        self.assertEqual(self.history(result["inserted_file_ids"][0])["origin"]["relative_path"],
                         r"batch\deferred.jpg")
        later = self.inventory_rows("later")
        self.assertTrue(self.capture_batch("later")["applied_noop"])
        self.assertEqual(self.inventory_rows("later"), later)

    def test_changed_deferred_content_gets_only_a_new_link_after_retry(self):
        from unittest.mock import patch

        self.install_history()
        deferred = self.preview.add("batch/deferred.jpg", b"held")
        self.preview.add("batch/twin.jpg", b"held")
        self.preview.add("batch/first.jpg", b"registered first")
        first = self.capture_batch("first")
        self.assertEqual(first["inserted_count"], 1)
        original = self.inventory_rows("first")

        stamp = deferred.stat()
        self.preview.add("batch/deferred.jpg", b"new!")
        os.utime(deferred, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        accepted = first["inserted_id_pairs"][0]
        review = self.register(operation_id="later")
        self.assertEqual(review["status"], "ok", review["blocked_reasons"])
        with patch("library_manager.source_history.bind_registered_item", side_effect=ValueError("interrupted")):
            failure = self.register(operation_id="later", apply=True,
                                    preview_digest=review["registration_preview_digest"])
        self.assertTrue(failure["rollback_proven"], failure["blocked_reasons"])
        self.assertEqual(self.inventory_rows("later"), [])
        self.assertEqual(self.inventory_rows("first"), original)

        applied = self.capture_batch("later")
        self.assertEqual(applied["inserted_count"], 2)
        self.assertNotIn(accepted, applied["inserted_id_pairs"])
        self.assertEqual(self.inventory_rows("first"), original)
        with closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute(
                "SELECT i.sha256,l.file_id,l.asset_id FROM source_items i LEFT JOIN source_links l ON i.id=l.item_id "
                "WHERE i.relative_path=? ORDER BY i.id", (r"batch\deferred.jpg",),
            ).fetchall()
            self.assertEqual(conn.execute("SELECT asset_id FROM asset_identities WHERE file_id=?",
                                          (accepted["file_id"],)).fetchone(), (accepted["asset_id"],))
        self.assertEqual(rows[0], (sha256(b"\xff\xd8\xffheld").hexdigest(), None, None))
        self.assertEqual(rows[1][0], sha256(deferred.read_bytes()).hexdigest())
        self.assertIn(dict(file_id=rows[1][1], asset_id=rows[1][2]), applied["inserted_id_pairs"])

    def test_legacy_in_place_manifest_proves_observations_without_rewriting_them(self):
        from unittest.mock import patch
        from library_manager import source_history

        self.install_history()
        self.preview.add("batch/existing.jpg", b"existing")
        self.seed_verified(["batch/existing.jpg"], 11000)
        self.preview.add("batch/new.jpg", b"new")
        self.preview.add("batch/deferred.jpg", b"duplicate")
        twin = self.preview.add("batch/twin.jpg", b"duplicate")
        with patch.object(source_history, "INVENTORY_POLICY", source_history.LEGACY_POLICY):
            self.assertEqual(self.capture_batch("legacy")["inserted_count"], 1)
        legacy = self.inventory_rows("legacy")
        twin.unlink()
        result = self.capture_batch("later")
        self.assertEqual(result["inserted_count"], 1)
        self.assertEqual(self.inventory_rows("legacy"), legacy)

    def test_legacy_inventory_seal_remains_readable(self):
        from unittest.mock import patch
        from library_manager import source_history

        self.install_history()
        item = SourceItem("ingest_root", r"batch\deferred.jpg", 4, 1, sha256(b"held").hexdigest())
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            with patch.object(source_history, "INVENTORY_POLICY", source_history.LEGACY_POLICY):
                capture(conn, "legacy", [item], root_names=self.roots)
            evidence = source_history.inventory_evidence("legacy", [item], self.roots,
                                                        policy=source_history.LEGACY_POLICY)
            del evidence["policy"]  # Existing prepared moves do not carry the policy key.
            seal, links = source_history.read_inventory_evidence(conn, evidence)
            self.assertEqual(links, [])
            self.assertEqual(source_history.read_inventory_evidence(conn, dict(evidence, records=seal)), (seal, []))

    def test_same_path_explicit_and_ambiguous_legacy_destinations_stay_protected(self):
        from unittest.mock import patch
        from library_manager import source_history

        self.install_history()
        first = self.preview.add("legacy/photo.jpg", b"legacy")
        second = self.preview.add("current/photo.jpg", b"current")

        def planned(path):
            relative = str(path.relative_to(self.preview.root))
            return SourceItem("ingest_root", relative, path.stat().st_size, path.stat().st_mtime_ns,
                              sha256(path.read_bytes()).hexdigest(), target_root_id="ingest_root",
                              target_relative_path=relative)

        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            with patch.object(source_history, "INVENTORY_POLICY", source_history.LEGACY_POLICY):
                capture(conn, "registration:legacy", [planned(first)], root_names=self.roots)
            capture(conn, "registration:current", [planned(second)], root_names=self.roots)
            conn.commit()
            conn.row_factory = sqlite3.Row
            with self.assertRaisesRegex(SourceHistoryConflict, "ambiguous intent"):
                _reject_pending_targets(conn, "ingest_root", self.roots["ingest_root"], [r"LEGACY\PHOTO.JPG"])
        self.assertIn("ambiguous intent", str(self.register(folder="legacy")["blocked_reasons"]))
        ambiguous = self.register(folder="legacy", source_history_job_id="registration:legacy")
        self.assertIn("does not establish", str(ambiguous["blocked_reasons"]))
        self.assertIn("pending source evidence", str(self.register(folder="current")["blocked_reasons"]))
        request = dict(folder="current", source_history_job_id="registration:current")
        review = self.register(**request)
        self.assertEqual(review["status"], "ok", review["blocked_reasons"])
        applied = self.register(**request, apply=True, preview_digest=review["registration_preview_digest"])
        self.assertEqual(applied["source_history"]["committed_links"], 1)
        self.assertEqual(self.inventory_rows("legacy")[0][-4:], (None, None, None, None))

    def test_atomic_capture_existing_new_and_deferred(self):
        self.install_history()
        self.preview.add("batch/first.jpg", b"front")
        self.preview.add("batch/second.jpg", b"back")
        self.preview.add("batch/third.jpg", b"side")
        self.preview.library._write_bytes("batch/hold.mp4", b"video")
        self.seed_verified(["batch/first.jpg"], 11000)
        before = self.preview.snapshot()
        review = self.register()
        self.assertEqual(review["source_history"]["planned_links"], 2, review["blocked_reasons"])
        self.assertEqual(self.preview.snapshot(), before)
        result = self.register(apply=True, preview_digest=review["registration_preview_digest"])
        self.assertEqual(result["inserted_count"], 2, result["blocked_reasons"])
        self.assertEqual(result["source_history"]["committed_links"], 2)
        self.assertEqual(result["query_counts"]["transaction_insert"], 14)
        history = self.history(11000)
        self.assertEqual(len(history["items"]), 3)
        self.assertEqual(sorted(i["status"] for i in history["items"]), ["available", "available", "unregistered"])
        self.assertEqual({i["file_id"] for i in history["items"] if i["file_id"]}, set(result["inserted_file_ids"]))
        repeat = self.register()
        retry = self.register(apply=True, preview_digest=repeat["registration_preview_digest"])
        self.assertTrue(retry["applied_noop"])
        self.assertFalse(retry["database_written"])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM source_inventories").fetchone()[0], 1)

    def test_registration_requires_catalog_hash_for_existing_companion(self):
        self.install_history()
        original = self.preview.add("batch/existing.jpg", b"original")
        self.preview.seed(["batch/existing.jpg"], 11000)
        self.preview.add("batch/new.jpg", b"new")
        stamp = original.stat()
        digest = sha256(original.read_bytes()).hexdigest()

        def snapshot():
            with closing(sqlite3.connect(self.db)) as conn:
                return tuple(conn.iterdump())

        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE companion_notes(file_id INTEGER REFERENCES files, note TEXT)")
            conn.execute("INSERT INTO companion_notes VALUES (11000, 'keep this association')")
        before = snapshot()
        with self.subTest(evidence="missing"):
            self.assertEqual(self.register()["status"], "blocked")
            self.assertEqual(snapshot(), before)

        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO asset_hashes(file_id,hash_algorithm,content_hash,status) "
                         "VALUES (11000,'sha256',?,'ok')", (digest,))
        valid = self.register()
        self.assertEqual(valid["status"], "ok", valid["blocked_reasons"])
        before = snapshot()
        current = original.read_bytes()
        original.write_bytes(current[:-1] + b"X")
        os.utime(original, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual((original.stat().st_size, original.stat().st_mtime_ns),
                         (stamp.st_size, stamp.st_mtime_ns))
        with self.subTest(evidence="conflicting"):
            # A fresh preview must reject the replacement even without an earlier review digest.
            rejected = self.register()
            self.assertEqual(rejected["status"], "blocked", rejected["blocked_reasons"])
            self.assertEqual(snapshot(), before)
        applied = self.register(apply=True, preview_digest=valid["registration_preview_digest"])
        self.assertFalse(applied["database_written"])
        self.assertEqual(snapshot(), before)

        original.write_bytes(current)
        os.utime(original, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        fresh = self.register()
        result = self.register(apply=True, preview_digest=fresh["registration_preview_digest"])
        self.assertEqual(result["inserted_count"], 1, result["blocked_reasons"])
        self.assertIsNotNone(self.history(11000)["origin"])

    def test_partial_link_failure_rolls_back_entire_registration(self):
        from unittest.mock import patch

        self.install_history()
        for index in (1, 2):
            self.preview.add(f"batch/new{index}.jpg", str(index).encode())
        review = self.register()
        tables = ("files", "asset_identities", "source_items", "source_inventories", "source_links")

        def counts():
            with closing(sqlite3.connect(self.db)) as conn:
                return [conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables]

        before = counts()
        calls = []

        def fail_second(*args, **kwargs):
            calls.append(kwargs["file_id"])
            if len(calls) == 2:
                raise ValueError("Synthetic link failure")
            return bind_registered_item(*args, **kwargs)

        with patch("library_manager.source_history.bind_registered_item", side_effect=fail_second):
            result = self.register(apply=True, preview_digest=review["registration_preview_digest"])
        self.assertEqual(len(calls), 2, result["blocked_reasons"])
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        self.assertTrue(result["write_transaction_executed"])
        self.assertTrue(result["rollback_proven"])
        self.assertEqual(result["source_history"]["committed_links"], 0)
        self.assertEqual(counts(), before)
        retry = self.register()
        result = self.register(apply=True, preview_digest=retry["registration_preview_digest"])
        self.assertEqual(result["source_history"]["committed_links"], 2)

    def test_explicit_job_and_schema_guards(self):
        self.preview.add("batch/new.jpg", b"front")
        missing = self.register(source_history_job_id="missing")
        self.assertEqual(missing["status"], "blocked")
        self.assertIn("not installed", str(missing["blocked_reasons"]))
        self.install_history()
        self.assertEqual(self.register(compute_hashes=False)["status"], "blocked")
        self.assertEqual(self.register(source_history_job_id="missing")["status"], "blocked")
        review = self.register()
        switched = self.register(apply=True, preview_digest=review["registration_preview_digest"],
                                 source_history_job_id="missing")
        self.assertFalse(switched["database_written"])
        self.assertFalse(switched["preview_digest_valid"])
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TRIGGER alter_history AFTER INSERT ON source_links BEGIN SELECT 1; END")
        self.assertEqual(self.register()["status"], "blocked")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TRIGGER alter_history")
            conn.execute("DROP TABLE source_links")
        self.assertEqual(self.register()["status"], "blocked")

    def test_pending_source_requires_exact_job_target_and_content(self):
        from hashlib import sha256
        from unittest.mock import patch
        from library_manager import source_history

        self.install_history()
        target = self.preview.add("batch/new.jpg", b"front")
        item = SourceItem("ingest_root", r"incoming\old.jpg", target.stat().st_size,
                          target.stat().st_mtime_ns, sha256(target.read_bytes()).hexdigest(),
                          target_root_id="ingest_root", target_relative_path=r"batch\new.jpg")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            with patch.object(source_history, "INVENTORY_POLICY", source_history.LEGACY_POLICY):
                capture(conn, "old-folder", [item], root_names=self.roots)
            capture(conn, "different-job", [replace(item, relative_path=r"other\old.jpg",
                                                   target_relative_path=r"batch\other.jpg")], root_names=self.roots)
            conn.commit()
        self.assertEqual(self.register()["status"], "blocked")
        review = self.register(source_history_job_id="old-folder")
        self.assertEqual(review["source_history"]["mode"], "reconcile")
        switched = self.register(source_history_job_id="different-job", apply=True,
                                 preview_digest=review["registration_preview_digest"])
        self.assertFalse(switched["preview_digest_valid"])
        self.assertFalse(switched["database_written"])
        target.write_bytes(b"X" * item.size_bytes)
        self.assertEqual(self.register(source_history_job_id="old-folder")["status"], "blocked")
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM source_links").fetchone()[0], 0)

    def stage_reservation(self, job_id, target):
        relative = str(target.relative_to(self.preview.root))
        item = SourceItem("ingest_root", r"incoming\original.jpg", target.stat().st_size,
                          target.stat().st_mtime_ns, sha256(target.read_bytes()).hexdigest(),
                          target_root_id="ingest_root", target_relative_path=relative)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            capture(conn, job_id, [item], root_names=self.roots)
        return item

    def test_explicit_registration_rejects_canonical_competition(self):
        self.install_history()
        path = "batch\\Café.jpg"
        for index, (destination, same_job) in enumerate((
            (path, False), ("BATCH\\CAFÉ.JPG", False), ("batch//./Café.jpg", False),
            ("batch\\Cafe\u0301.jpg", False), ("BATCH/Cafe\u0301.JPG", True), (path, True),
        )):
            with self.subTest(destination=destination, same_job=same_job):
                job_id = f"authorized-{index}"
                authorized = SourceItem("ingest_root", r"incoming\original.jpg", 4, 1, sha256(b"held").hexdigest(),
                                        target_root_id="ingest_root", target_relative_path=f"{index}\\{path}")
                competitor = replace(authorized, relative_path=r"incoming\other.jpg",
                                     target_relative_path=f"{index}\\{destination}")
                row = dict(relative_path=authorized.target_relative_path, _registration_sha256=authorized.sha256,
                           size_bytes=authorized.size_bytes)
                with closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    capture(conn, job_id, [authorized, competitor] if same_job else [authorized],
                            root_names=self.roots)
                    if not same_job:
                        capture(conn, f"competitor-{index}", [competitor], root_names=self.roots)
                reason = ("ambiguous registration destinations" if same_job and destination == path
                          else "competing pending source evidence")
                with self.assertRaisesRegex(SourceHistoryConflict, reason):
                    plan_registration(ReadOnlySQLite(self.db), operation_id="test", source_job_id=job_id,
                                      root_id="ingest_root", root_name=self.roots["ingest_root"],
                                      rows=[row], proposed=[row], compute_hashes=True)
                if same_job and destination != path:
                    both = [row, dict(row, relative_path=competitor.target_relative_path)]
                    with self.assertRaisesRegex(SourceHistoryConflict, "share a canonical path"):
                        plan_registration(ReadOnlySQLite(self.db), operation_id="test", source_job_id=job_id,
                                          root_id="ingest_root", root_name=self.roots["ingest_root"],
                                          rows=both, proposed=both, compute_hashes=True)

    @unittest.skipUnless(os.name == "nt", "Uses Windows case-insensitive filesystem lookup")
    def test_explicit_reconciliation_rejects_windows_filesystem_alias(self):
        self.install_history()
        target = self.preview.add("batch/Reserved.jpg", b"reserved")
        authorized = self.stage_reservation("registration:authorized", target)
        request = dict(source_history_job_id="registration:authorized")
        review = self.register(**request)
        self.assertEqual(review["status"], "ok", review["blocked_reasons"])
        alias = target.with_name("RESERVED.JPG")
        self.assertTrue(target.samefile(alias))
        competitor = self.stage_reservation("registration:competitor", alias)
        self.assertNotEqual(authorized.target_relative_path, competitor.target_relative_path)
        original = (self.inventory_rows("authorized"), self.inventory_rows("competitor"))

        fresh = self.register(**request)
        self.assertIn("competing pending source evidence", str(fresh["blocked_reasons"]))
        applied = self.register(**request, apply=True, preview_digest=review["registration_preview_digest"])
        self.assertIn("competing pending source evidence", str(applied["blocked_reasons"]))
        self.assertFalse(applied["database_written"])
        self.assertEqual((self.inventory_rows("authorized"), self.inventory_rows("competitor")), original)

    def test_explicit_reconciliation_rechecks_reservations_under_writer_lock(self):
        from unittest.mock import patch
        from library_manager import source_history
        from library_manager.db.controlled_writer import apply_registration

        self.install_history()
        target = self.preview.add("batch/new.jpg", b"reserved")
        item = self.stage_reservation("registration:authorized", target)
        observation = replace(item, relative_path=item.target_relative_path,
                              target_root_id=None, target_relative_path=None)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            capture(conn, "registration:observed", [observation], root_names=self.roots)
            with patch.object(source_history, "INVENTORY_POLICY", source_history.LEGACY_POLICY):
                capture(conn, "registration:legacy-observed", [observation], root_names=self.roots)
        observations = (self.inventory_rows("observed"), self.inventory_rows("legacy-observed"))
        request = dict(source_history_job_id="registration:authorized")
        review = self.register(**request)
        self.assertEqual(review["status"], "ok", review["blocked_reasons"])
        before = self.preview.snapshot()
        original = self.inventory_rows("authorized")

        def add_before_source_revalidation(conn, *args, **kwargs):
            self.assertTrue(conn.in_transaction)
            with closing(sqlite3.connect(self.db, timeout=0)) as other:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("BEGIN IMMEDIATE")
            capture(conn, "late", [replace(item, target_relative_path="BATCH/new.JPG")], root_names=self.roots)
            return apply_registration(conn, *args, **kwargs)

        with patch("library_manager.db.controlled_writer.apply_registration", side_effect=add_before_source_revalidation):
            result = self.register(**request, apply=True, preview_digest=review["registration_preview_digest"])
        self.assertIn("competing pending source evidence", str(result["blocked_reasons"]))
        self.assertTrue(result["rollback_proven"])
        self.assertFalse(result["database_written"])
        self.assertEqual(self.preview.snapshot(), before)
        self.assertEqual(self.inventory_rows("authorized"), original)

        result = self.register(**request, apply=True, preview_digest=review["registration_preview_digest"])
        self.assertEqual(result["source_history"]["committed_links"], 1)
        self.assertEqual((self.inventory_rows("observed"), self.inventory_rows("legacy-observed")), observations)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT registration_path FROM source_items WHERE job_id=?",
                                          ("registration:authorized",)).fetchall(),
                             [(item.target_relative_path,)])

    def test_large_pending_history_obeys_preview_and_writer_deadlines(self):
        from unittest.mock import patch
        from library_manager import source_registration
        from library_manager.db.controlled_writer import ControlledSQLiteWriter, apply_registration
        from library_manager.ingestion_registration import ControlledFileRegistrationService, IngestionRegistrationRequest

        self.install_history()
        target = self.preview.add("batch/new.jpg", b"reserved")
        item = self.stage_reservation("registration:authorized", target)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for job in range(4):
                capture(conn, f"bulk-{job}", [
                    replace(item, relative_path=fr"incoming\{index}.jpg",
                            target_relative_path=fr"unrelated\{job}\{index}.jpg")
                    for index in range(750)
                ], root_names=self.roots)

        request = IngestionRegistrationRequest(
            profile="fixture", root_id="ingest_root", folder="batch", compute_hashes=True,
            operation_id="source-apply", requested_by="fixture", reason="Test bounded reservation scanning",
            source_history_job_id="registration:authorized",
        )
        canonicalize = source_registration.canonicalize_relative_path
        now, visited, expire_during_scan = 0.0, 0, False

        def track_destination(path):
            nonlocal now, visited
            if path.startswith("unrelated\\"):
                visited += 1
                if expire_during_scan and visited == 25:
                    now = 1e9
            return canonicalize(path)

        def arm_writer_expiry(*args, **kwargs):
            nonlocal visited, expire_during_scan
            visited, expire_during_scan = 0, True
            return apply_registration(*args, **kwargs)

        def register(request):
            service = ControlledFileRegistrationService(ReadOnlySQLite(self.db), clock=lambda: now)
            return service.register(request)

        with patch.object(source_registration, "canonicalize_relative_path", side_effect=track_destination):
            review = register(request)
            self.assertEqual(review["status"], "ok", review["blocked_reasons"])
            self.assertEqual(visited, 3000)
            visited, expire_during_scan = 0, True
            timed_out = register(request)
            self.assertEqual(timed_out["failure_code"], "registration_deadline_exceeded")
            self.assertEqual(timed_out["failure_stage"], "source_history")
            self.assertEqual(visited, 25)

            before = self.preview.snapshot()
            now, expire_during_scan = 0.0, False
            fixture_key = self.preview.library.tok
            with patch("library_manager.ingestion_registration.ControlledSQLiteWriter", ControlledSQLiteWriter), patch(
                "library_manager.db.controlled_writer.apply_registration", side_effect=arm_writer_expiry
            ):
                timed_out = register(replace(request, apply=True, confirmation_token=fixture_key,
                                             preview_digest=review["registration_preview_digest"]))
            self.assertEqual(timed_out["failure_code"], "registration_deadline_exceeded")
            self.assertEqual(timed_out["failure_stage"], "source_history")
            self.assertEqual(visited, 25)
            self.assertFalse(timed_out["database_written"])
            self.assertEqual(self.preview.snapshot(), before)
            self.assertEqual(self.inventory_rows("authorized")[0][-4:], (None, None, None, None))

    def test_case_alias_cannot_claim_explicit_reservation(self):
        self.install_history()
        target = self.preview.add("photos/reserved.jpg", b"reserved")
        destination = r"Photos\Reserved.jpg"
        item = SourceItem("ingest_root", r"incoming\original.jpg", target.stat().st_size,
                          target.stat().st_mtime_ns, sha256(target.read_bytes()).hexdigest(),
                          target_root_id="ingest_root", target_relative_path=destination)
        job_id = "registration:reserved"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            capture(conn, job_id, [item], root_names=self.roots)
        original = self.inventory_rows("reserved")

        review = self.register(folder="photos")
        self.assertIn("pending source evidence", str(review["blocked_reasons"]))
        reconcile = self.register(folder="photos", source_history_job_id=job_id)
        self.assertIn("differs from its pending source entry", str(reconcile["blocked_reasons"]))
        self.assertEqual(self.inventory_rows("reserved"), original)

    def test_pending_reservation_compares_canonical_path_within_destination_root(self):
        self.install_history()
        roots = {**self.roots, "archive": "Archived Photos"}
        destination = "Photos//./Album\\Cafe\u0301.jpg"
        item = SourceItem("ingest_root", r"incoming\original.jpg", 4, 1, sha256(b"held").hexdigest(),
                          target_root_id="archive", target_relative_path=destination)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            capture(conn, "reserved", [item], root_names=roots)
            for path in (destination, "Photos/Album/Cafe\u0301.jpg", "Photos\\Album\\Café.jpg",
                         "PHOTOS\\album/café.JPG"):
                with self.subTest(path=path), self.assertRaisesRegex(SourceHistoryConflict, "pending source evidence"):
                    _reject_pending_targets(conn, "archive", roots["archive"], [path])

            equivalent = "Photos\\Album\\Café.jpg"
            _reject_pending_targets(conn, "ingest_root", roots["ingest_root"], [equivalent])
            _reject_pending_targets(conn, "archive", roots["archive"],
                                    [r"Photos\Album\Cafe.jpg", "Photos\\Other\\Café.jpg"])

    def test_companion_change_after_link_rolls_back_capture(self):
        from unittest.mock import patch

        self.install_history()
        companion = self.preview.add("batch/existing.jpg", b"existing")
        self.seed_verified(["batch/existing.jpg"], 11000)
        self.preview.add("batch/new.jpg", b"new")
        review = self.register()

        def change(*args, **kwargs):
            bind_registered_item(*args, **kwargs)
            companion.write_bytes(b"changed after preview")

        with patch("library_manager.source_history.bind_registered_item", side_effect=change):
            applied = self.register(apply=True, preview_digest=review["registration_preview_digest"])
        self.assertEqual(applied["status"], "blocked")
        self.assertIn("companion changed", str(applied["blocked_reasons"]))
        self.assertFalse(applied["database_written"])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM source_items").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM files WHERE filename='new.jpg'").fetchone()[0], 0)

    def test_staged_cli_review_and_failed_reconciliation_preserve_pending_item(self):
        from contextlib import redirect_stdout
        import hashlib
        import io
        import json
        from unittest.mock import patch
        from tools.register_ingestion import main

        self.install_history()
        target = self.preview.add("batch/new.jpg", b"test")
        item = SourceItem("ingest_root", r"incoming\alias.jpg", target.stat().st_size,
                          target.stat().st_mtime_ns, hashlib.sha256(target.read_bytes()).hexdigest(),
                          target_root_id="ingest_root", target_relative_path=r"batch\new.jpg")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            capture(conn, "staged", [item], root_names=self.roots)
            conn.commit()
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--profile", "fixture", "--root-id", "ingest_root", "--folder", "batch",
                         "--compute-hashes", "--summary", "--source-history-job-id", "staged",
                         "--operation-id", "source-apply", "--requested-by", "fixture", "--sample-limit", "1",
                         "--reason", "Test guarded source preservation"])
        self.assertEqual(code, 0, output.getvalue())
        review = json.loads(output.getvalue())
        self.assertEqual(review["source_history"]["job_id"], "staged")
        with patch("library_manager.source_history.bind_registered_item", side_effect=ValueError("interrupted")):
            blocked = self.register(source_history_job_id="staged", apply=True,
                                    preview_digest=review["registration_preview_digest"])
        self.assertTrue(blocked["rollback_proven"], blocked["blocked_reasons"])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM source_links").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT relative_path FROM source_items").fetchone()[0], item.relative_path)
        retry = self.register(source_history_job_id="staged")
        applied = self.register(source_history_job_id="staged", apply=True,
                                preview_digest=retry["registration_preview_digest"])
        self.assertEqual(applied["source_history"]["committed_links"], 1)

    def test_temporary_history_trigger_blocks_writer(self):
        from unittest.mock import patch
        from library_manager.db.controlled_writer import ControlledSQLiteWriter

        self.install_history()
        self.preview.add("batch/new.jpg", b"front")
        review = self.register()
        connect = ControlledSQLiteWriter._connect

        def temporary_trigger(writer):
            conn = connect(writer)
            conn.execute("CREATE TEMP TRIGGER extra AFTER INSERT ON main.source_links BEGIN SELECT 1; END")
            return conn

        with patch.object(ControlledSQLiteWriter, "_connect", temporary_trigger):
            result = self.register(apply=True, preview_digest=review["registration_preview_digest"])
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM source_inventories").fetchone()[0], 0)
