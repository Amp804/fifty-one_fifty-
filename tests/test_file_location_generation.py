from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from library_manager.asset_identity import (
    ASSET_IDENTITY_SCHEMA_LABEL,
    asset_identity_schema_definition_fingerprint,
    inspect_asset_identity_schema_connection,
    install_asset_identity_schema,
)
from library_manager.config import AppConfig
from library_manager.file_location_generation import (
    FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL,
    FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION,
    FILE_LOCATION_NAMESPACE_STATE_TABLE,
    STATE_TABLE_SQL,
    STATE_UPDATE_TRIGGER_SQL,
    FileLocationNamespaceGenerationError,
    file_location_namespace_generation_definition_fingerprint,
    inspect_file_location_namespace_generation_connection,
    install_file_location_namespace_generation_in_transaction,
    require_file_location_namespace_generation,
)
from library_manager.file_location_generation_schema_installation import (
    FILE_LOCATION_NAMESPACE_GENERATION_INSTALL_ACKNOWLEDGEMENT,
    FileLocationNamespaceGenerationInstallationRequest,
    FileLocationNamespaceGenerationSchemaInstaller,
)
from library_manager.guarded_operation_checkpoint import (
    GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL,
    inspect_guarded_operation_checkpoint_schema_connection,
    install_guarded_operation_checkpoint_schema,
)
from library_manager.managed_file_move import MOVE_ACKNOWLEDGEMENT, ManagedFileMoveExecutor


class FileLocationNamespaceGenerationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.database = self.root / "fixture.sqlite"
        self.backups = Path(tempfile.mkdtemp(prefix="file-location-generation-backups-"))
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute(
                "CREATE TABLE files("
                "file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, "
                "root_name TEXT, relative_path TEXT, missing INTEGER NOT NULL DEFAULT 0)"
            )
            conn.executemany(
                "INSERT INTO files(file_id,path,root_name,relative_path) VALUES (?,?,?,?)",
                [(1, "a.jpg", "root", "a.jpg"), (2, "b.jpg", "root", "b.jpg")],
            )
            conn.commit()
        self.config = AppConfig.from_dict(
            {"database": {"production_path": str(self.database), "fixture_path": str(self.database)}}
        )

    def tearDown(self) -> None:
        for child in self.backups.iterdir():
            child.unlink()
        self.backups.rmdir()
        self.temp.cleanup()

    def _install_prerequisites(self) -> None:
        with closing(sqlite3.connect(self.database)) as conn:
            install_asset_identity_schema(conn)
            install_guarded_operation_checkpoint_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            install_file_location_namespace_generation_in_transaction(
                conn, installed_at="2026-09-05T00:00:00.000Z"
            )
            conn.commit()

    def _create_generation_state_only(self) -> None:
        with closing(sqlite3.connect(self.database)) as conn:
            install_asset_identity_schema(conn)
            install_guarded_operation_checkpoint_schema(conn)
            conn.execute(STATE_TABLE_SQL)
            conn.commit()

    def _create_generation_singleton_without_triggers(self) -> None:
        self._create_generation_state_only()
        with closing(sqlite3.connect(self.database)) as conn:
            identity = inspect_guarded_operation_checkpoint_schema_connection(conn)["database_identity_sha256"]
            conn.execute(
                f"INSERT INTO {FILE_LOCATION_NAMESPACE_STATE_TABLE} VALUES (?,?,?,?,?,?,?,?)",
                (1, FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL, FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION,
                 identity, 1, "2026-09-05T00:00:00.000Z", "library_manager.file_location_namespace_generation",
                 file_location_namespace_generation_definition_fingerprint()),
            )
            conn.commit()

    def test_exact_six_trigger_contract_and_generation_boundaries(self) -> None:
        self._install_prerequisites()
        with closing(sqlite3.connect(self.database)) as conn:
            initial = require_file_location_namespace_generation(conn)
            self.assertEqual(initial.generation, 1)
            self.assertEqual(
                initial.database_identity_sha256,
                inspect_guarded_operation_checkpoint_schema_connection(conn)["database_identity_sha256"],
            )
            trigger_rows = conn.execute(
                "SELECT name FROM sqlite_schema WHERE type='trigger' "
                "AND (tbl_name='files' OR tbl_name=?) ORDER BY name",
                (FILE_LOCATION_NAMESPACE_STATE_TABLE,),
            ).fetchall()
            self.assertEqual(len([row for row in trigger_rows if "location_namespace" in row[0]]), 6)
            conn.execute("INSERT INTO files(file_id,path,root_name,relative_path) VALUES (3,'c.jpg','root','c.jpg')")
            self.assertEqual(require_file_location_namespace_generation(conn).generation, 2)
            conn.execute("UPDATE files SET missing=1 WHERE file_id=3")
            self.assertEqual(require_file_location_namespace_generation(conn).generation, 2)
            conn.execute("UPDATE files SET root_name='other' WHERE file_id=3")
            self.assertEqual(require_file_location_namespace_generation(conn).generation, 3)
            conn.execute("DELETE FROM files WHERE file_id=3")
            self.assertEqual(require_file_location_namespace_generation(conn).generation, 4)
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(f"INSERT INTO {FILE_LOCATION_NAMESPACE_STATE_TABLE} VALUES (2,'x',1,'x',1,'x','x','x')")
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(f"DELETE FROM {FILE_LOCATION_NAMESPACE_STATE_TABLE}")
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(f"UPDATE {FILE_LOCATION_NAMESPACE_STATE_TABLE} SET generation=generation+2")
            conn.execute(f"UPDATE {FILE_LOCATION_NAMESPACE_STATE_TABLE} SET generation=generation+1")
            self.assertEqual(require_file_location_namespace_generation(conn).generation, 5)

    def test_partial_or_altered_foundation_fails_asset_identity_closed(self) -> None:
        self._install_prerequisites()
        with closing(sqlite3.connect(self.database)) as conn:
            self.assertTrue(inspect_asset_identity_schema_connection(conn)["schema_ready"])
            conn.execute("DROP TRIGGER trg_files_location_namespace_after_delete")
            generation = inspect_file_location_namespace_generation_connection(conn)
            asset = inspect_asset_identity_schema_connection(conn)
            self.assertEqual(generation["schema_status"], "partial")
            self.assertFalse(asset["schema_ready"])

    def test_generation_absent_preserves_pre_foundation_asset_readiness(self) -> None:
        with closing(sqlite3.connect(self.database)) as conn:
            install_asset_identity_schema(conn)
            install_guarded_operation_checkpoint_schema(conn)
            facts = inspect_asset_identity_schema_connection(conn)
        self.assertTrue(facts["schema_ready"])

    def test_generation_table_only_is_partial_and_asset_identity_closed(self) -> None:
        self._create_generation_state_only()
        with closing(sqlite3.connect(self.database)) as conn:
            self.assertEqual(inspect_file_location_namespace_generation_connection(conn)["schema_status"], "partial")
            facts = inspect_asset_identity_schema_connection(conn)
        self.assertFalse(facts["schema_ready"])
        self.assertTrue(any(reason.startswith("file_location_generation_incompatible") for reason in facts["incompatible_reasons"]))

    def test_valid_singleton_without_triggers_is_partial_and_asset_identity_closed(self) -> None:
        self._create_generation_singleton_without_triggers()
        with closing(sqlite3.connect(self.database)) as conn:
            generation = inspect_file_location_namespace_generation_connection(conn)
            facts = inspect_asset_identity_schema_connection(conn)
        self.assertEqual(generation["schema_status"], "partial")
        self.assertFalse(facts["schema_ready"])

    def test_altered_generation_trigger_and_corrupt_singleton_are_closed(self) -> None:
        self._install_prerequisites()
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute("DROP TRIGGER trg_file_location_namespace_state_advance_only")
            conn.execute("CREATE TRIGGER trg_file_location_namespace_state_advance_only BEFORE UPDATE ON file_location_namespace_state BEGIN SELECT RAISE(ABORT, 'altered'); END")
            conn.commit()
            self.assertFalse(inspect_asset_identity_schema_connection(conn)["schema_ready"])
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute("DROP TRIGGER trg_file_location_namespace_state_advance_only")
            conn.execute("UPDATE file_location_namespace_state SET definition_sha256 = ?", ("0" * 64,))
            conn.execute(STATE_UPDATE_TRIGGER_SQL)
            conn.commit()
            self.assertEqual(inspect_file_location_namespace_generation_connection(conn)["schema_status"], "partial")
            self.assertFalse(inspect_asset_identity_schema_connection(conn)["schema_ready"])

    def test_arbitrary_files_trigger_remains_rejected_with_complete_generation(self) -> None:
        self._install_prerequisites()
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute("CREATE TRIGGER unrelated_files_extension AFTER UPDATE OF missing ON files BEGIN SELECT 1; END")
            conn.commit()
            facts = inspect_asset_identity_schema_connection(conn)
        self.assertFalse(facts["schema_ready"])

    def test_partial_generation_blocks_real_mover_before_location_mutation(self) -> None:
        from tests.test_managed_file_move import ManagedFileMoveTests

        fixture = ManagedFileMoveTests("test_preview_is_zero_mutation_and_binds_authoritative_identity")
        fixture.setUp()
        try:
            self._partial_fixture_generation_singleton(fixture.db)
            before_db = fixture.db.read_bytes()
            result = ManagedFileMoveExecutor().preview(fixture._request())
            self.assertEqual(result["status"], "blocked", result)
            self.assertTrue(fixture.source.exists())
            self.assertEqual(fixture.db.read_bytes(), before_db)
            with closing(sqlite3.connect(fixture.db)) as conn:
                self.assertEqual(conn.execute("SELECT relative_path FROM files WHERE file_id=1").fetchone()[0], r"incoming\image.jpg")
                self.assertEqual(inspect_file_location_namespace_generation_connection(conn)["generation"], 1)
        finally:
            fixture.tearDown()

    @staticmethod
    def _partial_fixture_generation_singleton(database: Path) -> None:
        with closing(sqlite3.connect(database)) as conn:
            install_guarded_operation_checkpoint_schema(conn)
            conn.execute(STATE_TABLE_SQL)
            identity = inspect_guarded_operation_checkpoint_schema_connection(conn)["database_identity_sha256"]
            conn.execute(
                f"INSERT INTO {FILE_LOCATION_NAMESPACE_STATE_TABLE} VALUES (?,?,?,?,?,?,?,?)",
                (1, FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL, FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_VERSION,
                 identity, 1, "2026-09-05T00:00:00.000Z", "library_manager.file_location_namespace_generation",
                 file_location_namespace_generation_definition_fingerprint()),
            )
            conn.commit()

    def test_installer_preview_apply_and_postcommit_asset_fingerprint(self) -> None:
        with closing(sqlite3.connect(self.database)) as conn:
            install_asset_identity_schema(conn)
            install_guarded_operation_checkpoint_schema(conn)
            before_files = conn.execute(
                "SELECT file_id,path,root_name,relative_path,missing FROM files ORDER BY file_id"
            ).fetchall()
        service = FileLocationNamespaceGenerationSchemaInstaller(self.config)
        preview_request = FileLocationNamespaceGenerationInstallationRequest(
            self.database, self.backups, "production", operation_id="generation-install", requested_by="test", reason="install generation foundation"
        )
        preview = service.preview(preview_request)
        self.assertEqual(preview["status"], "installable")
        self.assertFalse(preview["database_written"])
        before_asset_fingerprint = asset_identity_schema_definition_fingerprint()
        applied = service.apply(FileLocationNamespaceGenerationInstallationRequest(
            self.database, self.backups, "production", True, preview["preview_digest"],
            FILE_LOCATION_NAMESPACE_GENERATION_INSTALL_ACKNOWLEDGEMENT,
            "generation-install", "test", "install generation foundation",
        ))
        self.assertEqual(applied["status"], "installed")
        self.assertTrue(applied["backup_verified"])
        with closing(sqlite3.connect(self.database)) as conn:
            self.assertEqual(inspect_file_location_namespace_generation_connection(conn)["generation"], 1)
            self.assertEqual(
                conn.execute("SELECT file_id,path,root_name,relative_path,missing FROM files ORDER BY file_id").fetchall(),
                before_files,
            )
            self.assertTrue(inspect_asset_identity_schema_connection(conn)["schema_ready"])
            self.assertEqual(asset_identity_schema_definition_fingerprint(), before_asset_fingerprint)
            self.assertEqual(ASSET_IDENTITY_SCHEMA_LABEL, "asset_identity.v1")
            self.assertEqual(GUARDED_OPERATION_CHECKPOINT_SCHEMA_LABEL, "guarded_operation_checkpoint.v1")
            self.assertEqual(FILE_LOCATION_NAMESPACE_GENERATION_SCHEMA_LABEL, "file_location_namespace_generation.v1")

    def test_apply_requires_exact_digest_and_ack_before_backup_or_writer(self) -> None:
        with closing(sqlite3.connect(self.database)) as conn:
            install_asset_identity_schema(conn)
            install_guarded_operation_checkpoint_schema(conn)
        service = FileLocationNamespaceGenerationSchemaInstaller(self.config)
        preview = service.preview(FileLocationNamespaceGenerationInstallationRequest(
            self.database, self.backups, "production", operation_id="generation-ack", requested_by="test", reason="test acknowledgement"
        ))
        bad_ack = service.apply(FileLocationNamespaceGenerationInstallationRequest(
            self.database, self.backups, "production", True, preview["preview_digest"], "wrong",
            "generation-ack", "test", "test acknowledgement",
        ))
        stale = service.apply(FileLocationNamespaceGenerationInstallationRequest(
            self.database, self.backups, "production", True, "0" * 64,
            FILE_LOCATION_NAMESPACE_GENERATION_INSTALL_ACKNOWLEDGEMENT,
            "generation-ack", "test", "test acknowledgement",
        ))
        self.assertEqual(bad_ack["failure_classification"], "acknowledgement_invalid")
        self.assertEqual(stale["failure_classification"], "stale_preview")
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_preview_observes_wal_without_mutating_source_mode(self) -> None:
        with closing(sqlite3.connect(self.database)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower(), "wal")
            install_asset_identity_schema(conn)
            install_guarded_operation_checkpoint_schema(conn)
        preview = FileLocationNamespaceGenerationSchemaInstaller(self.config).preview(
            FileLocationNamespaceGenerationInstallationRequest(
                self.database, self.backups, "production", operation_id="generation-wal", requested_by="test", reason="observe WAL"
            )
        )
        self.assertEqual(preview["status"], "installable")
        self.assertEqual(preview["descriptor"]["source_state"]["sqlite"]["journal_mode"], "wal")
        with closing(sqlite3.connect(self.database)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")

    def test_missing_checkpoint_and_altered_files_contract_are_not_installable(self) -> None:
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaises(FileLocationNamespaceGenerationError):
                install_file_location_namespace_generation_in_transaction(
                    conn, installed_at="2026-09-05T00:00:00.000Z"
                )
            conn.rollback()
            conn.execute("ALTER TABLE files RENAME COLUMN relative_path TO relative_path_other")
            self.assertEqual(inspect_file_location_namespace_generation_connection(conn)["schema_status"], "absent")

    def test_real_disposable_managed_mover_remains_compatible(self) -> None:
        # Reuse the repository's full mover fixture so this exercises the
        # controlled writer rather than a hand-written UPDATE approximation.
        from tests.test_managed_file_move import ManagedFileMoveTests

        fixture = ManagedFileMoveTests("test_preview_is_zero_mutation_and_binds_authoritative_identity")
        fixture.setUp()
        try:
            with closing(sqlite3.connect(fixture.db)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                install_file_location_namespace_generation_in_transaction(
                    conn, installed_at="2026-09-05T00:00:00.000Z"
                )
                conn.commit()
            preview = ManagedFileMoveExecutor().preview(fixture._request())
            self.assertEqual(preview["status"], "preview", preview)
            applied = ManagedFileMoveExecutor().apply(fixture._request(
                apply=True, preview_digest=preview["preview_digest"],
                acknowledgement=MOVE_ACKNOWLEDGEMENT,
                operation_id="00000000-0000-4000-8000-000000000199",
            ))
            self.assertEqual(applied["status"], "complete", applied)
            with closing(sqlite3.connect(fixture.db)) as conn:
                self.assertEqual(require_file_location_namespace_generation(conn).generation, 2)
        finally:
            fixture.tearDown()
