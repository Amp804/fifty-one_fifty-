"""Fixture-only Studio manual scan regressions."""
from __future__ import annotations

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from library_manager.asset_identity import insert_asset_identity, install_asset_identity_schema, retire_asset_identity
from library_manager.config import AppConfig, LibraryRootConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.studio_library_scan import LibraryScanner


UUID1 = "e719dad6-3182-4940-a472-62c21f167b80"
UUID2 = "a88846ac-8bd2-4fdf-982f-088b733092ab"
UUID3 = "bfaefa0b-76a0-4cef-ae98-55780bdca8dc"


class LibraryScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "photos"
        self.other = self.base / "other"
        self.root.mkdir()
        self.other.mkdir()
        self.db_path = self.base / "fixture.sqlite"
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.executescript("""
                CREATE TABLE roots(root_name TEXT PRIMARY KEY, path TEXT, enabled INTEGER, role TEXT);
                CREATE TABLE files(file_id INTEGER PRIMARY KEY, root_name TEXT NOT NULL, relative_path TEXT NOT NULL,
                    path TEXT NOT NULL, filename TEXT NOT NULL, original_filename TEXT, size_bytes INTEGER, mtime_ns INTEGER);
                CREATE UNIQUE INDEX idx_files_path_identity ON files(path COLLATE BINARY);
                CREATE INDEX idx_files_filename ON files(filename COLLATE NOCASE);
                CREATE TABLE asset_hashes(file_id INTEGER, hash_algorithm TEXT, content_hash TEXT, status TEXT);
                CREATE INDEX idx_hash_digest ON asset_hashes(content_hash);
                CREATE INDEX idx_hash_file ON asset_hashes(file_id);
            """)
            connection.executemany("INSERT INTO roots VALUES (?, ?, 1, 'library')",
                                   [("first_db", str(self.root)), ("other_db", str(self.other))])
            connection.commit()
            install_asset_identity_schema(connection)
        self.config = AppConfig(library_roots=[
            LibraryRootConfig("first", "First", self.root, "first_db"),
            LibraryRootConfig("other", "Other", self.other, "other_db"),
        ])
        self.scanner = LibraryScanner(ReadOnlySQLite(self.db_path), self.config)
        self.metadata = {}
        self.progress = []
        self.metadata_patch = patch("library_manager.studio_library_scan._metadata_read", side_effect=self._read_metadata)
        self.metadata_patch.start()
        self.addCleanup(self.metadata_patch.stop)

    def _read_metadata(self, paths, *args, **kwargs):
        return {path: self.metadata.get(path.name, {"asset_id": None, "status": "absent", "schema": None})
                for path in paths}

    def file(self, relative, content, root=None):
        path = (root or self.root).joinpath(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def register(self, file_id, relative, content, asset, root=None, original=None):
        physical_root = root or self.root
        path = self.file(relative, content, physical_root)
        root_name = "first_db" if physical_root == self.root else "other_db"
        facts = path.stat()
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                file_id, root_name, relative.replace("/", "\\"), str(path), path.name, original,
                facts.st_size, facts.st_mtime_ns,
            ))
            insert_asset_identity(connection, file_id, asset_id_factory=lambda: asset, assignment_source="fixture")
            connection.execute("INSERT INTO asset_hashes VALUES (?, 'sha256', ?, 'ok')",
                               (file_id, hashlib.sha256(content).hexdigest()))
        return path

    def scan(self, root_id=None, folder="", recursive=True, cancelled=lambda: False):
        return self.scanner.scan(root_id, folder, recursive, cancelled=cancelled, progress=self.progress.append)

    def assert_state(self, result, classification, relative):
        matches = [row for row in result["results"] if row["classification"] == classification
                   and row["relative_path"].replace("\\", "/") == relative]
        self.assertEqual(len(matches), 1, result)
        return matches[0]

    def test_moved_renamed_and_copied(self):
        one = self.register(1, "source/photo.jpg", b"moved bytes", UUID1)
        two = self.register(2, "source/old.jpg", b"renamed bytes", UUID2)
        self.register(3, "source/copy.jpg", b"duplicate bytes", UUID3)
        dest = self.root / "new"
        dest.mkdir()
        one.rename(dest / f"{UUID1}.jpg")
        two.rename(two.with_name("renamed.jpg"))
        self.file("new/copy.jpg", b"duplicate bytes")
        result = self.scan()
        move = self.assert_state(result, "potentially_moved", f"new/{UUID1}.jpg")
        self.assertEqual(move["old_relative_path"], "source\\photo.jpg")
        self.assertEqual(move["evidence"]["asset_id"], UUID1)
        self.assertEqual(move["evidence"]["sha256"], move["evidence"]["database_sha256"])
        self.assert_state(result, "potentially_renamed", "source/renamed.jpg")
        self.assert_state(result, "duplicate", "new/copy.jpg")
        self.assertEqual(result["summary"]["counts"]["missing"], 0)
        self.assertEqual(result["summary"]["counts"]["unchanged"], 1)

    def test_cross_root_and_out_of_scope_copy(self):
        original = self.register(1, "a.jpg", b"cross root", UUID1, root=self.other)
        self.file("copy.jpg", b"cross root")
        copy = self.scan("first")
        self.assert_state(copy, "duplicate", "copy.jpg")
        original.unlink()
        partial = self.scan("first")
        self.assert_state(partial, "potentially_moved", "copy.jpg")
        self.assertEqual(partial["summary"]["counts"]["missing"], 0)
        full = self.scan()
        self.assert_state(full, "potentially_moved", "copy.jpg")

    def test_filename_ambiguity_and_uuid_conflicts(self):
        self.register(1, "one/same.jpg", b"left", UUID1)
        self.register(2, "two/same.jpg", b"right", UUID2)
        self.file("three/same.jpg", b"right")
        self.file(f"{UUID1}.jpg", b"right")
        self.file(f"{UUID2}.jpg", b"wrong bytes")
        result = self.scan()
        self.assert_state(result, "duplicate", "three/same.jpg")
        self.assert_state(result, "identity_conflict", f"{UUID1}.jpg")
        self.assert_state(result, "identity_conflict", f"{UUID2}.jpg")

    def test_modified_metadata_suspicion_and_extensionless(self):
        path = self.register(1, "photo.jpg", b"original", UUID1)
        path.write_bytes(b"changed metadata")
        self.metadata[path.name] = {"asset_id": UUID1, "schema": "file_record_uuid.v1", "status": "present"}
        path2 = self.register(2, "other.jpg", b"old content", UUID2)
        path2.write_bytes(b"replacement")
        self.register(3, "registered", b"extensionless", UUID3)
        self.file("newimage", b"\xff\xd8\xff extensionless")
        self.file("notphoto", b"hello")
        result = self.scan()
        row = self.assert_state(result, "suspected_metadata_only", "photo.jpg")
        self.assertFalse(row["evidence"]["pixel_identity_verified"])
        self.assert_state(result, "modified", "other.jpg")
        self.assert_state(result, "new", "newimage")
        self.assertEqual(result["summary"]["counts"]["unchanged"], 1)
        self.assertEqual(result["summary"]["counts"]["new"], 1)

    def test_partial_nonrecursive_missing_boundaries(self):
        self.register(1, "a/first.jpg", b"first", UUID1).unlink()
        self.register(2, "a/sub/second.jpg", b"second", UUID2).unlink()
        self.register(3, "ab/third.jpg", b"third", UUID3).unlink()
        result = self.scan("first", "a", False)
        self.assert_state(result, "missing", "a/first.jpg")
        self.assertEqual(result["summary"]["counts"]["missing"], 1)
        result = self.scan("first", "a", True)
        self.assert_state(result, "missing", "a/sub/second.jpg")
        self.assertEqual(result["summary"]["counts"]["missing"], 2)

    def test_inaccessible_and_interrupted(self):
        path = self.register(1, "sub/photo.jpg", b"lost location", UUID1)
        path.unlink()
        self.other.rmdir()
        result = self.scan()
        self.assertEqual(result["summary"]["counts"]["inaccessible"], 1)
        self.assertFalse(result["summary"]["complete"])
        self.assert_state(result, "missing", "sub/photo.jpg")
        cancelled = self.scan(cancelled=lambda: True)
        self.assertTrue(cancelled["summary"]["cancelled"])
        self.assertEqual(cancelled["summary"]["counts"]["missing"], 0)

    def test_protected_directory_and_overlapping_container(self):
        self.file("backup/protected.jpg", b"protected")
        self.config.library_roots.append(LibraryRootConfig("container", "Container", self.base))
        result = self.scan()
        self.assertEqual(result["summary"]["counts"]["new"], 0)
        self.assertTrue(any(row.get("skipped") for row in result["summary"]["coverage"]))

    def test_same_stat_uuid_names_verify_authoritative_owner(self):
        self.register(1, f"{UUID1}.jpg", b"correct claim", UUID1)
        self.register(2, f"{UUID1}.png", b"wrong claim", UUID2)
        result = self.scan()
        self.assertEqual(result["summary"]["counts"]["unchanged"], 1)
        self.assert_state(result, "identity_conflict", f"{UUID1}.png")
        self.assertEqual(result["summary"]["counters"]["hashed_files"], 1)

    def test_unknown_source_and_reappearing_missing_path(self):
        outside = self.register(1, "a.jpg", b"unavailable source", UUID1, root=self.other)
        outside.unlink()
        self.other.rmdir()
        self.file("copy.jpg", b"unavailable source")
        result = self.scan("first")
        self.assert_state(result, "ambiguous", "copy.jpg")
        self.assertEqual(result["summary"]["counts"]["missing"], 0)
        self.register(2, "missing1.jpg", b"first absent", UUID2).unlink()
        old = self.register(3, "missing2.jpg", b"second reappears", UUID3)
        old.unlink()
        def progress(row):
            if row["phase"] == "classifying":
                old.write_bytes(b"second reappears")
        result = self.scanner.scan("first", cancelled=lambda: False, progress=progress)
        self.assertEqual(result["summary"]["counts"]["missing"], 0)
        self.assertFalse(result["summary"]["complete"])

    def test_scope_escaping_and_legacy_missing_mtime(self):
        self.register(1, "literal_%!/first.jpg", b"left", UUID1)
        self.register(2, "literal_ab!/second.jpg", b"right", UUID2).unlink()
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("UPDATE files SET mtime_ns = NULL WHERE file_id = 1")
        result = self.scan("first", "literal_%!")
        self.assertEqual(result["summary"]["counts"]["unchanged"], 1)
        self.assertEqual(result["summary"]["counts"]["missing"], 0)
        self.assertEqual(result["summary"]["counters"]["unchanged_size_only"], 1)

    def test_retired_uuid_claim_discovered_only_in_embedded_metadata(self):
        self.register(1, "previous.jpg", b"prior content", UUID1)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE")
            retire_asset_identity(connection, 1, expected_asset_id=UUID1,
                                  retirement_action="file_retirement", retirement_source="fixture",
                                  retirement_reason="synthetic retired UUID")
        self.file("new.jpg", b"other content")
        self.metadata["new.jpg"] = {"status": "present", "asset_id": UUID1, "schema": "file_record_uuid.v1"}
        self.assert_state(self.scan(), "identity_conflict", "new.jpg")

    def test_duplicate_destinations_are_ambiguous(self):
        old = self.register(1, "source.jpg", b"multiple destinations", UUID1)
        old.unlink()
        self.file("new.jpg", b"multiple destinations")
        self.file("other.jpg", b"multiple destinations")
        result = self.scan()
        self.assertEqual(result["summary"]["counts"]["potentially_renamed"], 0)
        self.assertEqual(result["summary"]["counts"]["ambiguous"], 2)
        self.assertEqual(result["summary"]["counts"]["missing"], 1)


if __name__ == "__main__":
    unittest.main()
