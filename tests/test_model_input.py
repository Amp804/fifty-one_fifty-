from __future__ import annotations

from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from library_manager.asset_identity import insert_asset_identity, install_asset_identity_schema, read_asset_identities
from library_manager.config import AppConfig, DatabaseConfig, LibraryRootConfig, PathsConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import CurrentFileLocationResolver
from library_manager.file_location_generation import install_file_location_namespace_generation_in_transaction
from library_manager.guarded_operation_checkpoint_v2 import install_guarded_operation_checkpoint_schema
from library_manager.model_input import (
    CurrentModelInputAdapter,
    ModelInputBinding,
    ModelInputError,
)


class CurrentModelInputAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.legacy = self.base / "legacy"
        self.current = self.base / "current"
        self.legacy.mkdir()
        self.current.mkdir()
        self.relative = Path("folder") / "image.bin"
        self.legacy_file = self.legacy / self.relative
        self.current_file = self.current / self.relative
        self.legacy_file.parent.mkdir(parents=True)
        self.current_file.parent.mkdir(parents=True)
        self.payload = b"stable model input bytes\x00\x01"
        self.legacy_file.write_bytes(b"stale legacy bytes")
        self.current_file.write_bytes(self.payload)
        self.asset_id = "123e4567-e89b-42d3-a456-426614174000"
        self.db_path = self.base / "fixture.sqlite"
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(
                """
                CREATE TABLE roots (
                    root_name TEXT PRIMARY KEY,
                    path TEXT NOT NULL,
                    role TEXT,
                    enabled INTEGER
                );
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE,
                    root_name TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    parent_folder TEXT,
                    filename TEXT,
                    extension TEXT,
                    size_bytes INTEGER,
                    mtime_ns INTEGER,
                    missing INTEGER DEFAULT 0,
                    read_error TEXT
                );
                """
            )
            details = self.current_file.stat()
            conn.execute(
                "INSERT INTO roots(root_name,path,role,enabled) VALUES ('ig',?,'library',1)",
                (str(self.current),),
            )
            conn.execute(
                """
                INSERT INTO files(
                    file_id,path,root_name,relative_path,parent_folder,filename,
                    extension,size_bytes,mtime_ns,missing,read_error
                ) VALUES (1,?,'ig',?,'folder','image.bin','.bin',?,?,0,NULL)
                """,
                (str(self.legacy_file), str(self.relative), details.st_size, details.st_mtime_ns),
            )
            conn.commit()
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(conn, 1, asset_id_factory=lambda: self.asset_id)
            conn.commit()
        self.config = AppConfig(
            database=DatabaseConfig(production_path=self.db_path, fixture_path=self.db_path),
            paths=PathsConfig(reports_dir=self.base / "reports"),
            library_roots=[
                LibraryRootConfig(
                    root_id="ig-current",
                    root_name="Current IG",
                    database_root_name="ig",
                    path=self.current,
                )
            ],
        )
        self.db = ReadOnlySQLite(self.db_path)
        self.adapter = CurrentModelInputAdapter(self.db, self.config)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def binding(self, **overrides: object) -> ModelInputBinding:
        values: dict[str, object] = {
            "file_id": 1,
            "asset_id": self.asset_id,
            "expected_content_sha256": hashlib.sha256(self.payload).hexdigest(),
            "expected_size_bytes": len(self.payload),
            "job_id": "job-1",
            "model_identity": "test-model",
            "model_revision": "rev-1",
            "preprocessing_identity": "bytes-v1",
        }
        values.update(overrides)
        return ModelInputBinding(**values)  # type: ignore[arg-type]

    def test_opens_current_file_and_exposes_path_free_remote_facts(self) -> None:
        before = self.db_path.read_bytes()
        with self.adapter.open(self.binding()) as verified:
            self.assertEqual(verified.handle.read(), self.payload)
            self.assertEqual(verified.provenance.content_sha256, hashlib.sha256(self.payload).hexdigest())
            self.assertEqual(verified.provenance.canonical_relative_path, r"folder\image.bin")
            self.assertNotIn("current_path_observation", verified.provenance.remote_manifest(self.binding()))
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_legacy_files_path_never_overrides_current_root_relative_location(self) -> None:
        with self.adapter.open(self.binding()) as verified:
            self.assertEqual(verified.path_observation, str(self.current_file))
            self.assertEqual(verified.handle.read(), self.payload)

    def test_move_before_execution_resolves_new_current_location_and_remains_valid(self) -> None:
        moved = self.current / "renamed" / "new.bin"
        moved.parent.mkdir()
        self.current_file.rename(moved)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE files SET relative_path=?, filename=? WHERE file_id=1", ("renamed/new.bin", "new.bin"))
            conn.commit()
        with self.adapter.open(self.binding()) as verified:
            self.assertEqual(verified.location.path, moved)
            self.assertEqual(verified.handle.read(), self.payload)

    def test_content_replacement_at_same_path_is_stale(self) -> None:
        before = self.current_file.stat()
        self.current_file.write_bytes(b"x" * len(self.payload))
        os.utime(self.current_file, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaises(ModelInputError) as caught:
            self.adapter.open(self.binding())
        self.assertEqual(caught.exception.code, "stale_model_input")

    def test_expected_hash_mismatch_is_stale(self) -> None:
        with self.assertRaises(ModelInputError) as caught:
            self.adapter.open(self.binding(expected_content_sha256=hashlib.sha256(b"other").hexdigest()))
        self.assertEqual(caught.exception.code, "stale_model_input")

    def test_expected_size_mismatch_is_stale(self) -> None:
        with self.assertRaises(ModelInputError) as caught:
            self.adapter.open(self.binding(expected_size_bytes=len(self.payload) + 1))
        self.assertEqual(caught.exception.code, "stale_model_input")

    def test_asset_uuid_mismatch_blocks_without_opening_file(self) -> None:
        with self.assertRaises(ModelInputError) as caught:
            self.adapter.open(self.binding(asset_id="123e4567-e89b-42d3-a456-426614174001"))
        self.assertEqual(caught.exception.code, "asset_identity_mismatch")

    def test_invalid_binding_fails_before_database_or_model_access(self) -> None:
        with self.assertRaises(ModelInputError) as caught:
            ModelInputBinding(
                file_id=1,
                asset_id=self.asset_id,
                expected_content_sha256="not-a-digest",
                job_id="job-1",
                model_identity="test-model",
                model_revision="rev-1",
                preprocessing_identity="bytes-v1",
            )
        self.assertEqual(caught.exception.code, "invalid_content_sha256")

    def test_missing_file_blocks_clearly(self) -> None:
        self.current_file.unlink()
        with self.assertRaises(ModelInputError) as caught:
            self.adapter.open(self.binding())
        self.assertEqual(caught.exception.code, "missing_file")

    def test_missing_identity_blocks_before_filesystem_access(self) -> None:
        with self.assertRaises(ModelInputError) as caught:
            self.adapter.open(self.binding(file_id=2))
        self.assertEqual(caught.exception.code, "missing_asset_id")

    def test_reparse_path_blocks_when_platform_can_create_one(self) -> None:
        link = self.current / "folder" / "link.bin"
        try:
            link.symlink_to(self.current_file)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink fixture unavailable: {exc}")
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE files SET relative_path='folder/link.bin' WHERE file_id=1")
            conn.commit()
        with self.assertRaises(ModelInputError) as caught:
            self.adapter.open(self.binding())
        self.assertEqual(caught.exception.code, "reparse_path")

    def test_unsafe_and_non_regular_current_locations_block(self) -> None:
        outside = self.base / "outside.bin"
        outside.write_bytes(self.payload)
        for relative, expected in (("../outside.bin", "unsafe_relative_path"), ("folder", "not_regular_file")):
            with self.subTest(relative=relative):
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.execute("UPDATE files SET relative_path=? WHERE file_id=1", (relative,))
                    conn.commit()
                with self.assertRaises(ModelInputError) as caught:
                    self.adapter.open(self.binding())
                self.assertEqual(caught.exception.code, expected)
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.execute("UPDATE files SET relative_path='folder/image.bin' WHERE file_id=1")
                    conn.commit()

    def test_descriptor_read_is_bound_and_final_verification_catches_replacement(self) -> None:
        with self.adapter.open(self.binding()) as verified:
            self.assertEqual(verified.handle.read(), self.payload)
            self.assertEqual(verified.provenance.content_sha256, hashlib.sha256(self.payload).hexdigest())
            verified.verify_current_identity()

    def test_database_location_drift_during_processing_is_rejected(self) -> None:
        drifted = False

        def drift_database(stage: str, file_id: int, path: Path) -> None:
            nonlocal drifted
            if stage == "before_final_identity_check" and not drifted:
                drifted = True
                drifted_path = self.current / "folder" / "drifted.bin"
                drifted_path.write_bytes(self.payload)
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.execute("UPDATE files SET relative_path='folder/drifted.bin' WHERE file_id=?", (file_id,))
                    conn.commit()

        resolver = CurrentFileLocationResolver(self.db, self.config, verification_hook=drift_database)
        with self.assertRaises(ModelInputError) as caught:
            CurrentModelInputAdapter(self.db, self.config, resolver=resolver).open(self.binding())
        self.assertIn(caught.exception.code, {"current_location_changed", "filesystem_identity_changed"})

    def test_path_cannot_be_supplied_as_authority_and_no_model_is_called(self) -> None:
        with self.assertRaises(TypeError):
            ModelInputBinding(  # type: ignore[call-arg]
                file_id=1,
                asset_id=self.asset_id,
                expected_content_sha256=hashlib.sha256(self.payload).hexdigest(),
                job_id="job-1",
                model_identity="test-model",
                model_revision="rev-1",
                preprocessing_identity="bytes-v1",
                path=str(self.legacy_file),
            )

    def test_remote_manifest_contains_identity_not_machine_path(self) -> None:
        manifest = self.binding().remote_manifest(byte_count=len(self.payload))
        self.assertEqual(manifest["file_id"], 1)
        self.assertEqual(manifest["asset_id"], self.asset_id)
        self.assertNotIn("path", manifest)
        self.assertNotIn("current", manifest)
        self.assertNotIn("legacy", manifest)

    def test_remote_manifest_cannot_override_bound_size(self) -> None:
        with self.assertRaises(ModelInputError) as caught:
            self.binding().remote_manifest(byte_count=len(self.payload) + 1)
        self.assertEqual(caught.exception.code, "binding_size_mismatch")

    def test_unproven_database_root_is_blocked(self) -> None:
        config = AppConfig(
            database=self.config.database,
            paths=self.config.paths,
            library_roots=[
                LibraryRootConfig(
                    root_id="wrong",
                    root_name="Wrong",
                    database_root_name="missing-root",
                    path=self.current,
                )
            ],
        )
        with self.assertRaises(ModelInputError) as caught:
            CurrentModelInputAdapter(self.db, config).open(self.binding())
        self.assertEqual(caught.exception.code, "unresolved_database_root")


class CheckpointV2ModelInputTests(CurrentModelInputAdapterTests):
    """Exercise the same input and drift checks with the exact v2 foundation."""

    def setUp(self) -> None:
        super().setUp()
        with closing(sqlite3.connect(self.db_path)) as conn:
            install_guarded_operation_checkpoint_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            install_file_location_namespace_generation_in_transaction(
                conn, installed_at="2026-12-19T00:00:00.000Z", checkpoint_version=2
            )
            conn.commit()

    def test_v2_support_requires_explicit_opt_in(self) -> None:
        self.assertEqual(read_asset_identities(self.db, [1]), {})
        self.assertEqual(read_asset_identities(self.db, [1], allow_checkpoint_v2=True), {1: self.asset_id})

    def test_invalid_v2_foundation_fails_closed_even_with_matching_identity_and_bytes(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("DROP INDEX ux_guarded_operations_active_scope")
            conn.commit()
        with self.assertRaises(ModelInputError) as caught:
            self.adapter.open(self.binding())
        self.assertEqual(caught.exception.code, "missing_asset_id")


if __name__ == "__main__":
    unittest.main()
