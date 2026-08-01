from __future__ import annotations

from contextlib import closing
import hashlib
import os
import shutil
import sqlite3
import stat as stat_module
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from library_manager.asset_identity import (
    AssetIdentityMigrationRequiredError,
    insert_asset_identity,
    install_asset_identity_schema,
    is_valid_asset_id,
)
from library_manager.db.controlled_writer import ControlledExactHashWriter, ControlledSQLiteWriter
from library_manager.file_location import CurrentFileLocationError


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


def _install_and_backfill_test_identities(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "uq_test_files_path_binary ON files(path COLLATE BINARY)"
        )
        install_asset_identity_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        file_ids = [
            int(row[0])
            for row in conn.execute(
                """
                SELECT f.file_id
                FROM files AS f
                LEFT JOIN asset_identities AS ai ON ai.file_id = f.file_id
                WHERE ai.file_id IS NULL
                ORDER BY f.file_id
                """
            ).fetchall()
        ]
        for file_id in file_ids:
            insert_asset_identity(
                conn,
                file_id,
                assignment_source="synthetic_test_backfill",
            )
        conn.commit()


class ControlledSQLiteWriterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.tmp.name).resolve()
        self.root = self.repo_root / "writer_root"
        self.root.mkdir()
        self.db_path = self.repo_root / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self._ensure_asset_hashes_table()
        self._ensure_asset_hashes_table()
        _install_and_backfill_test_identities(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_skips_existing_row_with_relative_and_separator_variants(self) -> None:
        file_path = self.root / "variant.jpg"
        file_path.write_bytes(b"variant-image-bytes")
        self._insert_file(
            root_name="writer_root",
            path=str(file_path).replace("\\", "/"),
            relative_path="variant.jpg",
            filename="variant.jpg",
            size_bytes=file_path.stat().st_size,
            mtime_ns=file_path.stat().st_mtime_ns,
        )
        writer = ControlledSQLiteWriter(self.db_path)
        result = writer.apply_new_files(
            "writer_root",
            [self._registration_row(file_path, relative_path="variant.jpg")],
        )
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.skipped_existing_count, 1)
        self.assertEqual(result.conflict_count, 0)

    def test_conflicts_when_same_absolute_path_exists_under_other_root(self) -> None:
        file_path = self.root / "shared.jpg"
        file_path.write_bytes(b"shared-image-bytes")
        self._insert_file(
            root_name="other_root",
            path=str(file_path),
            relative_path="elsewhere/shared.jpg",
            filename="shared.jpg",
            size_bytes=file_path.stat().st_size,
            mtime_ns=file_path.stat().st_mtime_ns,
        )
        writer = ControlledSQLiteWriter(self.db_path)
        result = writer.apply_new_files(
            "writer_root",
            [self._registration_row(file_path, relative_path="shared.jpg")],
        )
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.skipped_existing_count, 0)
        self.assertEqual(result.conflict_count, 1)
        self.assertEqual(result.insert_queries, 0)
        self.assertGreaterEqual(result.lookup_queries, 1)

    def test_conflicts_when_duplicate_relative_rows_already_exist(self) -> None:
        file_path = self.root / "duplicate.jpg"
        file_path.write_bytes(b"duplicate-image-bytes")
        stat = file_path.stat()
        self._insert_file(
            root_name="writer_root",
            path=str(file_path),
            relative_path="duplicate.jpg",
            filename="duplicate.jpg",
            size_bytes=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
        )
        self._insert_file(
            root_name="writer_root",
            path=str(file_path).replace("duplicate.jpg", "duplicate-alt.jpg"),
            relative_path="duplicate.jpg",
            filename="duplicate.jpg",
            size_bytes=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
        )
        writer = ControlledSQLiteWriter(self.db_path)
        result = writer.apply_new_files(
            "writer_root",
            [self._registration_row(file_path, relative_path="duplicate.jpg")],
        )
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.skipped_existing_count, 0)
        self.assertEqual(result.conflict_count, 1)

    def test_rerunning_same_registration_skips_existing(self) -> None:
        file_path = self.root / "toctou.jpg"
        file_path.write_bytes(b"toctou-image-bytes")
        writer = ControlledSQLiteWriter(self.db_path)
        first = writer.apply_new_files("writer_root", [self._registration_row(file_path, relative_path="toctou.jpg")])
        second = writer.apply_new_files("writer_root", [self._registration_row(file_path, relative_path="toctou.jpg")])
        self.assertEqual(first.inserted_count, 1)
        self.assertEqual(len(first.inserted_asset_ids), 1)
        self.assertTrue(is_valid_asset_id(first.inserted_asset_ids[0]))
        self.assertEqual(second.inserted_count, 0)
        self.assertEqual(second.skipped_existing_count, 1)
        self.assertEqual(second.conflict_count, 0)
        self.assertEqual(second.skipped_existing_rows[0]["file_id"], first.inserted_file_ids[0])
        self.assertEqual(second.skipped_existing_rows[0]["asset_id"], first.inserted_asset_ids[0])

    def test_file_and_asset_identity_insert_roll_back_together_on_uuid_collision(self) -> None:
        first_path = self.root / "first.jpg"
        second_path = self.root / "second.jpg"
        first_path.write_bytes(b"same-content")
        second_path.write_bytes(b"same-content")
        fixed_id = "f6cabf90-40b5-4fc5-b078-337dcf61f99e"
        first = ControlledSQLiteWriter(
            self.db_path,
            asset_id_factory=lambda: fixed_id,
        ).apply_new_files(
            "writer_root",
            [self._registration_row(first_path, relative_path="first.jpg")],
        )
        self.assertEqual(first.inserted_asset_ids, [fixed_id])
        before = self._file_count()
        with self.assertRaises(sqlite3.IntegrityError):
            ControlledSQLiteWriter(
                self.db_path,
                asset_id_factory=lambda: fixed_id,
            ).apply_new_files(
                "writer_root",
                [self._registration_row(second_path, relative_path="second.jpg")],
            )
        self.assertEqual(self._file_count(), before)
        self.assertEqual(self._path_count(str(second_path)), 0)

    def test_equal_content_does_not_merge_distinct_file_registrations(self) -> None:
        first_path = self.root / "equal-a.jpg"
        second_path = self.root / "equal-b.jpg"
        first_path.write_bytes(b"equal-content")
        second_path.write_bytes(b"equal-content")
        result = ControlledSQLiteWriter(self.db_path).apply_new_files(
            "writer_root",
            [
                self._registration_row(first_path, relative_path="equal-a.jpg"),
                self._registration_row(second_path, relative_path="equal-b.jpg"),
            ],
        )
        self.assertEqual(result.inserted_count, 2)
        self.assertEqual(len(set(result.inserted_file_ids)), 2)
        self.assertEqual(len(set(result.inserted_asset_ids)), 2)

    def test_unmigrated_database_fails_closed_without_inserting_file(self) -> None:
        db_path = self.repo_root / "unmigrated.sqlite"
        shutil.copy2(FIXTURE, db_path)
        file_path = self.root / "unmigrated.jpg"
        file_path.write_bytes(b"unmigrated")
        with self.assertRaises(AssetIdentityMigrationRequiredError):
            ControlledSQLiteWriter(db_path).apply_new_files(
                "writer_root",
                [self._registration_row(file_path, relative_path="unmigrated.jpg")],
            )
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM files WHERE path = ?",
                        (str(file_path),),
                    ).fetchone()[0]
                ),
                0,
            )
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='asset_identities'"
                ).fetchone()
            )

    def test_unicode_filename_round_trip_and_rerun_is_idempotent(self) -> None:
        file_path = self.root / "unicode_ñ.jpg"
        file_path.write_bytes("unicode-image".encode("utf-8"))
        writer = ControlledSQLiteWriter(self.db_path)
        first = writer.apply_new_files(
            "writer_root",
            [self._registration_row(file_path, relative_path="unicode_ñ.jpg")],
        )
        second = writer.apply_new_files(
            "writer_root",
            [self._registration_row(file_path, relative_path="unicode_ñ.jpg")],
        )
        self.assertEqual(first.inserted_count, 1)
        self.assertEqual(second.inserted_count, 0)
        self.assertEqual(second.skipped_existing_count, 1)
        self.assertEqual(second.conflict_count, 0)

    def _registration_row(self, path: Path, *, relative_path: str) -> dict[str, object]:
        stat = path.stat()
        return {
            "path": str(path),
            "root_name": "writer_root",
            "role": "library",
            "priority": 0,
            "phase": "unknown",
            "relative_path": relative_path,
            "parent_folder": "writer_root",
            "top_folder": "_root",
            "filename": path.name,
            "stem": path.stem,
            "extension": path.suffix.lower(),
            "size_bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "width": None,
            "height": None,
            "image_pixels": None,
            "ig_timestamp_ms": None,
            "first_seen": "2026-07-13T00:00:00Z",
            "last_seen": "2026-07-13T00:00:00Z",
            "last_changed": "2026-07-13T00:00:00Z",
            "missing": 0,
            "needs_metadata": 1,
            "needs_face_embedding": 0,
            "needs_image_embedding": 0,
            "needs_tag_normalization": 1,
            "read_error": None,
            "face_status": None,
            "face_count": None,
            "primary_face_score": None,
            "primary_face_area_ratio": None,
            "primary_face_center_score": None,
            "extra_face_count": None,
            "face_processed_at": None,
        }

    def _insert_file(
        self,
        *,
        root_name: str,
        path: str,
        relative_path: str,
        filename: str,
        size_bytes: int,
        mtime_ns: int,
    ) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            cursor = conn.execute(
                """
                INSERT INTO files (
                    path, root_name, role, priority, phase, relative_path, parent_folder, top_folder,
                    filename, stem, extension, size_bytes, mtime_ns, first_seen, last_seen, last_changed,
                    missing, needs_metadata, needs_face_embedding, needs_image_embedding, needs_tag_normalization
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    path,
                    root_name,
                    "library",
                    0,
                    "unknown",
                    relative_path,
                    relative_path.rsplit("\\", 1)[0] if "\\" in relative_path else root_name,
                    "_root",
                    filename,
                    Path(filename).stem,
                    Path(filename).suffix.lower(),
                    size_bytes,
                    mtime_ns,
                    "2026-07-13T00:00:00Z",
                    "2026-07-13T00:00:00Z",
                    "2026-07-13T00:00:00Z",
                    0,
                    1,
                    0,
                    0,
                    1,
                ),
            )
            if cursor.lastrowid is None:
                raise AssertionError("test file insert did not return file_id")
            insert_asset_identity(
                conn,
                int(cursor.lastrowid),
                assignment_source="synthetic_test_insert",
            )
            conn.commit()

    def _ensure_asset_hashes_table(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS asset_hashes (
                    hash_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL,
                    hash_algorithm TEXT NOT NULL,
                    content_hash TEXT,
                    size_bytes INTEGER,
                    source_mtime_ns INTEGER,
                    processed_at TEXT,
                    status TEXT,
                    error TEXT
                )
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_asset_hashes_file_algorithm ON asset_hashes(file_id, hash_algorithm)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_asset_hashes_lookup ON asset_hashes(hash_algorithm, content_hash, status)"
            )
            conn.commit()

    def _file_count(self) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])

    def _path_count(self, path: str) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM files WHERE path = ?",
                    (path,),
                ).fetchone()[0]
            )

    def _ensure_asset_hashes_table(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS asset_hashes (
                    hash_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL,
                    hash_algorithm TEXT NOT NULL,
                    content_hash TEXT,
                    size_bytes INTEGER,
                    source_mtime_ns INTEGER,
                    processed_at TEXT,
                    status TEXT,
                    error TEXT
                )
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_asset_hashes_file_algorithm ON asset_hashes(file_id, hash_algorithm)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_asset_hashes_lookup ON asset_hashes(hash_algorithm, content_hash, status)"
            )
            conn.commit()


class ControlledExactHashWriterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.tmp.name).resolve()
        self.root = self.repo_root / "writer_root"
        self.batch_root = self.root / "batch"
        self.batch_root.mkdir(parents=True)
        self.db_path = self.repo_root / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self._ensure_asset_hashes_table()
        self._ensure_asset_hashes_table()
        _install_and_backfill_test_identities(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_streaming_sha256_persistence_is_idempotent(self) -> None:
        file_path = self.batch_root / "stream.jpg"
        file_path.write_bytes(b"streaming-hash-bytes")
        file_id = self._insert_registered_file(file_path, relative_path="batch\\stream.jpg")
        content_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        writer = ControlledExactHashWriter(self.db_path)
        row = self._hash_payload(file_id, file_path, content_hash, relative_path="batch\\stream.jpg")
        first = writer.apply_sha256_hashes("writer_root", "batch", self.root.resolve(), [row])
        second = writer.apply_sha256_hashes("writer_root", "batch", self.root.resolve(), [row])
        self.assertEqual(first.inserted_count, 1)
        self.assertEqual(first.inserted_file_ids, [file_id])
        self.assertEqual(len(first.inserted_hash_ids), 1)
        self.assertNotEqual(first.inserted_file_ids[0], first.inserted_hash_ids[0])
        self.assertEqual(first.already_present_count, 0)
        self.assertEqual(second.inserted_count, 0)
        self.assertEqual(second.already_present_count, 1)
        self.assertEqual(self._hash_row_count(file_id), 1)
        stored = self._hash_row(file_id)
        self.assertEqual(stored["content_hash"], content_hash)
        self.assertGreaterEqual(first.lookup_ms, 0.0)
        self.assertGreaterEqual(first.insert_ms, 0.0)
        self.assertGreater(first.transaction_ms, 0.0)

    def test_decoy_root_preview_cannot_select_transaction_file(self) -> None:
        file_path = self.batch_root / "authoritative.jpg"
        file_path.write_bytes(b"AAAA")
        file_id = self._insert_registered_file(
            file_path,
            relative_path="batch\\authoritative.jpg",
        )
        authoritative_stat = file_path.stat()
        decoy_root = self.repo_root / "attacker_root"
        decoy_path = decoy_root / "batch" / "authoritative.jpg"
        decoy_path.parent.mkdir(parents=True)
        decoy_path.write_bytes(b"BBBB")
        os.utime(
            decoy_path,
            ns=(authoritative_stat.st_atime_ns, authoritative_stat.st_mtime_ns),
        )
        payload = self._hash_payload(
            file_id,
            decoy_path,
            hashlib.sha256(decoy_path.read_bytes()).hexdigest(),
            relative_path="batch\\authoritative.jpg",
        )
        payload["path"] = str(file_path)
        payload["legacy_path"] = str(file_path)
        payload["resolved_filesystem_root"] = str(decoy_root)

        result = ControlledExactHashWriter(self.db_path).apply_sha256_hashes(
            "writer_root",
            "batch",
            self.root.resolve(),
            [payload],
        )

        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        self.assertIn("authoritative transaction location", result.conflict_rows[0]["reason"])
        self.assertEqual(self._hash_row_count(file_id), 0)

    def test_conflicting_existing_hash_blocks_the_transaction(self) -> None:
        file_path = self.batch_root / "conflict.jpg"
        file_path.write_bytes(b"conflicting-hash-bytes")
        file_id = self._insert_registered_file(file_path, relative_path="batch\\conflict.jpg")
        content_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        self._insert_hash_row(file_id, "f" * 64, status="failed")
        writer = ControlledExactHashWriter(self.db_path)
        row = self._hash_payload(file_id, file_path, content_hash, relative_path="batch\\conflict.jpg")
        result = writer.apply_sha256_hashes("writer_root", "batch", self.root.resolve(), [row])
        self.assertEqual(result.conflict_count, 1)
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.inserted_file_ids, [])
        self.assertEqual(result.inserted_hash_ids, [])
        self.assertEqual(self._hash_row_count(file_id), 1)

    def test_revalidation_rolls_back_when_file_changes_after_hash_snapshot(self) -> None:
        file_path = self.batch_root / "recheck.jpg"
        file_path.write_bytes(b"recheck-hash-bytes")
        file_id = self._insert_registered_file(file_path, relative_path="batch\\recheck.jpg")
        content_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        row = self._hash_payload(file_id, file_path, content_hash, relative_path="batch\\recheck.jpg")
        mutated = False

        def mutate_before_insert(self, stage, requested_file_id, path):
            nonlocal mutated
            if stage == "before_transaction_insert" and requested_file_id == file_id and not mutated:
                mutated = True
                path.write_bytes(b"recheck-hash-bytes-mutated")

        writer = ControlledExactHashWriter(self.db_path)
        with mock.patch.object(ControlledExactHashWriter, "_verified_read_hook", new=mutate_before_insert):
            result = writer.apply_sha256_hashes("writer_root", "batch", self.root.resolve(), [row])
        self.assertEqual(result.conflict_count, 1)
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(self._hash_row_count(file_id), 0)

    def test_same_size_same_mtime_replacement_before_transaction_persists_no_hash(self) -> None:
        file_path = self.batch_root / "replaced-before.jpg"
        file_path.write_bytes(b"AAAA")
        file_id = self._insert_registered_file(file_path, relative_path="batch\\replaced-before.jpg")
        payload = self._hash_payload(
            file_id,
            file_path,
            hashlib.sha256(b"AAAA").hexdigest(),
            relative_path="batch\\replaced-before.jpg",
        )
        before = file_path.stat()
        replacement = file_path.with_suffix(".replacement")
        replacement.write_bytes(b"BBBB")
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, file_path)

        result = ControlledExactHashWriter(self.db_path).apply_sha256_hashes(
            "writer_root",
            "batch",
            self.root.resolve(),
            [payload],
        )

        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        self.assertEqual(self._hash_row_count(file_id), 0)

    def test_replacement_between_transaction_hash_and_insert_rolls_back(self) -> None:
        file_path = self.batch_root / "replaced-before-insert.jpg"
        file_path.write_bytes(b"AAAA")
        file_id = self._insert_registered_file(file_path, relative_path="batch\\replaced-before-insert.jpg")
        payload = self._hash_payload(
            file_id,
            file_path,
            hashlib.sha256(b"AAAA").hexdigest(),
            relative_path="batch\\replaced-before-insert.jpg",
        )
        replaced = False

        def replace_before_insert(self, stage, requested_file_id, path):
            nonlocal replaced
            if stage != "before_transaction_insert" or requested_file_id != file_id or replaced:
                return
            replaced = True
            before = path.stat()
            replacement = path.with_suffix(".replacement")
            replacement.write_bytes(b"BBBB")
            os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
            try:
                os.replace(replacement, path)
            except OSError as exc:
                replacement.unlink(missing_ok=True)
                raise CurrentFileLocationError(
                    "replacement_blocked_by_platform",
                    "The platform denied replacement while the verified descriptor was open.",
                ) from exc

        with mock.patch.object(ControlledExactHashWriter, "_verified_read_hook", new=replace_before_insert):
            result = ControlledExactHashWriter(self.db_path).apply_sha256_hashes(
                "writer_root",
                "batch",
                self.root.resolve(),
                [payload],
            )

        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        self.assertEqual(self._hash_row_count(file_id), 0)

    def test_verified_read_coordination_failure_rolls_back_without_hash_row(self) -> None:
        file_path = self.batch_root / "coordination.jpg"
        file_path.write_bytes(b"coordination")
        file_id = self._insert_registered_file(file_path, relative_path="batch\\coordination.jpg")
        payload = self._hash_payload(
            file_id,
            file_path,
            hashlib.sha256(file_path.read_bytes()).hexdigest(),
            relative_path="batch\\coordination.jpg",
        )

        def fail_coordination(self, stage, requested_file_id, path):
            if stage == "before_transaction_insert":
                raise RuntimeError("fixture coordination failure")

        with mock.patch.object(ControlledExactHashWriter, "_verified_read_hook", new=fail_coordination):
            result = ControlledExactHashWriter(self.db_path).apply_sha256_hashes(
                "writer_root",
                "batch",
                self.root.resolve(),
                [payload],
            )

        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        self.assertEqual(self._hash_row_count(file_id), 0)

    def test_literal_scope_recheck_rejects_wildcard_prefix_sibling(self) -> None:
        file_path = self.root / "120901A" / "outside.jpg"
        file_path.parent.mkdir(parents=True)
        file_path.write_bytes(b"outside-literal-scope")
        file_id = self._insert_registered_file(file_path, relative_path="120901A\\outside.jpg")
        content_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        row = self._hash_payload(file_id, file_path, content_hash, relative_path="120901A\\outside.jpg")
        result = ControlledExactHashWriter(self.db_path).apply_sha256_hashes(
            "writer_root",
            "120901_",
            self.root.resolve(),
            [row],
        )
        self.assertEqual(result.conflict_count, 1)
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(self._hash_row_count(file_id), 0)

    def _insert_registered_file(self, path: Path, *, relative_path: str) -> int:
        stat = path.stat()
        writer = ControlledSQLiteWriter(self.db_path)
        result = writer.apply_new_files(
            "writer_root",
            [self._registration_row(path, relative_path=relative_path, size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)],
        )
        return result.inserted_file_ids[0]

    def _registration_row(self, path: Path, *, relative_path: str, size_bytes: int, mtime_ns: int) -> dict[str, object]:
        return {
            "path": str(path),
            "root_name": "writer_root",
            "role": "library",
            "priority": 0,
            "phase": "unknown",
            "relative_path": relative_path,
            "parent_folder": relative_path.rsplit("\\", 1)[0] if "\\" in relative_path else "writer_root",
            "top_folder": "_root",
            "filename": path.name,
            "stem": path.stem,
            "extension": path.suffix.lower(),
            "size_bytes": size_bytes,
            "mtime_ns": mtime_ns,
            "width": None,
            "height": None,
            "image_pixels": None,
            "ig_timestamp_ms": None,
            "first_seen": "2026-07-13T00:00:00Z",
            "last_seen": "2026-07-13T00:00:00Z",
            "last_changed": "2026-07-13T00:00:00Z",
            "missing": 0,
            "needs_metadata": 1,
            "needs_face_embedding": 0,
            "needs_image_embedding": 0,
            "needs_tag_normalization": 1,
            "read_error": None,
            "face_status": None,
            "face_count": None,
            "primary_face_score": None,
            "primary_face_area_ratio": None,
            "primary_face_center_score": None,
            "extra_face_count": None,
            "face_processed_at": None,
        }

    def _hash_payload(self, file_id: int, path: Path, content_hash: str, *, relative_path: str) -> dict[str, object]:
        stat = path.stat()
        return {
            "file_id": file_id,
            "root_name": "writer_root",
            "relative_path": relative_path,
            "path": str(path),
            "legacy_path": str(path),
            "filename": path.name,
            "extension": path.suffix.lower(),
            "size_bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "hashed_root_name": "writer_root",
            "hashed_relative_path": relative_path,
            "hashed_path": str(path),
            "resolved_filesystem_root": str(self.root.resolve()),
            "hashed_size_bytes": stat.st_size,
            "hashed_mtime_ns": stat.st_mtime_ns,
            "_verified_file_identity": (
                int(stat.st_dev),
                int(stat.st_ino),
                int(stat_module.S_IFMT(stat.st_mode)),
            ),
            "processed_at": "2026-07-13T00:00:00Z",
            "hash_algorithm": "sha256",
            "content_hash": content_hash,
            "status": "ok",
        }

    def _insert_hash_row(self, file_id: int, content_hash: str, *, status: str) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO asset_hashes (
                    file_id, hash_algorithm, content_hash, size_bytes, source_mtime_ns, processed_at, status, error
                ) VALUES (?, 'sha256', ?, NULL, NULL, '2026-07-13T00:00:00Z', ?, NULL)
                """,
                (file_id, content_hash, status),
            )
            conn.commit()

    def _hash_row_count(self, file_id: int) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(
                conn.execute("SELECT COUNT(*) FROM asset_hashes WHERE file_id = ? AND hash_algorithm = 'sha256'", (file_id,)).fetchone()[0]
            )

    def _hash_row(self, file_id: int) -> dict[str, object]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT file_id, hash_algorithm, content_hash, status, size_bytes, source_mtime_ns FROM asset_hashes WHERE file_id = ?",
                (file_id,),
            ).fetchone()
            return dict(row)

    def _ensure_asset_hashes_table(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS asset_hashes (
                    hash_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL,
                    hash_algorithm TEXT NOT NULL,
                    content_hash TEXT,
                    size_bytes INTEGER,
                    source_mtime_ns INTEGER,
                    processed_at TEXT,
                    status TEXT,
                    error TEXT
                )
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_asset_hashes_file_algorithm ON asset_hashes(file_id, hash_algorithm)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_asset_hashes_lookup ON asset_hashes(hash_algorithm, content_hash, status)"
            )
            conn.commit()

    def _ensure_asset_hashes_table(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS asset_hashes (
                    hash_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL,
                    hash_algorithm TEXT NOT NULL,
                    content_hash TEXT,
                    size_bytes INTEGER,
                    source_mtime_ns INTEGER,
                    processed_at TEXT,
                    status TEXT,
                    error TEXT
                )
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_asset_hashes_file_algorithm ON asset_hashes(file_id, hash_algorithm)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_asset_hashes_lookup ON asset_hashes(hash_algorithm, content_hash, status)"
            )
            conn.commit()


if __name__ == "__main__":
    unittest.main()
