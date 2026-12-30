from __future__ import annotations

from contextlib import closing
import ctypes
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

if os.name == "nt":
    from ctypes import wintypes

import library_manager.managed_file_move as move_module
from library_manager.asset_identity import (
    ASSET_IDENTITY_TABLE,
    insert_asset_identity,
    install_asset_identity_schema,
)
from library_manager.guarded_operation_checkpoint import (
    GuardedOperationCommitOutcomeError,
    install_guarded_operation_checkpoint_schema,
)
from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import CurrentFileLocationResolver
from library_manager.managed_file_move import (
    MOVE_ACKNOWLEDGEMENT,
    ManagedFileMoveExecutor,
    ManagedFileMoveRequest,
)


FILES_DDL = """
CREATE TABLE files (
    file_id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    root_name TEXT NOT NULL,
    role TEXT,
    priority INTEGER,
    phase TEXT,
    relative_path TEXT NOT NULL,
    parent_folder TEXT,
    top_folder TEXT,
    filename TEXT NOT NULL,
    stem TEXT,
    extension TEXT,
    size_bytes INTEGER,
    mtime_ns INTEGER,
    width INTEGER,
    height INTEGER,
    image_pixels INTEGER,
    ig_timestamp_ms INTEGER,
    first_seen TEXT,
    last_seen TEXT,
    last_changed TEXT,
    missing INTEGER DEFAULT 0,
    needs_metadata INTEGER DEFAULT 1,
    needs_face_embedding INTEGER DEFAULT 0,
    needs_image_embedding INTEGER DEFAULT 0,
    needs_tag_normalization INTEGER DEFAULT 1,
    read_error TEXT,
    face_status TEXT,
    face_count INTEGER,
    primary_face_score REAL,
    primary_face_area_ratio REAL,
    primary_face_center_score REAL,
    extra_face_count INTEGER,
    face_processed_at TEXT
)
"""


def _windows_long_path(path: Path) -> Path:
    """Return an existing directory's canonical long Windows pathname."""
    resolved = path.resolve(strict=True)
    if os.name != "nt":
        return resolved
    get_long_path_name = ctypes.WinDLL("kernel32", use_last_error=True).GetLongPathNameW
    get_long_path_name.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_long_path_name.restype = wintypes.DWORD
    source = str(resolved)
    capacity = 512
    while True:
        buffer = ctypes.create_unicode_buffer(capacity)
        length = int(get_long_path_name(source, buffer, capacity))
        if length == 0:
            error = ctypes.get_last_error()
            raise OSError(error, f"GetLongPathNameW failed for {source!r}")
        if length < capacity - 1:
            return Path(buffer.value)
        capacity = length + 1


def _windows_short_path(path: Path) -> Path | None:
    """Return a real 8.3 alias when the filesystem provides one."""
    if os.name != "nt":
        return None
    get_short_path_name = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    get_short_path_name.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_short_path_name.restype = wintypes.DWORD
    source = str(path.resolve(strict=True))
    capacity = 512
    while True:
        buffer = ctypes.create_unicode_buffer(capacity)
        length = int(get_short_path_name(source, buffer, capacity))
        if length == 0:
            return None
        if length < capacity - 1:
            alias = Path(buffer.value)
            return alias if os.path.normcase(str(alias)) != os.path.normcase(source) else None
        capacity = length + 1


