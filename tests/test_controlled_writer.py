from __future__ import annotations

from contextlib import closing
import hashlib
import os
import shutil
import sqlite3
import stat as stat_module
import tempfile
from time import perf_counter
import unittest
from pathlib import Path
from unittest import mock

from library_manager.asset_identity import (
    AssetIdentityMigrationRequiredError,
    insert_asset_identity,
    install_asset_identity_schema,
    is_valid_asset_id,
)
from library_manager.db.controlled_writer import (
    ControlledExactHashWriter,
    ControlledSQLiteWriter,
    DatabaseIdentityChangedError,
    RegistrationDeadlineExceededError,
    capture_registration_database_identity,
    capture_registration_database_identity_connection,
)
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

    def test_connection_identity_capture_matches_compatible_path_helper(self) -> None:
        expected = capture_registration_database_identity(self.db_path)
        with closing(
            sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            actual = capture_registration_database_identity_connection(
                self.db_path,
                conn,
                connection_progress_handler_managed=True,
            )
        self.assertEqual(actual, expected)

    def test_path_identity_helper_closes_after_callback_removal_failure(self) -> None:
        real_connection = sqlite3.connect(
            self.db_path.resolve().as_uri() + "?mode=ro", uri=True
        )

        class RemovalFailureConnection:
            def __init__(self, wrapped: sqlite3.Connection):
                self.wrapped = wrapped
                self.closed = False

            @property
            def row_factory(self):
                return self.wrapped.row_factory

            @row_factory.setter
            def row_factory(self, value):
                self.wrapped.row_factory = value

            def execute(self, *args, **kwargs):
                return self.wrapped.execute(*args, **kwargs)

            def set_progress_handler(self, callback, every):
                if callback is None:
                    raise OSError("synthetic callback removal failure")
                return self.wrapped.set_progress_handler(callback, every)

            def close(self):
                self.closed = True
                self.wrapped.close()

        observed = RemovalFailureConnection(real_connection)
        with mock.patch(
            "library_manager.db.controlled_writer.sqlite3.connect",
            return_value=observed,
        ), self.assertRaisesRegex(
            OSError, "synthetic callback removal failure"
        ):
            capture_registration_database_identity(
                self.db_path,
                deadline=perf_counter() + 10,
            )
        self.assertTrue(observed.closed)
        with self.assertRaises(sqlite3.ProgrammingError):
            real_connection.execute("SELECT 1")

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

    def test_strict_root_path_revalidates_retained_evidence_and_inserts(
        self,
    ) -> None:
        file_path = self.root / "strict.jpg"
        file_path.write_bytes(b"strict-registration")
        result = ControlledSQLiteWriter(self.db_path).apply_new_files(
            "writer_root",
            [
                self._strict_registration_row(
                    file_path,
                    relative_path="strict.jpg",
                )
            ],
            root_path=self.root,
        )
        self.assertEqual(result.inserted_count, 1)
        self.assertEqual(len(result.inserted_file_ids), 1)
        self.assertEqual(len(result.inserted_asset_ids), 1)
        self.assertEqual(result.conflict_count, 0)
        self.assertEqual(result.lookup_queries, 1)
        self.assertFalse(
            any(
                str(key).startswith("_")
                for row in result.inserted_rows
                for key in row
            )
        )

        rerun = ControlledSQLiteWriter(self.db_path).apply_new_files(
            "writer_root",
            [
                self._strict_registration_row(
                    file_path,
                    relative_path="strict.jpg",
                )
            ],
            root_path=self.root,
        )
        self.assertEqual(rerun.skipped_existing_count, 1)
        self.assertFalse(
            any(
                str(key).startswith("_")
                for row in rerun.skipped_existing_rows
                for key in row
            )
        )

    def test_canonical_batch_collision_blocks_before_allocation_or_uuid(
        self,
    ) -> None:
        first_path = self.root / "canonical-first.jpg"
        second_path = self.root / "canonical-second.jpg"
        first_path.write_bytes(b"first")
        second_path.write_bytes(b"second")
        asset_id_factory = mock.Mock(
            return_value="f6cabf90-40b5-4fc5-b078-337dcf61f99e"
        )
        writer = ControlledSQLiteWriter(
            self.db_path,
            asset_id_factory=asset_id_factory,
        )
        before_files = self._file_count()
        before_identities = self._identity_count()
        before_allocation = self._allocation_state()
        with mock.patch.object(
            writer,
            "_next_file_id",
            wraps=writer._next_file_id,
        ) as allocator:
            result = writer.apply_new_files(
                "writer_root",
                [
                    self._registration_row(
                        first_path,
                        relative_path="Alias\\Photo.jpg",
                    ),
                    self._registration_row(
                        second_path,
                        relative_path="alias\\photo.JPG",
                    ),
                ],
            )
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 2)
        self.assertTrue(
            all(
                "same canonical root-relative Windows path identity"
                in str(row["conflict_reason"])
                for row in result.conflict_rows
            )
        )
        self.assertEqual(result.insert_queries, 0)
        allocator.assert_not_called()
        asset_id_factory.assert_not_called()
        self.assertEqual(self._file_count(), before_files)
        self.assertEqual(self._identity_count(), before_identities)
        self.assertEqual(self._allocation_state(), before_allocation)

    def test_noncanonical_proposed_path_blocks_before_allocation_or_uuid(
        self,
    ) -> None:
        file_path = self.root / "noncanonical.jpg"
        file_path.write_bytes(b"noncanonical")
        asset_id_factory = mock.Mock(
            return_value="f6cabf90-40b5-4fc5-b078-337dcf61f99e"
        )
        writer = ControlledSQLiteWriter(
            self.db_path,
            asset_id_factory=asset_id_factory,
        )
        before_files = self._file_count()
        before_allocation = self._allocation_state()
        with mock.patch.object(
            writer,
            "_next_file_id",
            wraps=writer._next_file_id,
        ) as allocator:
            result = writer.apply_new_files(
                "writer_root",
                [
                    self._registration_row(
                        file_path,
                        relative_path="folder\\.\\noncanonical.jpg",
                    )
                ],
            )
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        allocator.assert_not_called()
        asset_id_factory.assert_not_called()
        self.assertEqual(self._file_count(), before_files)
        self.assertEqual(self._allocation_state(), before_allocation)

    def test_unsafe_existing_path_identity_blocks_before_allocation_or_uuid(
        self,
    ) -> None:
        candidate = self.root / "safe-candidate.jpg"
        candidate.write_bytes(b"safe")
        legacy_path = str(self.root / "legacy-alias.jpg") + "."
        self._insert_file(
            root_name="writer_root",
            path=legacy_path,
            relative_path="legacy-alias.jpg.",
            filename="legacy-alias.jpg.",
            size_bytes=1,
            mtime_ns=1,
        )
        asset_id_factory = mock.Mock(
            return_value="f6cabf90-40b5-4fc5-b078-337dcf61f99e"
        )
        writer = ControlledSQLiteWriter(
            self.db_path,
            asset_id_factory=asset_id_factory,
        )
        before_files = self._file_count()
        before_identities = self._identity_count()
        before_allocation = self._allocation_state()
        with mock.patch.object(
            writer,
            "_next_file_id",
            wraps=writer._next_file_id,
        ) as allocator:
            result = writer.apply_new_files(
                "writer_root",
                [
                    self._strict_registration_row(
                        candidate,
                        relative_path="safe-candidate.jpg",
                    )
                ],
                root_path=self.root,
            )
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        self.assertIn(
            "unsafe absolute Windows path identity",
            result.conflict_rows[0]["conflict_reason"],
        )
        allocator.assert_not_called()
        asset_id_factory.assert_not_called()
        self.assertEqual(self._file_count(), before_files)
        self.assertEqual(self._identity_count(), before_identities)
        self.assertEqual(self._allocation_state(), before_allocation)

    def test_reparse_ancestor_blocks_before_allocation_or_uuid(self) -> None:
        file_path = self.root / "ancestor-reparse.jpg"
        file_path.write_bytes(b"ancestor-reparse")
        row = self._strict_registration_row(
            file_path,
            relative_path="ancestor-reparse.jpg",
        )
        asset_id_factory = mock.Mock(
            return_value="f6cabf90-40b5-4fc5-b078-337dcf61f99e"
        )
        writer = ControlledSQLiteWriter(
            self.db_path,
            asset_id_factory=asset_id_factory,
        )
        before_files = self._file_count()
        before_identities = self._identity_count()
        before_allocation = self._allocation_state()
        real_lstat = os.lstat

        def simulated_ancestor_reparse(path):
            details = real_lstat(path)
            if Path(path) != self.repo_root:
                return details
            values = list(details)
            values[0] = stat_module.S_IFLNK | 0o777
            return os.stat_result(values)

        with mock.patch(
            "library_manager.db.controlled_writer.os.lstat",
            side_effect=simulated_ancestor_reparse,
        ), mock.patch.object(
            writer,
            "_next_file_id",
            wraps=writer._next_file_id,
        ) as allocator:
            result = writer.apply_new_files(
                "writer_root",
                [row],
                root_path=self.root,
            )
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        self.assertIn(
            "configured registration root traverses",
            result.conflict_rows[0]["conflict_reason"],
        )
        self.assertEqual(result.insert_queries, 0)
        allocator.assert_not_called()
        asset_id_factory.assert_not_called()
        self.assertEqual(self._file_count(), before_files)
        self.assertEqual(self._identity_count(), before_identities)
        self.assertEqual(self._allocation_state(), before_allocation)

    def test_transaction_time_replacement_blocks_before_allocation_or_uuid(
        self,
    ) -> None:
        file_path = self.root / "replaced.jpg"
        file_path.write_bytes(b"original")
        row = self._strict_registration_row(
            file_path,
            relative_path="replaced.jpg",
        )
        original_stat = file_path.stat()
        file_path.unlink()
        file_path.write_bytes(b"replaced")
        os.utime(
            file_path,
            ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
        )

        asset_id_factory = mock.Mock(
            return_value="f6cabf90-40b5-4fc5-b078-337dcf61f99e"
        )
        writer = ControlledSQLiteWriter(
            self.db_path,
            asset_id_factory=asset_id_factory,
        )
        before_files = self._file_count()
        before_identities = self._identity_count()
        before_allocation = self._allocation_state()
        with mock.patch.object(
            writer,
            "_next_file_id",
            wraps=writer._next_file_id,
        ) as allocator:
            result = writer.apply_new_files(
                "writer_root",
                [row],
                root_path=self.root,
            )
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        self.assertEqual(result.insert_queries, 0)
        allocator.assert_not_called()
        asset_id_factory.assert_not_called()
        self.assertEqual(self._file_count(), before_files)
        self.assertEqual(self._identity_count(), before_identities)
        self.assertEqual(self._allocation_state(), before_allocation)

    def test_one_missing_transaction_candidate_blocks_stable_peer(
        self,
    ) -> None:
        stable_path = self.root / "stable-peer.jpg"
        missing_path = self.root / "missing-peer.jpg"
        stable_path.write_bytes(b"stable")
        missing_path.write_bytes(b"missing")
        rows = [
            self._strict_registration_row(
                stable_path,
                relative_path="stable-peer.jpg",
            ),
            self._strict_registration_row(
                missing_path,
                relative_path="missing-peer.jpg",
            ),
        ]
        missing_path.unlink()
        asset_id_factory = mock.Mock(
            return_value="f6cabf90-40b5-4fc5-b078-337dcf61f99e"
        )
        writer = ControlledSQLiteWriter(
            self.db_path,
            asset_id_factory=asset_id_factory,
        )
        before_files = self._file_count()
        before_allocation = self._allocation_state()
        with mock.patch.object(
            writer,
            "_next_file_id",
            wraps=writer._next_file_id,
        ) as allocator:
            result = writer.apply_new_files(
                "writer_root",
                rows,
                root_path=self.root,
            )
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        allocator.assert_not_called()
        asset_id_factory.assert_not_called()
        self.assertEqual(self._file_count(), before_files)
        self.assertEqual(self._allocation_state(), before_allocation)
        self.assertEqual(self._path_count(str(stable_path)), 0)

    def test_final_transaction_recheck_rolls_back_file_and_identity_rows(
        self,
    ) -> None:
        file_path = self.root / "changes-during-transaction.jpg"
        file_path.write_bytes(b"before")
        row = self._strict_registration_row(
            file_path,
            relative_path="changes-during-transaction.jpg",
        )
        asset_id_factory = mock.Mock(
            return_value="f6cabf90-40b5-4fc5-b078-337dcf61f99e"
        )
        writer = ControlledSQLiteWriter(
            self.db_path,
            asset_id_factory=asset_id_factory,
        )
        original_recheck = writer._registration_filesystem_conflict
        recheck_count = 0

        def mutate_before_final_recheck(
            candidate_row,
            *,
            root_path,
            deadline=None,
        ):
            nonlocal recheck_count
            recheck_count += 1
            if recheck_count == 2:
                file_path.write_bytes(b"after!")
            return original_recheck(
                candidate_row,
                root_path=root_path,
                deadline=deadline,
            )

        before_files = self._file_count()
        before_identities = self._identity_count()
        before_allocation = self._allocation_state()
        with mock.patch.object(
            writer,
            "_registration_filesystem_conflict",
            side_effect=mutate_before_final_recheck,
        ), mock.patch.object(
            writer,
            "_next_file_id",
            wraps=writer._next_file_id,
        ) as allocator:
            result = writer.apply_new_files(
                "writer_root",
                [row],
                root_path=self.root,
            )
        self.assertEqual(recheck_count, 2)
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        self.assertEqual(result.insert_queries, 2)
        allocator.assert_called_once()
        asset_id_factory.assert_called_once()
        self.assertEqual(self._file_count(), before_files)
        self.assertEqual(self._identity_count(), before_identities)
        self.assertEqual(self._allocation_state(), before_allocation)
        self.assertEqual(self._path_count(str(file_path)), 0)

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

    def _strict_registration_row(
        self,
        path: Path,
        *,
        relative_path: str,
    ) -> dict[str, object]:
        row = self._registration_row(
            path,
            relative_path=relative_path,
        )
        details = os.lstat(path)
        row["_approved_root_path"] = str(self.root)
        row["_filesystem_evidence"] = {
            "device": int(details.st_dev),
            "inode": int(details.st_ino),
            "file_type": int(stat_module.S_IFMT(details.st_mode)),
            "size_bytes": int(details.st_size),
            "mtime_ns": int(details.st_mtime_ns),
            "ctime_ns": int(details.st_ctime_ns),
            "file_attributes": int(
                getattr(details, "st_file_attributes", 0) or 0
            ),
        }
        row["_observed_path"] = str(path)
        return row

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

    def _identity_count(self) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM asset_identities"
                ).fetchone()[0]
            )

    def _allocation_state(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            maximum = conn.execute(
                "SELECT COALESCE(MAX(file_id), 0) FROM files"
            ).fetchone()[0]
            sequence_table = conn.execute(
                """
                SELECT 1
                FROM sqlite_schema
                WHERE type = 'table' AND name = 'sqlite_sequence'
                """
            ).fetchone()
            sequence = (
                tuple(
                    conn.execute(
                        """
                        SELECT name, seq
                        FROM sqlite_sequence
                        WHERE lower(name) = 'files'
                        ORDER BY name
                        """
                    ).fetchall()
                )
                if sequence_table
                else ()
            )
        return int(maximum), sequence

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


    def test_database_identity_is_rechecked_at_all_four_writer_stages(self) -> None:
        file_path = self.root / "database-identity-stages.jpg"
        file_path.write_bytes(b"database-identity-stages")
        expected = capture_registration_database_identity(self.db_path)
        writer = ControlledSQLiteWriter(self.db_path)
        stages: list[str] = []
        before_files = self._file_count()
        with mock.patch.object(
            writer,
            "_database_identity_recheck_hook",
            side_effect=stages.append,
        ):
            result = writer.apply_new_files(
                "writer_root",
                [self._strict_registration_row(file_path, relative_path="database-identity-stages.jpg")],
                root_path=self.root,
                expected_database_identity=expected,
            )
        self.assertEqual(result.inserted_count, 1)
        self.assertEqual(self._file_count(), before_files + 1)
        self.assertEqual(
            stages,
            [
                "before_writer_connection",
                "after_writer_connection",
                "after_begin_immediate",
                "before_allocation",
                "before_commit",
            ],
        )

    def test_wal_visible_sequence_change_blocks_without_mutation(self) -> None:
        file_path = self.root / "wal-sequence.jpg"
        file_path.write_bytes(b"wal-sequence")
        expected = capture_registration_database_identity(self.db_path)
        persistent = sqlite3.connect(self.db_path)
        try:
            persistent.execute("PRAGMA journal_mode=WAL")
            matching = persistent.execute(
                "SELECT COUNT(*) FROM sqlite_sequence "
                "WHERE name = 'files' COLLATE NOCASE"
            ).fetchone()[0]
            if matching:
                persistent.execute(
                    "UPDATE sqlite_sequence SET seq = 50000 "
                    "WHERE name = 'files' COLLATE NOCASE"
                )
            else:
                persistent.execute(
                    "INSERT INTO sqlite_sequence(name, seq) VALUES ('files', 50000)"
                )
            persistent.commit()
            before_files = self._file_count()
            with self.assertRaises(DatabaseIdentityChangedError) as failure:
                ControlledSQLiteWriter(self.db_path).apply_new_files(
                    "writer_root",
                    [
                        self._strict_registration_row(
                            file_path, relative_path="wal-sequence.jpg"
                        )
                    ],
                    root_path=self.root,
                    expected_database_identity=expected,
                )
            self.assertEqual(failure.exception.stage, "before_writer_connection")
            self.assertEqual(self._file_count(), before_files)
            current = capture_registration_database_identity(self.db_path)
            rows = current["registration_state_facts"]["allocation_state"][
                "sqlite_sequence"
            ]["matching_rows"]
            self.assertTrue(any(row["sequence_value"] == 50000 for row in rows))
        finally:
            persistent.close()

    def test_wal_retirement_change_binds_without_files_count_change(self) -> None:
        db_path = self.repo_root / "wal-retirement.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE files (file_id INTEGER PRIMARY KEY AUTOINCREMENT);
                CREATE TABLE asset_identities (file_id INTEGER PRIMARY KEY);
                CREATE TABLE asset_identity_retirements (
                    retired_file_id INTEGER PRIMARY KEY
                );
                INSERT INTO files DEFAULT VALUES;
                INSERT INTO asset_identities(file_id) VALUES (1);
                """
            )
            conn.commit()
        expected = capture_registration_database_identity(db_path)
        files_before = expected["registration_state_facts"]["files"][
            "row_count"
        ]
        persistent = sqlite3.connect(db_path)
        try:
            persistent.execute("PRAGMA journal_mode=WAL")
            persistent.execute(
                "INSERT INTO asset_identity_retirements(retired_file_id) "
                "VALUES (70000)"
            )
            persistent.commit()
            actual = capture_registration_database_identity(db_path)
            self.assertEqual(
                actual["registration_state_facts"]["files"]["row_count"],
                files_before,
            )
            retirements = actual["registration_state_facts"][
                "allocation_state"
            ]["retirements"]
            self.assertEqual(retirements["row_count"], 1)
            self.assertEqual(retirements["maximum_id"], 70000)
            writer = ControlledSQLiteWriter(db_path)
            with mock.patch.object(
                writer,
                "_connect",
                side_effect=AssertionError("mismatch reached writer connection"),
            ), self.assertRaises(DatabaseIdentityChangedError):
                writer.apply_new_files(
                    "writer_root",
                    [{"path": "unused", "root_name": "writer_root"}],
                    expected_database_identity=expected,
                )
        finally:
            persistent.close()

    def test_sequence_case_variants_and_retirement_state_are_bound(self) -> None:
        before = capture_registration_database_identity(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.create_function(
                "_library_manager_asset_retirement_authorized", 0, lambda: 1
            )
            conn.execute(
                "DELETE FROM sqlite_sequence "
                "WHERE name = 'files' COLLATE NOCASE"
            )
            conn.execute(
                "INSERT INTO sqlite_sequence(name, seq) VALUES ('files', 50000)"
            )
            conn.execute(
                "INSERT INTO sqlite_sequence(name, seq) VALUES ('FILES', 51000)"
            )
            identity = conn.execute(
                "SELECT ai.file_id, ai.asset_id, ai.assigned_at, "
                "ai.assignment_source, ai.schema_version, f.path "
                "FROM asset_identities AS ai JOIN files AS f USING(file_id) "
                "ORDER BY ai.file_id LIMIT 1"
            ).fetchone()
            conn.execute(
                "INSERT INTO asset_identity_retirements "
                "(retirement_id, retired_file_id, asset_id, "
                "original_assigned_at, original_assignment_source, "
                "original_schema_version, original_path, retired_at, "
                "retirement_source, retirement_action, retirement_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    1,
                    identity[0],
                    identity[1],
                    identity[2],
                    identity[3],
                    identity[4],
                    identity[5],
                    "2026-08-16T00:00:00.000Z",
                    "test",
                    "file_retirement",
                    "test retirement",
                ),
            )
            conn.commit()
        after = capture_registration_database_identity(self.db_path)
        allocation = after["registration_state_facts"]["allocation_state"]
        sequence = allocation["sqlite_sequence"]
        self.assertEqual(sequence["matching_row_count"], 2)
        self.assertTrue(sequence["ambiguous"])
        self.assertEqual(
            [row["original_name"] for row in sequence["matching_rows"]],
            ["FILES", "files"],
        )
        self.assertEqual(
            allocation["retirements"]["maximum_id"], identity[0]
        )
        self.assertNotEqual(
            before["registration_state_facts"],
            after["registration_state_facts"],
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                ControlledSQLiteWriter(self.db_path)._next_file_id(
                    conn, requested_count=1
                )

    def test_deadline_inside_transaction_rolls_back_and_remains_primary(self) -> None:
        file_path = self.root / "deadline-rollback.jpg"
        file_path.write_bytes(b"deadline-rollback")
        writer = ControlledSQLiteWriter(self.db_path)
        before_files = self._file_count()

        def deadline_check(_deadline, stage):
            if stage == "during_inserts":
                raise RegistrationDeadlineExceededError(stage)

        with mock.patch.object(
            writer, "_assert_apply_deadline", side_effect=deadline_check
        ), self.assertRaises(RegistrationDeadlineExceededError) as failure:
            writer.apply_new_files(
                "writer_root",
                [
                    self._strict_registration_row(
                        file_path, relative_path="deadline-rollback.jpg"
                    )
                ],
                root_path=self.root,
                deadline=perf_counter() + 900.0,
            )
        self.assertEqual(failure.exception.stage, "during_inserts")
        self.assertEqual(self._file_count(), before_files)

    def test_database_identity_scan_uses_injected_absolute_deadline(self) -> None:
        clock_values = iter((0.0, 901.0))
        with self.assertRaises(
            RegistrationDeadlineExceededError
        ) as failure:
            capture_registration_database_identity(
                self.db_path,
                deadline=900.0,
                clock=lambda: next(clock_values),
            )
        self.assertEqual(
            failure.exception.stage,
            "database_identity_scan",
        )

    def test_deadline_immediately_before_commit_rolls_back_all_ids(self) -> None:
        file_path = self.root / "deadline-before-commit.jpg"
        file_path.write_bytes(b"deadline-before-commit")
        writer = ControlledSQLiteWriter(self.db_path)
        before_files = self._file_count()

        def deadline_check(_deadline, stage):
            if stage == "before_commit":
                raise RegistrationDeadlineExceededError(stage)

        with mock.patch.object(
            writer,
            "_assert_apply_deadline",
            side_effect=deadline_check,
        ), self.assertRaises(
            RegistrationDeadlineExceededError
        ) as failure:
            writer.apply_new_files(
                "writer_root",
                [
                    self._strict_registration_row(
                        file_path,
                        relative_path="deadline-before-commit.jpg",
                    )
                ],
                root_path=self.root,
                deadline=perf_counter() + 900.0,
            )
        self.assertEqual(failure.exception.stage, "before_commit")
        self.assertEqual(self._file_count(), before_files)

    def test_deadline_during_final_writer_filesystem_revalidation_rolls_back(
        self,
    ) -> None:
        file_path = self.root / "deadline-final-revalidation.jpg"
        file_path.write_bytes(b"deadline-final-revalidation")
        before_files = self._file_count()
        phase = {"after_insert": False, "clock_calls": 0}

        def clock() -> float:
            if not phase["after_insert"]:
                return 0.0
            phase["clock_calls"] += 1
            return 0.0 if phase["clock_calls"] == 1 else 901.0

        def asset_id_factory() -> str:
            phase["after_insert"] = True
            return "c08cd3a5-c435-4ad0-9aec-132a6ca67ef0"

        writer = ControlledSQLiteWriter(
            self.db_path,
            asset_id_factory=asset_id_factory,
            clock=clock,
        )
        with self.assertRaises(
            RegistrationDeadlineExceededError
        ) as failure:
            writer.apply_new_files(
                "writer_root",
                [
                    self._strict_registration_row(
                        file_path,
                        relative_path="deadline-final-revalidation.jpg",
                    )
                ],
                root_path=self.root,
                deadline=900.0,
            )
        self.assertEqual(failure.exception.stage, "filesystem_revalidation")
        self.assertEqual(self._file_count(), before_files)

    def test_real_lock_wait_obeys_short_deadline_without_mutation(self) -> None:
        file_path = self.root / "deadline-lock.jpg"
        file_path.write_bytes(b"deadline-lock")
        before_files = self._file_count()
        blocker = sqlite3.connect(self.db_path)
        blocker.execute("BEGIN IMMEDIATE")
        started = perf_counter()
        try:
            with self.assertRaises(
                RegistrationDeadlineExceededError
            ) as failure:
                ControlledSQLiteWriter(self.db_path).apply_new_files(
                    "writer_root",
                    [
                        self._strict_registration_row(
                            file_path,
                            relative_path="deadline-lock.jpg",
                        )
                    ],
                    root_path=self.root,
                    deadline=started + 0.05,
                )
        finally:
            blocker.rollback()
            blocker.close()
        elapsed = perf_counter() - started
        self.assertEqual(failure.exception.stage, "writer_lock_wait")
        self.assertLess(elapsed, 1.0)
        self.assertEqual(self._file_count(), before_files)

    def test_progress_handler_interrupts_real_complete_file_scan_and_is_removed(
        self,
    ) -> None:
        file_path = self.root / "deadline-progress.jpg"
        file_path.write_bytes(b"deadline-progress")
        before_files = self._file_count()
        real_connect = sqlite3.connect
        expired = False

        class TrackingConnection(sqlite3.Connection):
            installed = 0
            removed = 0
            progress_calls = 0
            current_sql = ""

            def execute(self, sql, parameters=()):
                self.current_sql = str(sql)
                try:
                    return super().execute(sql, parameters)
                finally:
                    self.current_sql = ""

            def set_progress_handler(self, callback, instructions):
                nonlocal expired
                if callback is None:
                    type(self).removed += 1
                    return super().set_progress_handler(None, 0)
                type(self).installed += 1

                def tracked_callback():
                    nonlocal expired
                    if "f.parent_folder" in self.current_sql:
                        type(self).progress_calls += 1
                        expired = True
                    return callback()

                return super().set_progress_handler(tracked_callback, 1)

        def tracking_connect(*args, **kwargs):
            kwargs["factory"] = TrackingConnection
            return real_connect(*args, **kwargs)

        writer = ControlledSQLiteWriter(
            self.db_path,
            clock=lambda: 901.0 if expired else 0.0,
        )
        with mock.patch(
            "library_manager.db.controlled_writer.sqlite3.connect",
            side_effect=tracking_connect,
        ), self.assertRaises(
            RegistrationDeadlineExceededError
        ) as failure:
            writer.apply_new_files(
                "writer_root",
                [
                    self._strict_registration_row(
                        file_path,
                        relative_path="deadline-progress.jpg",
                    )
                ],
                root_path=self.root,
                deadline=900.0,
            )
        self.assertEqual(failure.exception.stage, "database_registration_scan")
        self.assertGreater(TrackingConnection.progress_calls, 0)
        self.assertGreaterEqual(TrackingConnection.installed, 1)
        self.assertGreaterEqual(TrackingConnection.removed, 1)
        self.assertEqual(self._file_count(), before_files)

    def test_nondeadline_real_sqlite_interrupt_remains_operational_error(
        self,
    ) -> None:
        file_path = self.root / "ordinary-interrupt.jpg"
        file_path.write_bytes(b"ordinary-interrupt")
        before_files = self._file_count()
        real_connect = sqlite3.connect

        class InterruptingConnection(sqlite3.Connection):
            current_sql = ""

            def execute(self, sql, parameters=()):
                self.current_sql = str(sql)
                try:
                    return super().execute(sql, parameters)
                finally:
                    self.current_sql = ""

            def set_progress_handler(self, callback, instructions):
                if callback is None:
                    return super().set_progress_handler(None, 0)

                def interrupt_scan():
                    if "f.parent_folder" in self.current_sql:
                        return 1
                    return callback()

                return super().set_progress_handler(interrupt_scan, 1)

        def interrupting_connect(*args, **kwargs):
            kwargs["factory"] = InterruptingConnection
            return real_connect(*args, **kwargs)

        with mock.patch(
            "library_manager.db.controlled_writer.sqlite3.connect",
            side_effect=interrupting_connect,
        ), self.assertRaises(sqlite3.OperationalError) as failure:
            ControlledSQLiteWriter(
                self.db_path,
                clock=lambda: 0.0,
            ).apply_new_files(
                "writer_root",
                [
                    self._strict_registration_row(
                        file_path,
                        relative_path="ordinary-interrupt.jpg",
                    )
                ],
                root_path=self.root,
                deadline=900.0,
            )
        self.assertIn("interrupted", str(failure.exception).casefold())
        self.assertEqual(self._file_count(), before_files)

    def test_compatible_database_replacement_blocks_before_writer_connection(self) -> None:
        file_path = self.root / "database-replacement.jpg"
        file_path.write_bytes(b"database-replacement")
        expected = capture_registration_database_identity(self.db_path)
        before_files = self._file_count()
        replacement = self.repo_root / "replacement.sqlite"
        shutil.copy2(self.db_path, replacement)
        os.replace(replacement, self.db_path)
        writer = ControlledSQLiteWriter(self.db_path)
        with mock.patch.object(
            writer,
            "_connect",
            side_effect=AssertionError("replaced database connection opened"),
        ), self.assertRaises(DatabaseIdentityChangedError) as failure:
            writer.apply_new_files(
                "writer_root",
                [self._strict_registration_row(file_path, relative_path="database-replacement.jpg")],
                root_path=self.root,
                expected_database_identity=expected,
            )
        self.assertEqual(failure.exception.stage, "before_writer_connection")
        self.assertEqual(self._file_count(), before_files)

    def test_primary_failure_survives_secondary_rollback_failure(self) -> None:
        file_path = self.root / "rollback-diagnostics.jpg"
        file_path.write_bytes(b"rollback-diagnostics")
        writer = ControlledSQLiteWriter(self.db_path)
        before_files = self._file_count()
        real_connection = writer._connect()

        class RollbackFailingConnection:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def rollback(self):
                raise OSError("injected rollback failure")

            def close(self):
                self.connection.close()

        proxy = RollbackFailingConnection(real_connection)
        with mock.patch.object(writer, "_connect", return_value=proxy), mock.patch.object(
            writer,
            "_validate_registration_batch",
            side_effect=RegistrationDeadlineExceededError("injected_stage"),
        ), self.assertRaises(RegistrationDeadlineExceededError) as failure:
            writer.apply_new_files(
                "writer_root",
                [self._strict_registration_row(file_path, relative_path="rollback-diagnostics.jpg")],
                root_path=self.root,
            )
        self.assertEqual(failure.exception.stage, "injected_stage")
        self.assertIsInstance(failure.exception.rollback_failure, OSError)
        self.assertFalse(failure.exception.rollback_proven)
        self.assertTrue(
            any("recovery is unproven" in note for note in failure.exception.__notes__)
        )
        self.assertEqual(self._file_count(), before_files)

    def test_hash_recheck_blocks_same_stat_content_change_before_commit(self) -> None:
        file_path = self.root / "same-stat-hash.jpg"
        file_path.write_bytes(b"AAAA")
        before = file_path.stat()
        before_files = self._file_count()
        row = self._strict_registration_row(file_path, relative_path="same-stat-hash.jpg")
        row["_expected_sha256"] = hashlib.sha256(b"AAAA").hexdigest()

        def mutate_after_first_filesystem_check() -> str:
            file_path.write_bytes(b"BBBB")
            os.utime(file_path, ns=(before.st_atime_ns, before.st_mtime_ns))
            return "662259c4-7302-43a8-b888-5d7367a63502"

        writer = ControlledSQLiteWriter(
            self.db_path,
            asset_id_factory=mutate_after_first_filesystem_check,
        )
        result = writer.apply_new_files("writer_root", [row], root_path=self.root)
        after = file_path.stat()
        if before.st_ctime_ns != after.st_ctime_ns:
            self.skipTest("filesystem cannot reproduce a same-stat mutation")
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.conflict_count, 1)
        self.assertIn("SHA-256 changed", result.conflict_rows[0]["conflict_reason"])
        self.assertEqual(self._file_count(), before_files)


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