class ManagedFileMoveTests(unittest.TestCase):
    def setUp(self) -> None:
        # GitHub-hosted Windows runners can expose %TEMP% through an 8.3
        # alias (for example ``C:\\Users\\RUNNER~1``).  The mover correctly
        # rejects such configured roots, so create fixtures beneath the
        # canonical long-form parent instead of weakening product validation.
        temp_parent = _windows_long_path(Path(tempfile.gettempdir()))
        self.tmp = tempfile.TemporaryDirectory(dir=str(temp_parent))
        self.base = Path(self.tmp.name)
        self.source_root = self.base / "source"
        self.destination_root = self.base / "decided"
        self.source_root.mkdir()
        self.destination_root.mkdir()
        (self.destination_root / "people" / "example").mkdir(parents=True)
        self.db = self.base / "fixture.sqlite"
        self.config = self.base / "config.json"
        self.manifest = self.base / "moves.json"
        self.source = self.source_root / "incoming" / "image.jpg"
        self.source.parent.mkdir()
        self.source.write_bytes(b"fixture-image-content")
        self.asset_id = "00000000-0000-4000-8000-000000000001"
        self._create_database()
        self.config.write_text(
            json.dumps(
                {
                    "database": {"production_path": str(self.base / "not-production.sqlite"), "fixture_path": str(self.db)},
                    "library_roots": [
                        {"root_id": "source", "name": "source", "path": str(self.source_root), "database_root_name": "source_db"},
                        {"root_id": "decided_good", "name": "decided", "path": str(self.destination_root), "database_root_name": "decided_db"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        self._write_manifest()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_database(self) -> None:
        details = os.stat(self.source)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute(FILES_DDL)
            conn.execute("CREATE TABLE roots(root_name TEXT PRIMARY KEY,path TEXT,role TEXT,enabled INTEGER)")
            conn.execute("CREATE TABLE fixture_model_outputs(file_id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
            conn.executemany(
                "INSERT INTO roots(root_name,path,role,enabled) VALUES(?,?,?,1)",
                (("source_db", str(self.source_root), "intake"), ("decided_db", str(self.destination_root), "archive")),
            )
            conn.execute(
                "INSERT INTO files(file_id,path,root_name,relative_path,parent_folder,top_folder,filename,stem,extension,size_bytes,mtime_ns) VALUES(1,?,?,?,?,?,?,?,?,?,?)",
                (str(self.source), "source_db", r"incoming\image.jpg", "incoming", "incoming", "image.jpg", "image", ".jpg", details.st_size, details.st_mtime_ns),
            )
            conn.execute("INSERT INTO fixture_model_outputs(file_id,payload) VALUES(1,'preserved-model-row')")
            conn.commit()
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(conn, 1, asset_id_factory=lambda: self.asset_id, assignment_source="move.test")
            conn.commit()
            install_guarded_operation_checkpoint_schema(conn)

    def _write_manifest(self, *, file_id: int = 1, relative: str = r"people\example\image.jpg") -> None:
        self.manifest.write_text(
            json.dumps({"moves": [{"file_id": file_id, "destination_root_id": "decided_good", "destination_relative_path": relative}]}),
            encoding="utf-8",
        )

    def _set_stored_path(self, path: str) -> None:
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE files SET path=? WHERE file_id=1", (path,))
            conn.commit()

    def _add_registered_file(
        self, file_id: int, root: Path, database_root: str, relative: str, content: bytes
    ) -> Path:
        path = root.joinpath(*relative.split("\\"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        details = path.stat()
        pure = Path(relative.replace("\\", "/"))
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "INSERT INTO files(file_id,path,root_name,relative_path,parent_folder,top_folder,filename,stem,extension,size_bytes,mtime_ns) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (file_id, str(path), database_root, relative, str(pure.parent), pure.parts[0] if len(pure.parts) > 1 else "", pure.name, pure.stem, pure.suffix.lower(), details.st_size, details.st_mtime_ns),
            )
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(
                conn, file_id,
                asset_id_factory=lambda: f"00000000-0000-4000-8000-{file_id:012d}",
                assignment_source="move.test",
            )
            conn.commit()
        return path

    def _add_nested_destination_root(self) -> Path:
        nested = self.destination_root / "people"
        payload = json.loads(self.config.read_text(encoding="utf-8"))
        payload["library_roots"].append(
            {
                "root_id": "decided_nested",
                "name": "decided nested",
                "path": str(nested),
                "database_root_name": "decided_nested_db",
            }
        )
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute(
                "INSERT INTO roots(root_name,path,role,enabled) VALUES(?,?,?,1)",
                ("decided_nested_db", str(nested), "archive"),
            )
            conn.commit()
        return nested

    def _add_container_root(
        self, *, root_id: str = "working_sets", name: str = "working sets",
        database_root_name: str | None = None,
    ) -> Path:
        payload = json.loads(self.config.read_text(encoding="utf-8"))
        root: dict[str, object] = {
            "root_id": root_id,
            "name": name,
            "path": str(self.base),
            "role": "library",
        }
        if database_root_name is not None:
            root["database_root_name"] = database_root_name
        payload["library_roots"].append(root)
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        return self.base

    def _request(self, **changes: object) -> ManagedFileMoveRequest:
        values: dict[str, object] = {
            "database_path": self.db,
            "manifest_path": self.manifest,
            "config_path": self.config,
            "requested_by": "test.operator",
            "reason": "synthetic managed move",
            "profile": "fixture",
        }
        values.update(changes)
        return ManagedFileMoveRequest(**values)  # type: ignore[arg-type]

    def _preview(self) -> dict[str, object]:
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(result["status"], "preview", result)
        return result

    def _production_v2(self, **kwargs):
        from library_manager import guarded_operation_checkpoint_v2 as v2
        from library_manager.file_location_generation import install_file_location_namespace_generation_in_transaction
        from library_manager.production_move_v2 import ProductionV2MoveExecutor

        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            v2.migrate_guarded_operation_checkpoint_v1_to_v2(
                conn, acknowledgement="MIGRATE_GUARDED_CHECKPOINT_V1_TO_V2_WITH_VERIFIED_BACKUP"
            )
            conn.execute("BEGIN IMMEDIATE")
            install_file_location_namespace_generation_in_transaction(
                conn, installed_at="2026-12-19T00:00:00.000Z", checkpoint_version=2
            )
            conn.commit()
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["database"]["production_path"] = str(self.db)
        self.config.write_text(json.dumps(config), encoding="utf-8")
        patch = mock.patch.dict(os.environ, {"LIBRARY_MANAGER_CONFIG": str(self.config)})
        patch.start()
        self.addCleanup(patch.stop)
        backup = tempfile.TemporaryDirectory(dir=self.base.parent)
        self.addCleanup(backup.cleanup)
        directory = Path(backup.name)
        executor = ProductionV2MoveExecutor(directory, **kwargs)
        result = executor.preview(self._request(profile="production"))
        self.assertEqual(result["status"], "preview", result)
        apply = self._request(profile="production", apply=True, preview_digest=result["preview_digest"],
                              acknowledgement=MOVE_ACKNOWLEDGEMENT)
        return executor, apply, directory

    def test_production_v2_verified_backup_and_location_move(self):
        executor, request, directory = self._production_v2()
        result = executor.apply(request)
        self.assertEqual(result["status"], "complete", result)
        self.assertTrue(result["backup"]["postpublication_verified"])
        self.assertFalse(self.source.exists())
        destination = self.destination_root / "people" / "example" / "image.jpg"
        self.assertEqual(destination.read_bytes(), b"fixture-image-content")
        for db, expected in ((self.db, destination), (directory / result["backup"]["name"], self.source)):
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
                self.assertEqual(conn.execute("SELECT file_id,path FROM files").fetchone(), (1, str(expected)))
                self.assertEqual(conn.execute("SELECT file_id,asset_id FROM asset_identities").fetchone(), (1, self.asset_id))
                self.assertEqual(conn.execute("SELECT file_id FROM fixture_model_outputs").fetchone(), (1,))

    def test_production_v2_stale_generation(self):
        executor, request, directory = self._production_v2()
        self._set_stored_path(str(self.source.with_name("different.jpg")))
        result = executor.apply(request)
        self.assertEqual(result["failure_classification"], "stale_preview", result)
        self.assertTrue(self.source.exists())
        self.assertEqual(list(directory.iterdir()), [])

    def test_production_v2_destination_conflict(self):
        executor, request, directory = self._production_v2()
        destination = self.destination_root / "people" / "example" / "image.jpg"
        destination.write_bytes(b"other file")
        result = executor.apply(request)
        self.assertEqual(result["failure_classification"], "destination_exists", result)
        self.assertEqual(destination.read_bytes(), b"other file")
        self.assertTrue(self.source.exists())
        self.assertEqual(list(directory.iterdir()), [])

    def test_production_v2_recovers_after_rename_before_database_commit(self):
        from dataclasses import replace
        from library_manager.guarded_operation_checkpoint_v2 import GuardedEffectConnection
        from library_manager.production_move_v2 import ProductionV2MoveExecutor

        second = self._add_registered_file(2, self.source_root, "source_db", r"incoming\second.jpg", b"second file")
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        manifest["moves"].append(
            {"file_id": 2, "destination_root_id": "decided_good",
             "destination_relative_path": r"people\example\second.jpg"}
        )
        self.manifest.write_text(json.dumps(manifest), encoding="utf-8")

        execute = GuardedEffectConnection.execute

        def fail_database_update(connection, sql, parameters=()):
            if sql.startswith("UPDATE main.files SET path=") and not second.exists():
                raise sqlite3.OperationalError("simulated catalog update failure after second rename")
            return execute(connection, sql, parameters)

        executor, request, directory = self._production_v2()
        with mock.patch.object(GuardedEffectConnection, "execute", fail_database_update):
            blocked = executor.apply(request)
        self.assertEqual(blocked["head_checkpoint_type"], "prepared", blocked)
        self.assertEqual(blocked["files_moved"], 1)
        self.assertFalse(self.source.exists())
        self.assertFalse(second.exists())
        self.assertTrue(blocked["backup_created"])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT path FROM files WHERE file_id=2").fetchone(), (str(second),))
        resume = replace(request, apply=False, resume=True, operation_id=blocked["operation_id"])
        resumed = ProductionV2MoveExecutor(directory).resume(resume)
        self.assertEqual(resumed["status"], "complete", resumed)
        self.assertEqual(resumed["files_moved"], 2)
        self.assertEqual(resumed["backup"]["backup_name"], blocked["backup"]["name"])
        self.assertEqual(len(list(directory.glob("*.sqlite"))), 1)

    def test_production_v2_blocks_recovery_if_backup_changes(self):
        from dataclasses import replace
        from library_manager.production_move_v2 import ProductionV2MoveExecutor

        def interrupt(source, destination):
            raise OSError("simulated post-rename interruption")

        executor, request, directory = self._production_v2(physical_rename_completed_hook=interrupt)
        blocked = executor.apply(request)
        self.assertEqual(blocked["head_checkpoint_type"], "prepared", blocked)
        with (directory / blocked["backup"]["name"]).open("ab") as backup:
            backup.write(b"changed backup")
        resume = replace(request, apply=False, resume=True, operation_id=blocked["operation_id"])
        result = ProductionV2MoveExecutor(directory).resume(resume)
        self.assertEqual(result["failure_classification"], "recovery_backup_unverified", result)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT path FROM files").fetchone(), (str(self.source),))

    def test_preview_is_zero_mutation_and_binds_authoritative_identity(self) -> None:
        before = self.db.read_bytes()
        result = self._preview()
        self.assertEqual(result["move_count"], 1)
        move = result["descriptor"]["moves"][0]  # type: ignore[index]
        self.assertEqual(move["asset_id"], self.asset_id)
        self.assertEqual(move["source"]["relative_path"], r"incoming\image.jpg")
        self.assertTrue(self.source.exists())
        self.assertFalse((self.destination_root / "people" / "example" / "image.jpg").exists())
        self.assertEqual(self.db.read_bytes(), before)

    def test_legacy_stored_path_preview_binds_database_and_physical_facts(self) -> None:
        legacy = r"G:\old_root\decided\good\image.jpg"
        self._set_stored_path(legacy)
        result = self._preview()
        move = result["descriptor"]["moves"][0]  # type: ignore[index]
        self.assertEqual(move["source"]["stored_path"], legacy)
        self.assertEqual(move["source"]["absolute_path"], str(self.source))
        self.assertNotEqual(move["source"]["stored_path"], move["source"]["absolute_path"])

    def test_legacy_stored_path_apply_updates_destination_path_and_preserves_identity(self) -> None:
        self._set_stored_path(r"G:\old_root\decided\good\image.jpg")
        preview = self._preview()
        before_identity = (self.source.stat().st_dev, self.source.stat().st_ino)
        result = ManagedFileMoveExecutor().apply(
            self._request(
                apply=True, preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id="00000000-0000-4000-8000-000000000113",
            )
        )
        self.assertEqual(result["status"], "complete", result)
        destination = self.destination_root / "people" / "example" / "image.jpg"
        self.assertFalse(self.source.exists())
        self.assertTrue(destination.exists())
        self.assertEqual((destination.stat().st_dev, destination.stat().st_ino), before_identity)
        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute(
                f"SELECT file_id,path,root_name,relative_path,asset_id FROM files JOIN {ASSET_IDENTITY_TABLE} USING(file_id)"
            ).fetchone()
            chain = conn.execute(
                "SELECT checkpoint_type,batch_number FROM guarded_operation_checkpoints ORDER BY sequence_number"
            ).fetchall()
        self.assertEqual(row, (1, str(destination), "decided_db", r"people\example\image.jpg", self.asset_id))
        self.assertEqual(chain, [("prepared", 1), ("mapping_applied", 1), ("committed", 1), ("complete", 1)])

    def test_legacy_stored_path_resume_after_rename_uses_database_fact(self) -> None:
        self._set_stored_path(r"G:\old_root\decided\good\image.jpg")
        preview = self._preview()
        destination = self.destination_root / "people" / "example" / "image.jpg"

        def rename_then_interrupt(source: Path, target: Path) -> None:
            os.rename(source, target)
            raise OSError("synthetic interruption after rename")

        operation_id = "00000000-0000-4000-8000-000000000114"
        first = ManagedFileMoveExecutor(rename_no_replace=rename_then_interrupt).apply(
            self._request(
                apply=True, preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id,
            )
        )
        self.assertEqual(first["status"], "blocked", first)
        self.assertFalse(self.source.exists())
        self.assertTrue(destination.exists())
        resumed = ManagedFileMoveExecutor().resume(
            self._request(
                apply=True, resume=True, preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id,
            )
        )
        self.assertEqual(resumed["status"], "complete", resumed)
        self.assertEqual(resumed["operation_id"], operation_id)
        self.assertEqual(resumed["files_moved"], 1)
        self.assertEqual(resumed["uuid_values_changed"], 0)

    def test_legacy_stored_path_drift_after_preview_blocks(self) -> None:
        self._set_stored_path(r"G:\old_root\decided\good\image.jpg")
        preview = self._preview()
        self._set_stored_path(r"G:\different\image.jpg")
        result = ManagedFileMoveExecutor().apply(
            self._request(
                apply=True, preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
            )
        )
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(result["failure_classification"], "stale_preview", result)
        self.assertTrue(self.source.exists())

    def test_configured_short_alias_root_is_rejected(self) -> None:
        alias = _windows_short_path(self.source_root)
        if alias is None:
            self.skipTest("filesystem does not provide a distinct 8.3 alias")
        payload = json.loads(self.config.read_text(encoding="utf-8"))
        payload["library_roots"][0]["path"] = str(alias)
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(result["failure_classification"], "filesystem_root_alias", result)

    def test_apply_moves_one_file_updates_location_and_preserves_identity(self) -> None:
        preview = self._preview()
        before_identity = (self.source.stat().st_dev, self.source.stat().st_ino)
        result = ManagedFileMoveExecutor().apply(
            self._request(
                apply=True, preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id="00000000-0000-4000-8000-000000000111",
            )
        )
        self.assertEqual(result["status"], "complete", result)
        destination = self.destination_root / "people" / "example" / "image.jpg"
        self.assertFalse(self.source.exists())
        self.assertEqual(destination.read_bytes(), b"fixture-image-content")
        self.assertEqual((destination.stat().st_dev, destination.stat().st_ino), before_identity)
        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute(
                f"SELECT f.file_id,f.path,f.root_name,f.relative_path,f.filename,f.stem,f.extension,ai.asset_id FROM files f JOIN {ASSET_IDENTITY_TABLE} ai ON ai.file_id=f.file_id"
            ).fetchone()
            operation = conn.execute("SELECT lifecycle,head_checkpoint_type,head_batch_number FROM guarded_operations").fetchone()
            model_row = conn.execute("SELECT payload FROM fixture_model_outputs WHERE file_id=1").fetchone()
        self.assertEqual(row, (1, str(destination), "decided_db", r"people\example\image.jpg", "image.jpg", "image", ".jpg", self.asset_id))
        self.assertEqual(operation, ("complete", "complete", 1))
        self.assertEqual(model_row, ("preserved-model-row",))
        resolved = CurrentFileLocationResolver(
            ReadOnlySQLite(self.db), load_config(self.config)
        ).resolve_file_id(1)
        self.assertEqual(resolved.path, destination)

    def test_same_root_rename_preserves_file_and_asset_identity(self) -> None:
        (self.source_root / "renamed").mkdir()
        self.manifest.write_text(json.dumps({"moves": [{
            "file_id": 1, "destination_root_id": "source",
            "destination_relative_path": r"renamed\same-file.jpg",
        }]}), encoding="utf-8")
        preview = self._preview()
        result = ManagedFileMoveExecutor().apply(
            self._request(
                apply=True, preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id="00000000-0000-4000-8000-000000000112",
            )
        )
        self.assertEqual(result["status"], "complete", result)
        destination = self.source_root / "renamed" / "same-file.jpg"
        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute(
                f"SELECT f.file_id,f.root_name,f.relative_path,ai.asset_id FROM files f JOIN {ASSET_IDENTITY_TABLE} ai ON ai.file_id=f.file_id"
            ).fetchone()
            counts = conn.execute(
                f"SELECT COUNT(*),COUNT(DISTINCT asset_id) FROM {ASSET_IDENTITY_TABLE}"
            ).fetchone()
        self.assertEqual(destination.read_bytes(), b"fixture-image-content")
        self.assertEqual(row, (1, "source_db", r"renamed\same-file.jpg", self.asset_id))
        self.assertEqual(counts, (1, 1))

    def test_stale_preview_and_missing_acknowledgement_block_without_mutation(self) -> None:
        preview = self._preview()
        stale = ManagedFileMoveExecutor().apply(
            self._request(apply=True, preview_digest="0" * 64, acknowledgement=MOVE_ACKNOWLEDGEMENT)
        )
        missing_ack = ManagedFileMoveExecutor().apply(
            self._request(apply=True, preview_digest=preview["preview_digest"])
        )
        self.assertEqual(stale["failure_classification"], "stale_preview")
        self.assertEqual(missing_ack["failure_classification"], "acknowledgement_invalid")
        self.assertTrue(self.source.exists())

    @unittest.skipUnless(os.name == "nt", "Windows configuration lease contract")
    def test_configuration_lease_blocks_overwrite_replace_rename_and_delete(self) -> None:
        preview = self._preview()
        replacement = self.base / "replacement-config.json"
        replacement.write_text(self.config.read_text(encoding="utf-8"), encoding="utf-8")
        renamed = self.base / "renamed-config.json"
        attempts: list[str] = []

        def attack(_source: Path, _destination: Path) -> None:
            operations = (
                ("overwrite", lambda: self.config.write_text("{}", encoding="utf-8")),
                ("replace", lambda: os.replace(replacement, self.config)),
                ("rename", lambda: os.rename(self.config, renamed)),
                ("delete", lambda: self.config.unlink()),
            )
            for label, operation in operations:
                with self.assertRaises(OSError):
                    operation()
                attempts.append(label)

        result = ManagedFileMoveExecutor(critical_boundary_hook=attack).apply(
            self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id="00000000-0000-4000-8000-000000000120",
            )
        )
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(attempts, ["overwrite", "replace", "rename", "delete"])
        resolved = CurrentFileLocationResolver(
            ReadOnlySQLite(self.db), load_config(self.config)
        ).resolve_file_id(1)
        self.assertTrue(resolved.path.exists())
        self.config.write_text(self.config.read_text(encoding="utf-8"), encoding="utf-8")

    @unittest.skipUnless(os.name == "nt", "Windows configuration lease contract")
    def test_configuration_lease_fails_closed_behind_incompatible_writer(self) -> None:
        handle = move_module._create_file_handle(
            self.config,
            access=0x40000000,
            share=0x00000001 | 0x00000002 | 0x00000004,
            flags=move_module._FILE_ATTRIBUTE_NORMAL,
            classification="test_writer_open_failed",
        )
        try:
            result = ManagedFileMoveExecutor().preview(self._request())
        finally:
            move_module._close_windows_handle(handle)
        self.assertEqual(result["failure_classification"], "configuration_lease_unavailable")
        self.assertTrue(self.source.exists())

    def test_digest_is_deterministic_and_manifest_order_is_normalized(self) -> None:
        self._add_registered_file(2, self.source_root, "source_db", r"incoming\second.jpg", b"second")
        moves = [
            {"file_id": 1, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\image.jpg"},
            {"file_id": 2, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\second.jpg"},
        ]
        self.manifest.write_text(json.dumps({"moves": list(reversed(moves))}), encoding="utf-8")
        reversed_result = self._preview()
        self.manifest.write_text(json.dumps({"moves": moves}), encoding="utf-8")
        forward_result = self._preview()
        self.assertEqual(reversed_result["preview_digest"], forward_result["preview_digest"])
        self.assertEqual([row["file_id"] for row in forward_result["descriptor"]["moves"]], [1, 2])  # type: ignore[index]

    def test_destination_or_source_drift_after_preview_blocks(self) -> None:
        preview = self._preview()
        destination = self.destination_root / "people" / "example" / "image.jpg"
        destination.write_bytes(b"late-arrival")
        destination_result = ManagedFileMoveExecutor().apply(
            self._request(apply=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT)
        )
        self.assertEqual(destination_result["failure_classification"], "destination_exists")
        destination.unlink()
        self.source.write_bytes(b"source-changed-after-preview")
        source_result = ManagedFileMoveExecutor().apply(
            self._request(apply=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT)
        )
        self.assertEqual(source_result["failure_classification"], "stale_preview")

    def test_destination_must_be_absent_and_parent_must_already_exist(self) -> None:
        destination = self.destination_root / "people" / "example" / "image.jpg"
        destination.write_bytes(b"occupied")
        occupied = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(occupied["failure_classification"], "destination_exists")
        destination.unlink()
        self._write_manifest(relative=r"not-created\image.jpg")
        missing = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(missing["failure_classification"], "destination_parent_missing")
        self.assertFalse((self.destination_root / "not-created").exists())

    def test_reparse_parent_and_cross_volume_are_blocked(self) -> None:
        destination_parent = self.destination_root / "people" / "example"
        original_lstat = os.lstat
        def details_with(**changes: int):
            details = original_lstat(destination_parent)
            values = {
                "st_mode": details.st_mode, "st_dev": details.st_dev,
                "st_ino": details.st_ino, "st_size": details.st_size,
                "st_mtime_ns": details.st_mtime_ns,
                "st_file_attributes": int(getattr(details, "st_file_attributes", 0) or 0),
            }
            values.update(changes)
            return SimpleNamespace(**values)
        def reparse_lstat(path: object):
            return details_with(st_file_attributes=0x400) if Path(path) == destination_parent else original_lstat(path)
        with mock.patch.object(move_module.os, "lstat", side_effect=reparse_lstat):
            reparse = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(reparse["failure_classification"], "unsafe_destination_parent")
        def cross_volume_lstat(path: object):
            return details_with(st_dev=original_lstat(destination_parent).st_dev + 999) if Path(path) == destination_parent else original_lstat(path)
        with mock.patch.object(move_module.os, "lstat", side_effect=cross_volume_lstat):
            cross_volume = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(cross_volume["failure_classification"], "cross_volume_move")

    def test_manifest_validation_blocks_duplicates_traversal_and_source_chain(self) -> None:
        self.manifest.write_text(
            json.dumps({"moves": [
                {"file_id": 1, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\image.jpg"},
                {"file_id": 1, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\other.jpg"},
            ]}), encoding="utf-8",
        )
        duplicated = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(duplicated["failure_classification"], "preview_inspection_failed")
        self._write_manifest(relative=r"..\escape.jpg")
        traversal = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(traversal["failure_classification"], "preview_inspection_failed")
        self._write_manifest(relative=r"incoming\image.jpg")
        payload = json.loads(self.config.read_text(encoding="utf-8"))
        payload["library_roots"][1] = payload["library_roots"][0] | {"root_id": "decided_good"}
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        chain = ManagedFileMoveExecutor().preview(self._request())
        self.assertIn(chain["failure_classification"], {"destination_exists", "manifest_chain_cycle_or_source_destination_overlap", "ambiguous_database_root"})

    def test_case_only_duplicate_destination_and_directory_source_block(self) -> None:
        self._add_registered_file(2, self.source_root, "source_db", r"incoming\second.jpg", b"second")
        self.manifest.write_text(json.dumps({"moves": [
            {"file_id": 1, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\IMAGE.jpg"},
            {"file_id": 2, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\image.JPG"},
        ]}), encoding="utf-8")
        collision = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(collision["failure_classification"], "preview_inspection_failed")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE files SET path=?,relative_path=?,filename=? WHERE file_id=1", (str(self.source.parent), "incoming", "incoming"))
            conn.commit()
        self._write_manifest()
        directory = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(directory["failure_classification"], "not_regular_file")

    def test_overlapping_root_outer_row_blocks_nested_destination_even_with_stale_path(self) -> None:
        nested = self._add_nested_destination_root()
        self._write_manifest(relative=r"example\image.jpg")
        payload = json.loads(self.manifest.read_text(encoding="utf-8"))
        payload["moves"][0]["destination_root_id"] = "decided_nested"
        self.manifest.write_text(json.dumps(payload), encoding="utf-8")
        occupied = self._add_registered_file(
            2, self.destination_root, "decided_db", r"people\example\image.jpg", b"occupied"
        )
        occupied.unlink()
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE files SET path=? WHERE file_id=2", (str(self.base / "stale-compatibility-path.jpg"),))
            conn.commit()
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(result["failure_classification"], "destination_database_collision")
        self.assertEqual(nested, self.destination_root / "people")

    def test_unmapped_container_ancestor_is_omitted_from_physical_bindings(self) -> None:
        self._add_container_root()
        result = self._preview()
        bindings = result["descriptor"]["moves"][0]["destination"]["physical_database_bindings"]  # type: ignore[index]
        self.assertEqual(
            {(row["logical_root_id"], row["database_root_name"]) for row in bindings},
            {("decided_good", "decided_db")},
        )

    def test_explicit_unproven_container_database_intent_blocks(self) -> None:
        self._add_container_root(database_root_name="missing_db")
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(result["failure_classification"], "overlapping_database_root_unproven", result)

    def test_ambiguous_container_database_evidence_blocks(self) -> None:
        self._add_container_root(root_id="source_db", name="decided_db")
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(result["failure_classification"], "ambiguous_database_root", result)

    def test_container_root_cannot_be_direct_destination(self) -> None:
        self._add_container_root()
        self._write_manifest(relative="container-target.jpg")
        payload = json.loads(self.manifest.read_text(encoding="utf-8"))
        payload["moves"][0]["destination_root_id"] = "working_sets"
        self.manifest.write_text(json.dumps(payload), encoding="utf-8")
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(result["failure_classification"], "unresolved_database_root", result)

    def test_container_ancestor_does_not_hide_nested_database_collision(self) -> None:
        self._add_container_root()
        nested = self._add_nested_destination_root()
        occupied = self._add_registered_file(
            2, nested, "decided_nested_db", r"example\image.jpg", b"occupied"
        )
        occupied.unlink()
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(result["failure_classification"], "destination_database_collision", result)

    def test_overlapping_root_nested_row_blocks_outer_destination_case_insensitively(self) -> None:
        nested = self._add_nested_destination_root()
        occupied = self._add_registered_file(
            2, nested, "decided_nested_db", r"EXAMPLE\IMAGE.JPG", b"occupied"
        )
        occupied.unlink()
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(result["failure_classification"], "destination_database_collision")

    def test_two_root_ids_cannot_request_one_physical_destination(self) -> None:
        self._add_nested_destination_root()
        self._add_registered_file(
            2, self.source_root, "source_db", r"incoming\second.jpg", b"second"
        )
        self.manifest.write_text(
            json.dumps(
                {
                    "moves": [
                        {
                            "file_id": 1,
                            "destination_root_id": "decided_good",
                            "destination_relative_path": r"people\example\image.jpg",
                        },
                        {
                            "file_id": 2,
                            "destination_root_id": "decided_nested",
                            "destination_relative_path": r"example\IMAGE.JPG",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(result["failure_classification"], "duplicate_physical_destination")

    def test_safe_nested_root_without_occupancy_remains_usable(self) -> None:
        self._add_nested_destination_root()
        payload = json.loads(self.manifest.read_text(encoding="utf-8"))
        payload["moves"][0].update(
            destination_root_id="decided_nested",
            destination_relative_path=r"example\image.jpg",
        )
        self.manifest.write_text(json.dumps(payload), encoding="utf-8")
        result = self._preview()
        bindings = result["descriptor"]["moves"][0]["destination"]["physical_database_bindings"]  # type: ignore[index]
        self.assertEqual(
            {(row["database_root_name"], row["relative_identity"]) for row in bindings},
            {
                ("decided_db", r"people\example\image.jpg"),
                ("decided_nested_db", r"example\image.jpg"),
            },
        )

    def test_swap_and_cycle_plan_blocks(self) -> None:
        self._add_registered_file(2, self.source_root, "source_db", r"incoming\second.jpg", b"second")
        self.manifest.write_text(json.dumps({"moves": [
            {"file_id": 1, "destination_root_id": "source", "destination_relative_path": r"incoming\second.jpg"},
            {"file_id": 2, "destination_root_id": "source", "destination_relative_path": r"incoming\image.jpg"},
        ]}), encoding="utf-8")
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertIn(result["failure_classification"], {"destination_exists", "destination_database_collision", "manifest_chain_cycle_or_source_destination_overlap"})

    def test_resume_recovers_rename_committed_before_database_update(self) -> None:
        preview = self._preview()
        destination = self.destination_root / "people" / "example" / "image.jpg"
        def rename_then_interrupt(source: Path, target: Path) -> None:
            os.rename(source, target)
            raise OSError("synthetic interruption after rename")
        operation_id = "00000000-0000-4000-8000-000000000222"
        first = ManagedFileMoveExecutor(rename_no_replace=rename_then_interrupt).apply(
            self._request(
                apply=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id=operation_id,
            )
        )
        self.assertEqual(first["status"], "blocked")
        self.assertFalse(self.source.exists())
        self.assertTrue(destination.exists())
        resumed = ManagedFileMoveExecutor().resume(
            self._request(
                apply=True, resume=True, preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id,
            )
        )
        self.assertEqual(resumed["status"], "complete", resumed)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT root_name,relative_path FROM files WHERE file_id=1").fetchone(), ("decided_db", r"people\example\image.jpg"))

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound rename contract")
    def test_retained_source_handle_blocks_replacement_rename_delete_and_mutation(self) -> None:
        preview = self._preview()
        replacement = self.source.parent / "replacement.jpg"
        replacement.write_bytes(b"attacker-content")
        renamed = self.source.parent / "renamed-by-attacker.jpg"
        attempts: list[str] = []

        def attack(source: Path, _destination: Path) -> None:
            operations = (
                ("replace", lambda: os.replace(replacement, source)),
                ("rename", lambda: os.rename(source, renamed)),
                ("delete", lambda: source.unlink()),
                ("mutate", lambda: source.write_bytes(b"mutated")),
            )
            for label, operation in operations:
                with self.assertRaises(OSError):
                    operation()
                attempts.append(label)

        result = ManagedFileMoveExecutor(critical_boundary_hook=attack).apply(
            self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id="00000000-0000-4000-8000-000000000121",
            )
        )
        destination = self.destination_root / "people" / "example" / "image.jpg"
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(attempts, ["replace", "rename", "delete", "mutate"])
        self.assertEqual(destination.read_bytes(), b"fixture-image-content")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound rename contract")
    def test_retained_destination_parent_blocks_replacement_and_redirection(self) -> None:
        preview = self._preview()
        parent = self.destination_root / "people" / "example"
        renamed_parent = self.destination_root / "people" / "redirected"
        attempts: list[str] = []

        def attack(_source: Path, destination: Path) -> None:
            with self.assertRaises(OSError):
                os.rename(destination.parent, renamed_parent)
            attempts.append("rename")
            with self.assertRaises(OSError):
                destination.parent.rmdir()
            attempts.append("delete")

        result = ManagedFileMoveExecutor(critical_boundary_hook=attack).apply(
            self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id="00000000-0000-4000-8000-000000000122",
            )
        )
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(attempts, ["rename", "delete"])
        self.assertTrue((parent / "image.jpg").exists())
        self.assertFalse(renamed_parent.exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound rename contract")
    def test_destination_creation_race_preserves_racer_source_and_database(self) -> None:
        preview = self._preview()
        destination = self.destination_root / "people" / "example" / "image.jpg"

        def race(_source: Path, target: Path) -> None:
            target.write_bytes(b"racer")

        result = ManagedFileMoveExecutor(critical_boundary_hook=race).apply(
            self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id="00000000-0000-4000-8000-000000000123",
            )
        )
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(destination.read_bytes(), b"racer")
        self.assertEqual(self.source.read_bytes(), b"fixture-image-content")
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(
                conn.execute("SELECT root_name,relative_path FROM files WHERE file_id=1").fetchone(),
                ("source_db", r"incoming\image.jpg"),
            )
        destination.unlink()
        self.source.write_bytes(b"handles-were-closed")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound rename contract")
    def test_crash_immediately_after_handle_bound_rename_resumes(self) -> None:
        preview = self._preview()
        destination = self.destination_root / "people" / "example" / "image.jpg"
        operation_id = "00000000-0000-4000-8000-000000000124"

        def interrupt(_source: Path, _destination: Path) -> None:
            raise OSError("synthetic interruption after native rename")

        first = ManagedFileMoveExecutor(
            physical_rename_completed_hook=interrupt
        ).apply(
            self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id=operation_id,
            )
        )
        self.assertEqual(first["status"], "blocked", first)
        self.assertFalse(self.source.exists())
        self.assertTrue(destination.exists())
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(
                conn.execute("SELECT root_name,relative_path FROM files WHERE file_id=1").fetchone(),
                ("source_db", r"incoming\image.jpg"),
            )
        resumed = ManagedFileMoveExecutor().resume(
            self._request(
                apply=True,
                resume=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id=operation_id,
            )
        )
        self.assertEqual(resumed["status"], "complete", resumed)

    def test_resume_after_prepared_before_rename_moves_exactly_once(self) -> None:
        preview, operation_id = self._prepare_interrupted_operation(661)
        calls: list[tuple[Path, Path]] = []
        def counted_rename(source: Path, destination: Path) -> None:
            calls.append((source, destination))
            os.rename(source, destination)
        resumed = ManagedFileMoveExecutor(rename_no_replace=counted_rename).resume(
            self._request(apply=True, resume=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
        )
        self.assertEqual(resumed["status"], "complete", resumed)
        self.assertEqual(len(calls), 1)
        self.assertEqual(resumed["uuid_values_changed"], 0)
        self.assertFalse(resumed["backup_created"])

    def test_database_failure_after_rename_remains_recoverable(self) -> None:
        preview = self._preview()
        operation_id = "00000000-0000-4000-8000-000000000662"
        first = ManagedFileMoveExecutor(
            physical_rename_completed_hook=lambda _source, _destination: (_ for _ in ()).throw(
                sqlite3.OperationalError("synthetic database failure")
            )
        ).apply(
            self._request(apply=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
        )
        self.assertEqual(first["status"], "blocked")
        self.assertFalse(self.source.exists())
        resumed = ManagedFileMoveExecutor().resume(
            self._request(apply=True, resume=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
        )
        self.assertEqual(resumed["status"], "complete", resumed)

    def test_resume_after_committed_batch_finishes_without_second_move(self) -> None:
        preview = self._preview()
        operation_id = "00000000-0000-4000-8000-000000000663"
        with mock.patch.object(
            move_module, "complete_guarded_operation",
            side_effect=sqlite3.OperationalError("synthetic stop before terminal completion"),
        ):
            first = ManagedFileMoveExecutor().apply(
                self._request(apply=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
            )
        self.assertEqual(first["status"], "blocked")
        calls: list[tuple[Path, Path]] = []
        resumed = ManagedFileMoveExecutor(
            rename_no_replace=lambda source, destination: calls.append((source, destination))
        ).resume(
            self._request(apply=True, resume=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
        )
        self.assertEqual(resumed["status"], "complete", resumed)
        self.assertEqual(calls, [])

    def test_terminal_completion_blocks_late_cross_root_collision_and_resumes_without_rename(self) -> None:
        self._add_container_root()
        self._add_nested_destination_root()
        preview = self._preview()
        operation_id = "00000000-0000-4000-8000-000000000665"
        original_complete = move_module.complete_guarded_operation
        injected = False

        def inject_late_collision(*args: object, **kwargs: object) -> object:
            nonlocal injected
            if not injected:
                injected = True
                with closing(sqlite3.connect(self.db)) as late_conn:
                    late_conn.execute("PRAGMA foreign_keys=ON")
                    late_conn.execute(
                        "INSERT INTO files(file_id,path,root_name,relative_path,filename) "
                        "VALUES(?,?,?,?,?)",
                        (
                            2,
                            str(self.base / "stale-compatibility-path.jpg"),
                            "decided_nested_db",
                            r"example\image.jpg",
                            "image.jpg",
                        ),
                    )
                    late_conn.commit()
            return original_complete(*args, **kwargs)

        with mock.patch.object(
            move_module, "complete_guarded_operation", side_effect=inject_late_collision
        ):
            blocked = ManagedFileMoveExecutor().apply(
                self._request(
                    apply=True,
                    preview_digest=preview["preview_digest"],
                    acknowledgement=MOVE_ACKNOWLEDGEMENT,
                    operation_id=operation_id,
                )
            )
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertEqual(blocked["operation_id"], operation_id)
        self.assertEqual(blocked["lifecycle"], "active")
        self.assertEqual(blocked["head_checkpoint_type"], "committed")
        self.assertTrue(blocked["database_written"])
        self.assertEqual(blocked["files_moved"], 1)
        self.assertEqual(blocked["uuid_values_changed"], 0)
        self.assertEqual(blocked["failure_classification"], "terminal_precondition_failed")
        destination = self.destination_root / "people" / "example" / "image.jpg"
        self.assertTrue(destination.exists())
        with closing(sqlite3.connect(self.db)) as conn:
            operation = conn.execute(
                "SELECT lifecycle,head_checkpoint_type,head_batch_number "
                "FROM guarded_operations WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
            checkpoint_count = conn.execute(
                "SELECT COUNT(*) FROM guarded_operation_checkpoints "
                "WHERE operation_id=? AND checkpoint_type='complete'",
                (operation_id,),
            ).fetchone()[0]
            late_row = conn.execute(
                "SELECT file_id,root_name,relative_path,path FROM files WHERE file_id=2"
            ).fetchone()
            original_row = conn.execute(
                "SELECT file_id,root_name,relative_path FROM files WHERE file_id=1"
            ).fetchone()
        self.assertEqual(operation, ("active", "committed", 1))
        self.assertEqual(checkpoint_count, 0)
        self.assertEqual(late_row, (2, "decided_nested_db", r"example\image.jpg", str(self.base / "stale-compatibility-path.jpg")))
        self.assertEqual(original_row, (1, "decided_db", r"people\example\image.jpg"))

        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM files WHERE file_id=2")
            conn.commit()
        calls: list[tuple[Path, Path]] = []
        resumed = ManagedFileMoveExecutor(
            rename_no_replace=lambda source, target: calls.append((source, target))
        ).resume(
            self._request(
                apply=True,
                resume=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id=operation_id,
            )
        )
        self.assertEqual(resumed["status"], "complete", resumed)
        self.assertEqual(calls, [])
        self.assertEqual(resumed["files_moved"], 1)
        self.assertTrue(resumed["database_written"])
        self.assertEqual(resumed["uuid_values_changed"], 0)

    def test_terminal_result_reports_all_durably_committed_multi_file_moves(self) -> None:
        self._add_nested_destination_root()
        self._add_registered_file(
            2, self.source_root, "source_db", r"incoming\second.jpg", b"second-file"
        )
        self.manifest.write_text(
            json.dumps(
                {
                    "moves": [
                        {
                            "file_id": 1,
                            "destination_root_id": "decided_good",
                            "destination_relative_path": r"people\example\image.jpg",
                        },
                        {
                            "file_id": 2,
                            "destination_root_id": "decided_good",
                            "destination_relative_path": r"people\example\second.jpg",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        preview = self._preview()
        operation_id = "00000000-0000-4000-8000-000000000666"
        original_complete = move_module.complete_guarded_operation

        def inject_late_collision(*args: object, **kwargs: object) -> object:
            with closing(sqlite3.connect(self.db)) as late_conn:
                late_conn.execute(
                    "INSERT INTO files(file_id,path,root_name,relative_path,filename) "
                    "VALUES(?,?,?,?,?)",
                    (
                        3,
                        str(self.base / "stale-second-compatibility-path.jpg"),
                        "decided_nested_db",
                        r"example\second.jpg",
                        "second.jpg",
                    ),
                )
                late_conn.commit()
            return original_complete(*args, **kwargs)

        with mock.patch.object(
            move_module, "complete_guarded_operation", side_effect=inject_late_collision
        ):
            blocked = ManagedFileMoveExecutor().apply(
                self._request(
                    apply=True,
                    preview_digest=preview["preview_digest"],
                    acknowledgement=MOVE_ACKNOWLEDGEMENT,
                    operation_id=operation_id,
                )
            )
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertEqual(blocked["operation_id"], operation_id)
        self.assertEqual(blocked["lifecycle"], "active")
        self.assertEqual(blocked["head_checkpoint_type"], "committed")
        self.assertTrue(blocked["database_written"])
        self.assertEqual(blocked["files_moved"], 2)
        self.assertEqual(blocked["uuid_values_changed"], 0)
        self.assertEqual(blocked["failure_classification"], "terminal_precondition_failed")
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT lifecycle,head_checkpoint_type,head_batch_number "
                    "FROM guarded_operations WHERE operation_id=?",
                    (operation_id,),
                ).fetchone(),
                ("active", "committed", 2),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM guarded_operation_checkpoints "
                    "WHERE operation_id=? AND checkpoint_type='complete'",
                    (operation_id,),
                ).fetchone()[0],
                0,
            )

        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM files WHERE file_id=3")
            conn.commit()
        calls: list[tuple[Path, Path]] = []
        resumed = ManagedFileMoveExecutor(
            rename_no_replace=lambda source, target: calls.append((source, target))
        ).resume(
            self._request(
                apply=True,
                resume=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id=operation_id,
            )
        )
        self.assertEqual(resumed["status"], "complete", resumed)
        self.assertEqual(resumed["files_moved"], 2)
        self.assertTrue(resumed["database_written"])
        self.assertEqual(resumed["uuid_values_changed"], 0)
        self.assertEqual(calls, [])

    def test_later_batch_failure_reports_prior_durable_progress_and_resumes(self) -> None:
        self._add_registered_file(
            2, self.source_root, "source_db", r"incoming\second.jpg", b"second-file"
        )
        self._add_registered_file(
            3, self.source_root, "source_db", r"incoming\third.jpg", b"third-file"
        )
        self.manifest.write_text(
            json.dumps(
                {
                    "moves": [
                        {
                            "file_id": 1,
                            "destination_root_id": "decided_good",
                            "destination_relative_path": r"people\example\image.jpg",
                        },
                        {
                            "file_id": 2,
                            "destination_root_id": "decided_good",
                            "destination_relative_path": r"people\example\second.jpg",
                        },
                        {
                            "file_id": 3,
                            "destination_root_id": "decided_good",
                            "destination_relative_path": r"people\example\third.jpg",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        preview = self._preview()
        operation_id = "00000000-0000-4000-8000-000000000667"
        calls: list[tuple[Path, Path]] = []

        def fail_third(source: Path, target: Path) -> None:
            calls.append((source, target))
            if len(calls) == 3:
                raise OSError("synthetic third move block")
            os.rename(source, target)

        blocked = ManagedFileMoveExecutor(rename_no_replace=fail_third).apply(
            self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id=operation_id,
            )
        )
        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertEqual(blocked["operation_id"], operation_id)
        self.assertEqual(blocked["lifecycle"], "active")
        self.assertEqual(blocked["head_checkpoint_type"], "prepared")
        self.assertEqual(blocked["head_batch_number"], 3)
        self.assertTrue(blocked["database_written"])
        self.assertEqual(blocked["files_moved"], 2)
        self.assertEqual(blocked["uuid_values_changed"], 0)
        self.assertEqual(blocked["failure_classification"], "move_apply_failed")
        self.assertEqual(len(calls), 3)
        destinations = [
            self.destination_root / "people" / "example" / "image.jpg",
            self.destination_root / "people" / "example" / "second.jpg",
            self.destination_root / "people" / "example" / "third.jpg",
        ]
        self.assertTrue(destinations[0].exists())
        self.assertTrue(destinations[1].exists())
        self.assertFalse(destinations[2].exists())
        self.assertTrue((self.source_root / "incoming" / "third.jpg").exists())
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT lifecycle,head_checkpoint_type,head_batch_number "
                    "FROM guarded_operations WHERE operation_id=?",
                    (operation_id,),
                ).fetchone(),
                ("active", "prepared", 3),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT file_id,root_name,relative_path FROM files "
                    "WHERE file_id IN (1,2,3) ORDER BY file_id"
                ).fetchall(),
                [
                    (1, "decided_db", r"people\example\image.jpg"),
                    (2, "decided_db", r"people\example\second.jpg"),
                    (3, "source_db", r"incoming\third.jpg"),
                ],
            )

        resumed_calls: list[tuple[Path, Path]] = []

        def count_resume_rename(source: Path, target: Path) -> None:
            resumed_calls.append((source, target))
            os.rename(source, target)

        resumed = ManagedFileMoveExecutor(
            rename_no_replace=count_resume_rename
        ).resume(
            self._request(
                apply=True,
                resume=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id=operation_id,
            )
        )
        self.assertEqual(resumed["status"], "complete", resumed)
        self.assertEqual(resumed["operation_id"], operation_id)
        self.assertEqual(resumed["files_moved"], 3)
        self.assertTrue(resumed["database_written"])
        self.assertEqual(resumed["uuid_values_changed"], 0)
        self.assertEqual(len(resumed_calls), 1)

    def test_commit_ambiguity_is_reported_without_blind_retry(self) -> None:
        preview = self._preview()
        operation_id = "00000000-0000-4000-8000-000000000664"
        original = move_module.append_mapping_applied_checkpoint

        def commit_then_report_ambiguity(*args: object, **kwargs: object) -> None:
            original(*args, **kwargs)
            raise GuardedOperationCommitOutcomeError("commit_outcome_indeterminate")

        with mock.patch.object(
            move_module, "append_mapping_applied_checkpoint",
            side_effect=commit_then_report_ambiguity,
        ) as ambiguous:
            first = ManagedFileMoveExecutor().apply(
                self._request(apply=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
            )
        self.assertEqual(first["status"], "indeterminate")
        self.assertEqual(first["failure_classification"], "commit_outcome_indeterminate")
        self.assertEqual(ambiguous.call_count, 1)
        self.assertFalse(self.source.exists())

    def test_recovery_blocks_when_source_and_destination_both_exist(self) -> None:
        preview = self._preview()
        operation_id = "00000000-0000-4000-8000-000000000333"
        def stop_before_rename(_source: Path, _target: Path) -> None:
            raise OSError("stop")
        ManagedFileMoveExecutor(rename_no_replace=stop_before_rename).apply(
            self._request(apply=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
        )
        destination = self.destination_root / "people" / "example" / "image.jpg"
        destination.write_bytes(b"conflict")
        resumed = ManagedFileMoveExecutor().resume(
            self._request(apply=True, resume=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
        )
        self.assertEqual(resumed["failure_classification"], "recovery_source_and_destination_both_exist")

    def _prepare_interrupted_operation(self, suffix: int) -> tuple[dict[str, object], str]:
        preview = self._preview()
        operation_id = f"00000000-0000-4000-8000-{suffix:012d}"
        result = ManagedFileMoveExecutor(
            rename_no_replace=lambda _source, _destination: (_ for _ in ()).throw(OSError("stop"))
        ).apply(
            self._request(
                apply=True, preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id,
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["operation_id"], operation_id)
        self.assertEqual(result["lifecycle"], "active")
        self.assertEqual(result["head_checkpoint_type"], "prepared")
        self.assertEqual(result["files_moved"], 0)
        self.assertFalse(result["database_written"])
        return preview, operation_id

    def test_recovery_blocks_when_both_paths_are_absent(self) -> None:
        preview, operation_id = self._prepare_interrupted_operation(551)
        self.source.unlink()
        resumed = ManagedFileMoveExecutor().resume(
            self._request(apply=True, resume=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
        )
        self.assertEqual(resumed["failure_classification"], "recovery_source_and_destination_both_absent")

    def test_recovery_blocks_changed_source(self) -> None:
        preview, operation_id = self._prepare_interrupted_operation(552)
        self.source.write_bytes(b"changed-source")
        resumed = ManagedFileMoveExecutor().resume(
            self._request(apply=True, resume=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
        )
        self.assertEqual(resumed["failure_classification"], "recovery_source_changed")

    def test_resume_refuses_incompatible_configuration_before_physical_rename(self) -> None:
        preview, operation_id = self._prepare_interrupted_operation(554)
        replacement_root = self.base / "relocated-decided"
        (replacement_root / "people" / "example").mkdir(parents=True)
        payload = json.loads(self.config.read_text(encoding="utf-8"))
        payload["library_roots"][1]["path"] = str(replacement_root)
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        resumed = ManagedFileMoveExecutor().resume(
            self._request(
                apply=True,
                resume=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id=operation_id,
            )
        )
        self.assertEqual(resumed["status"], "blocked", resumed)
        self.assertIn(
            resumed["failure_classification"],
            {"prepared_root_mapping_drift", "relevant_state_drift"},
        )
        self.assertTrue(self.source.exists())
        self.assertFalse(
            (self.destination_root / "people" / "example" / "image.jpg").exists()
        )
        self.assertFalse((replacement_root / "people" / "example" / "image.jpg").exists())
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(
                conn.execute("SELECT root_name,relative_path FROM files WHERE file_id=1").fetchone(),
                ("source_db", r"incoming\image.jpg"),
            )

    def test_recovery_blocks_destination_identity_mismatch(self) -> None:
        preview, operation_id = self._prepare_interrupted_operation(553)
        destination = self.destination_root / "people" / "example" / "image.jpg"
        self.source.unlink()
        destination.write_bytes(b"not-the-prepared-file")
        resumed = ManagedFileMoveExecutor().resume(
            self._request(apply=True, resume=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT, operation_id=operation_id)
        )
        self.assertEqual(resumed["failure_classification"], "recovery_destination_mismatch")

    def test_profile_mismatch_blocks(self) -> None:
        result = ManagedFileMoveExecutor().preview(self._request(profile="production"))
        self.assertEqual(result["failure_classification"], "target_profile_mismatch")

    def test_two_file_batch_chain_completes_in_manifest_order(self) -> None:
        second = self._add_registered_file(2, self.source_root, "source_db", r"incoming\second.jpg", b"second")
        self.manifest.write_text(
            json.dumps({"moves": [
                {"file_id": 1, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\image.jpg"},
                {"file_id": 2, "destination_root_id": "decided_good", "destination_relative_path": r"people\example\second.jpg"},
            ]}), encoding="utf-8",
        )
        preview = self._preview()
        result = ManagedFileMoveExecutor().apply(
            self._request(
                apply=True, preview_digest=preview["preview_digest"], acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id="00000000-0000-4000-8000-000000000444",
            )
        )
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(second.exists())
        with closing(sqlite3.connect(self.db)) as conn:
            checkpoints = conn.execute(
                "SELECT checkpoint_type,batch_number FROM guarded_operation_checkpoints ORDER BY sequence_number"
            ).fetchall()
        self.assertEqual(
            checkpoints,
            [("prepared", 1), ("mapping_applied", 1), ("committed", 1),
             ("prepared", 2), ("mapping_applied", 2), ("committed", 2), ("complete", 2)],
        )

    def test_database_destination_collision_blocks_preview(self) -> None:
        occupied = self._add_registered_file(
            2, self.destination_root, "decided_db", r"people\example\image.jpg", b"occupied"
        )
        occupied.unlink()
        result = ManagedFileMoveExecutor().preview(self._request())
        self.assertEqual(result["failure_classification"], "destination_database_collision")


if __name__ == "__main__":
    unittest.main()
