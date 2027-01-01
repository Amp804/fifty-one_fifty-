from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import library_manager.asset_identity as asset_identity
from library_manager.asset_identity import (
    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL,
    ASSET_IDENTITY_TABLE,
    ASSET_IDENTITY_UPDATE_TRIGGER,
    ASSET_IDENTITY_UPDATE_TRIGGER_SQL,
    ASSET_IDENTITY_RETIREMENT_TABLE,
    ASSET_IDENTITY_RETIREMENT_UPDATE_TRIGGER,
    insert_asset_identity,
    inspect_asset_identity_schema_connection,
    install_asset_identity_schema,
    retire_asset_identity,
)
from library_manager.asset_identity_schema_reconciliation import (
    AUTHORIZATION_INTRODUCTION_COMMIT,
    HISTORICAL_SOURCE_COMMIT,
    HISTORICAL_SOURCE_DEFINITION_FINGERPRINT,
    RECONCILIATION_ACKNOWLEDGEMENT,
    AssetIdentityInsertAuthorizationReconciler,
    AssetIdentitySchemaReconciliationRequest,
    recognized_source_definition_fingerprint,
)
from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite


UUID_ONE = "12345678-1234-4234-9234-1234567890ab"


class AssetIdentitySchemaReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.backup_tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "production.sqlite"
        self.backups = Path(self.backup_tmp.name)
        self._create_base(self.path)
        self._install_historical_partial(self.path)
        self.config = AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(self.path),
                    "fixture_path": str(self.path),
                }
            }
        )

    def tearDown(self) -> None:
        self.backup_tmp.cleanup()
        self.tmp.cleanup()

    @staticmethod
    def _create_base(path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "CREATE TABLE files(file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)"
            )
            conn.execute("CREATE TABLE unrelated(value TEXT NOT NULL)")
            conn.executemany(
                "INSERT INTO files(file_id, path) VALUES (?, ?)",
                ((1, "one.jpg"), (2, "two.jpg")),
            )
            conn.execute("INSERT INTO unrelated(value) VALUES ('original')")
            conn.commit()

    @staticmethod
    def _install_historical_partial(path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            install_asset_identity_schema(conn)
            conn.execute(
                f"DROP TRIGGER {ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER}"
            )
            conn.commit()

    def _service(self) -> AssetIdentityInsertAuthorizationReconciler:
        return AssetIdentityInsertAuthorizationReconciler(self.config)

    def _request(self, **changes) -> AssetIdentitySchemaReconciliationRequest:
        values = {
            "database_path": self.path,
            "backup_directory": self.backups,
            "requested_by": "test operator",
            "reason": "reconcile exact historical authorization trigger",
            "profile": "production",
            "timeout_seconds": 30,
        }
        values.update(changes)
        return AssetIdentitySchemaReconciliationRequest(**values)

    def _fixture_context(self):
        fixture = Path(self.tmp.name) / "fixture.sqlite"
        production = Path(self.tmp.name) / "configured-production.sqlite"
        self._create_base(fixture)
        self._install_historical_partial(fixture)
        self._create_base(production)
        self._install_historical_partial(production)
        config = AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(production),
                    "fixture_path": str(fixture),
                }
            }
        )
        request = AssetIdentitySchemaReconciliationRequest(
            database_path=fixture,
            backup_directory=self.backups,
            requested_by="fixture operator",
            reason="reconcile disposable fixture",
            profile="fixture",
            timeout_seconds=30,
        )
        return fixture, production, config, request

    def _apply(self, service=None):
        service = service or self._service()
        preview = service.preview(self._request())
        self.assertEqual(preview["status"], "eligible")
        result = service.apply(
            self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=RECONCILIATION_ACKNOWLEDGEMENT,
            )
        )
        return preview, result

    def _schema_names(self) -> list[str]:
        with closing(sqlite3.connect(self.path)) as conn:
            return [
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_schema ORDER BY name COLLATE BINARY"
                )
            ]

    def test_historical_lineage_fingerprint_is_frozen(self) -> None:
        self.assertEqual(
            recognized_source_definition_fingerprint(),
            HISTORICAL_SOURCE_DEFINITION_FINGERPRINT,
        )
        self.assertEqual(
            HISTORICAL_SOURCE_COMMIT,
            "de8350df6dc2ed9b4595ca55e6bf02925580f9b3",
        )
        self.assertEqual(
            AUTHORIZATION_INTRODUCTION_COMMIT,
            "a069bc52b6e685320b88f6d8dbf7d655934dd135",
        )

    def test_preview_is_deterministic_and_has_zero_side_effects(self) -> None:
        before_bytes = self.path.read_bytes()
        before_names = self._schema_names()
        service = self._service()
        first = service.preview(self._request())
        second = service.preview(self._request())
        self.assertEqual(first["status"], "eligible")
        self.assertEqual(first["preview_digest"], second["preview_digest"])
        self.assertEqual(first["descriptor"], second["descriptor"])
        self.assertEqual(
            first["descriptor"]["recognized_source"]["missing_objects"],
            [ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER],
        )
        self.assertTrue(
            first["descriptor"]["recognized_source"][
                "all_other_owned_contracts_exact"
            ]
        )
        self.assertEqual(self.path.read_bytes(), before_bytes)
        self.assertEqual(self._schema_names(), before_names)
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertNotIn(
            ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
            self._schema_names(),
        )
        self.assertFalse(
            any(name.startswith("guarded_operation") for name in self._schema_names())
        )

    def test_apply_backs_up_and_adds_exactly_one_trigger(self) -> None:
        before_names = self._schema_names()
        _preview, result = self._apply()
        self.assertEqual(result["status"], "reconciled")
        self.assertTrue(result["database_written"])
        self.assertTrue(result["backup_verified"])
        self.assertEqual(result["backup"]["backup_state"], "published_verified")
        self.assertTrue((self.backups / result["backup"]["name"]).is_file())
        after_names = self._schema_names()
        self.assertEqual(
            sorted(set(after_names) - set(before_names)),
            [ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER],
        )
        with closing(sqlite3.connect(self.path)) as conn:
            facts = inspect_asset_identity_schema_connection(conn)
            self.assertTrue(facts["schema_ready"])
            self.assertEqual(
                conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
                ).fetchone()[0],
                0,
            )

    def test_already_ready_and_rerun_are_idempotent(self) -> None:
        service = self._service()
        preview, applied = self._apply(service)
        self.assertEqual(applied["status"], "reconciled")
        backup_count = len(list(self.backups.iterdir()))
        again = service.apply(
            self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=RECONCILIATION_ACKNOWLEDGEMENT,
            )
        )
        self.assertEqual(again["status"], "already_ready")
        self.assertFalse(again["database_written"])
        self.assertEqual(len(list(self.backups.iterdir())), backup_count)

    def test_fully_absent_is_not_owned_by_reconciliation(self) -> None:
        other = Path(self.tmp.name) / "absent.sqlite"
        self._create_base(other)
        config = AppConfig.from_dict(
            {"database": {"production_path": str(other), "fixture_path": str(other)}}
        )
        result = AssetIdentityInsertAuthorizationReconciler(config).preview(
            AssetIdentitySchemaReconciliationRequest(
                other,
                self.backups,
                "operator",
                "reason",
                timeout_seconds=30,
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["failure_classification"],
            "unsupported_reconciliation_source_state",
        )

    def test_wrong_table_second_missing_or_altered_trigger_blocks(self) -> None:
        cases = ("wrong_table", "second_missing", "altered")
        for case in cases:
            with self.subTest(case=case):
                if case == "wrong_table":
                    sql = f"ALTER TABLE {ASSET_IDENTITY_TABLE} ADD COLUMN extra TEXT"
                elif case == "second_missing":
                    sql = f"DROP TRIGGER {ASSET_IDENTITY_UPDATE_TRIGGER}"
                else:
                    sql = (
                        f"DROP TRIGGER {ASSET_IDENTITY_UPDATE_TRIGGER};"
                        f"CREATE TRIGGER {ASSET_IDENTITY_UPDATE_TRIGGER} "
                        f"BEFORE UPDATE ON {ASSET_IDENTITY_TABLE} BEGIN SELECT 1; END;"
                    )
                with closing(sqlite3.connect(self.path)) as conn:
                    conn.executescript(sql)
                    conn.commit()
                result = self._service().preview(self._request())
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(
                    result["failure_classification"],
                    "unsupported_reconciliation_source_state",
                )
                if case != cases[-1]:
                    self.path.unlink()
                    self._create_base(self.path)
                    self._install_historical_partial(self.path)

    def test_unexpected_and_case_conflicting_trigger_blocks(self) -> None:
        cases = (
            "CREATE TRIGGER unexpected_identity_trigger BEFORE UPDATE ON "
            f"{ASSET_IDENTITY_TABLE} BEGIN SELECT 1; END",
            "CREATE TRIGGER TrG_AsSeT_IdEnTiTiEs_AuThOrIzE_InSeRt BEFORE INSERT ON "
            f"{ASSET_IDENTITY_TABLE} BEGIN SELECT 1; END",
        )
        for index, sql in enumerate(cases):
            with self.subTest(index=index):
                with closing(sqlite3.connect(self.path)) as conn:
                    conn.execute(sql)
                    conn.commit()
                result = self._service().preview(self._request())
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(
                    result["failure_classification"],
                    "unsupported_reconciliation_source_state",
                )
                if index == 0:
                    self.path.unlink()
                    self._create_base(self.path)
                    self._install_historical_partial(self.path)

    def test_populated_identity_or_retirement_source_blocks(self) -> None:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(
                conn,
                1,
                asset_id_factory=lambda: UUID_ONE,
                assignment_source="reconciliation.test",
            )
            conn.commit()
            conn.execute(
                f"DROP TRIGGER {ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER}"
            )
            conn.commit()
        populated = self._service().preview(self._request())
        self.assertEqual(
            populated["failure_classification"],
            "reconciliation_source_not_empty",
        )
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL)
            conn.execute("BEGIN IMMEDIATE")
            retire_asset_identity(
                conn,
                1,
                expected_asset_id=UUID_ONE,
                retirement_source="reconciliation.test",
                retirement_action="file_retirement",
                retirement_reason="disposable fixture",
            )
            conn.commit()
            conn.execute(
                f"DROP TRIGGER {ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER}"
            )
            conn.commit()
        retired = self._service().preview(self._request())
        self.assertEqual(
            retired["failure_classification"],
            "reconciliation_source_not_empty",
        )

    def test_stale_preview_blocks_before_backup(self) -> None:
        service = self._service()
        preview = service.preview(self._request())
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("INSERT INTO files(file_id,path) VALUES (3,'three.jpg')")
            conn.commit()
        result = service.apply(
            self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=RECONCILIATION_ACKNOWLEDGEMENT,
            )
        )
        self.assertEqual(result["failure_classification"], "stale_preview")
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_change_after_backup_is_blocked_under_writer_revalidation(self) -> None:
        path = self.path

        class ChangingReconciler(AssetIdentityInsertAuthorizationReconciler):
            def _after_backup(self) -> None:
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute("UPDATE unrelated SET value='changed'")
                    conn.commit()

        service = ChangingReconciler(self.config)
        _preview, result = self._apply(service)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["failure_classification"],
            "source_changed_after_backup",
        )
        self.assertEqual(result["rollback_source_state"], "source_exact")
        self.assertNotIn(
            ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
            self._schema_names(),
        )

    def test_concurrent_writer_cannot_commit_inside_protected_boundary(self) -> None:
        path = self.path
        attempted: Future[int] = Future()

        def writer() -> None:
            with closing(sqlite3.connect(path, timeout=0)) as conn:
                # Prove lock exclusion directly, then let this same writer
                # issue its one update across the reconciliation commit.
                try:
                    conn.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as busy:
                    attempted.set_result(busy.sqlite_errorcode)
                else:
                    attempted.set_result(sqlite3.SQLITE_OK)
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("UPDATE unrelated SET value='concurrent'")
                conn.commit()

        class ConcurrentReconciler(AssetIdentityInsertAuthorizationReconciler):
            def _after_writer_revalidation(self) -> None:
                self.competitor = worker.submit(writer)
                self.lock_result = attempted.result(timeout=5)

            def _commit_writer(self, conn) -> None:
                super()._commit_writer(conn)
                self.competitor.result(timeout=5)

        service = ConcurrentReconciler(self.config)
        with ThreadPoolExecutor(max_workers=1) as worker:
            _preview, result = self._apply(service)
        service.competitor.result()
        self.assertEqual(service.lock_result, sqlite3.SQLITE_BUSY)
        self.assertEqual(result["status"], "reconciled")
        self.assertEqual(result["durable_state"], "applied_exact")
        self.assertTrue(result["backup_verified"])
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(
                conn.execute("SELECT value FROM unrelated").fetchone(), ("concurrent",)
            )
            self.assertTrue(inspect_asset_identity_schema_connection(conn)["schema_ready"])

    def test_pending_writer_cannot_split_postcommit_verification_snapshot(self) -> None:
        inspect_indexes = asset_identity._files_index_write_collation_facts
        observations = []

        def inspect_with_pending_writer(snapshot, indexes):
            # A failed lock upgrade in rollback-journal mode leaves a PENDING
            # lock. Existing readers can continue, but new readers cannot start.
            writer.execute("UPDATE unrelated SET value='pending'")
            with self.assertRaises(sqlite3.OperationalError) as busy:
                writer.commit()
            with closing(sqlite3.connect(self.path, timeout=0)) as newcomer:
                with self.assertRaises(sqlite3.OperationalError) as locked:
                    newcomer.execute("SELECT value FROM unrelated")
            observations.append(
                (
                    busy.exception.sqlite_errorcode,
                    locked.exception.sqlite_errorcode,
                    snapshot.execute("SELECT value FROM unrelated").fetchone()[0],
                )
            )
            return inspect_indexes(snapshot, indexes)

        class PendingWriter(AssetIdentityInsertAuthorizationReconciler):
            @staticmethod
            def _open_fresh_facts(source):
                with mock.patch.object(
                    asset_identity,
                    "_files_index_write_collation_facts",
                    inspect_with_pending_writer,
                ):
                    return AssetIdentityInsertAuthorizationReconciler._open_fresh_facts(source)

        with closing(sqlite3.connect(self.path, timeout=0)) as writer:
            self.assertEqual(
                writer.execute("PRAGMA journal_mode=DELETE").fetchone(), ("delete",)
            )
            _preview, result = self._apply(PendingWriter(self.config))
            self.assertTrue(writer.in_transaction)
            writer.rollback()
        self.assertEqual(
            observations, [(sqlite3.SQLITE_BUSY, sqlite3.SQLITE_BUSY, "original")]
        )
        self.assertEqual(result["status"], "reconciled")
        self.assertEqual(result["durable_state"], "applied_exact")
        self.assertTrue(result["backup_verified"])

    def test_wal_index_probe_uses_pinned_schema_and_rejects_new_dependency(self) -> None:
        self._apply()
        reader = ReadOnlySQLite(self.path)
        with closing(sqlite3.connect(self.path)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            with reader.read_snapshot() as snapshot:
                snapshot.execute("SELECT COUNT(*) FROM files").fetchone()
                writer.create_collation("custom", lambda a, b: (a > b) - (a < b))
                writer.execute(
                    "CREATE INDEX idx_hidden ON files(path COLLATE BINARY) "
                    "WHERE path COLLATE custom <> ''"
                )
                writer.commit()
                pinned = inspect_asset_identity_schema_connection(snapshot)
                self.assertTrue(pinned["schema_ready"])
            with reader.read_snapshot() as snapshot:
                current = inspect_asset_identity_schema_connection(snapshot)
                self.assertFalse(current["schema_ready"])
                self.assertFalse(current["files_index_collations_ready"])
                self.assertEqual(current["files_unsupported_index_collation_count"], 1)

    def test_postcommit_identity_count_drift_requires_recovery(self) -> None:
        path = self.path

        class ChangedCounts(AssetIdentityInsertAuthorizationReconciler):
            @staticmethod
            def _commit_writer(conn) -> None:
                conn.commit()
                with closing(sqlite3.connect(path)) as other:
                    other.execute("PRAGMA foreign_keys=ON")
                    other.execute("BEGIN IMMEDIATE")
                    insert_asset_identity(
                        other,
                        1,
                        asset_id_factory=lambda: UUID_ONE,
                        assignment_source="reconciliation.test",
                    )
                    other.commit()

        _preview, result = self._apply(ChangedCounts(self.config))
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["durable_state"], "contradictory")
        self.assertTrue(result["backup_verified"])
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(
                conn.execute(f"SELECT asset_id FROM {ASSET_IDENTITY_TABLE}").fetchone(),
                (UUID_ONE,),
            )

    def test_postcommit_schema_drift_requires_recovery(self) -> None:
        path = self.path

        class ChangedSchema(AssetIdentityInsertAuthorizationReconciler):
            @staticmethod
            def _commit_writer(conn) -> None:
                conn.commit()
                with closing(sqlite3.connect(path)) as other:
                    other.execute(f"DROP TRIGGER {ASSET_IDENTITY_UPDATE_TRIGGER}")

        _preview, result = self._apply(ChangedSchema(self.config))
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["durable_state"], "contradictory")
        self.assertEqual(result["failure_classification"], "commit_outcome_contradictory")
        self.assertTrue(result["backup_verified"])
        self.assertTrue((self.backups / result["backup"]["name"]).is_file())

    def test_unreadable_postcommit_snapshot_requires_recovery(self) -> None:
        class Unreadable(AssetIdentityInsertAuthorizationReconciler):
            @staticmethod
            def _open_fresh_facts(source):
                raise sqlite3.OperationalError("database is locked")

        _preview, result = self._apply(Unreadable(self.config))
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["durable_state"], "indeterminate")
        self.assertEqual(result["failure_classification"], "commit_outcome_indeterminate")
        self.assertIsNone(result["database_written"])
        self.assertIsNone(result["trigger_created"])
        self.assertTrue(result["backup_verified"])
        self.assertTrue((self.backups / result["backup"]["name"]).is_file())

    def test_trigger_creation_or_postcreate_failure_rolls_back_exactly(self) -> None:
        class CreationFailure(AssetIdentityInsertAuthorizationReconciler):
            @staticmethod
            def _create_authorization_trigger(conn) -> None:
                raise sqlite3.OperationalError("injected create failure")

        class VerificationFailure(AssetIdentityInsertAuthorizationReconciler):
            @staticmethod
            def _verify_after_create(conn, before):
                raise RuntimeError("injected verification failure")

        for implementation in (CreationFailure, VerificationFailure):
            with self.subTest(implementation=implementation.__name__):
                service = implementation(self.config)
                _preview, result = self._apply(service)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["rollback_source_state"], "source_exact")
                self.assertNotIn(
                    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
                    self._schema_names(),
                )
                if implementation is CreationFailure:
                    continue
                # The first subtest left the exact source state intact.

    def test_commit_error_is_classified_from_fresh_durable_state(self) -> None:
        class CommitThenRaise(AssetIdentityInsertAuthorizationReconciler):
            @staticmethod
            def _commit_writer(conn) -> None:
                conn.commit()
                raise sqlite3.OperationalError("injected post-commit error")

        service = CommitThenRaise(self.config)
        _preview, result = self._apply(service)
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(
            result["failure_classification"],
            "commit_confirmed_after_error",
        )
        self.assertEqual(result["durable_state"], "applied_exact")

    def test_precommit_error_is_classified_as_not_applied(self) -> None:
        class RaiseBeforeCommit(AssetIdentityInsertAuthorizationReconciler):
            @staticmethod
            def _commit_writer(conn) -> None:
                raise sqlite3.OperationalError("injected pre-commit error")

        service = RaiseBeforeCommit(self.config)
        _preview, result = self._apply(service)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["failure_classification"], "commit_not_applied")
        self.assertEqual(result["durable_state"], "source_exact")

    def test_raw_insert_denied_and_controlled_helper_still_works(self) -> None:
        self._apply()
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            install_asset_identity_schema(conn)
            with self.assertRaisesRegex(
                sqlite3.DatabaseError,
                "controlled helper authorization",
            ):
                conn.execute(
                    f"INSERT INTO {ASSET_IDENTITY_TABLE} "
                    "(file_id,asset_id,assigned_at,assignment_source,schema_version) "
                    "VALUES (1,?,'2026-08-29T12:00:00.000Z','raw.test',1)",
                    (UUID_ONE,),
                )
            conn.rollback()
            conn.execute("BEGIN IMMEDIATE")
            value = insert_asset_identity(
                conn,
                1,
                asset_id_factory=lambda: UUID_ONE,
                assignment_source="controlled.test",
            )
            conn.commit()
            self.assertEqual(value, UUID_ONE)

    def test_cli_is_preview_by_default(self) -> None:
        tool = Path(__file__).resolve().parents[1] / "tools" / "reconcile_asset_identity_schema.py"
        spec = importlib.util.spec_from_file_location("reconciliation_cli", tool)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        config_path = Path(self.tmp.name) / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(self.path),
                        "fixture_path": str(self.path),
                    }
                }
            ),
            encoding="utf-8",
        )
        original = self.path.read_bytes()
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = module.main(
                [
                    "--db-path",
                    str(self.path),
                    "--backup-directory",
                    str(self.backups),
                    "--config",
                    str(config_path),
                    "--profile",
                    "production",
                    "--requested-by",
                    "operator",
                    "--reason",
                    "reason",
                    "--timeout-seconds",
                    "30",
                ]
            )
        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["status"], "eligible")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_cli_requires_explicit_profile(self) -> None:
        tool = Path(__file__).resolve().parents[1] / "tools" / "reconcile_asset_identity_schema.py"
        spec = importlib.util.spec_from_file_location("reconciliation_cli_profile", tool)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaises(SystemExit) as raised:
            module.main(
                [
                    "--db-path",
                    str(self.path),
                    "--backup-directory",
                    str(self.backups),
                    "--requested-by",
                    "operator",
                    "--reason",
                    "reason",
                ]
            )
        self.assertNotEqual(raised.exception.code, 0)
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_cli_help_and_preview_run_without_pythonpath(self) -> None:
        tool = Path(__file__).resolve().parents[1] / "tools" / "reconcile_asset_identity_schema.py"
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)
        help_run = subprocess.run(
            [sys.executable, str(tool), "--help"],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )
        self.assertEqual(help_run.returncode, 0)
        self.assertIn("--profile", help_run.stdout)
        config_path = Path(self.tmp.name) / "subprocess-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(self.path),
                        "fixture_path": str(self.path),
                    }
                }
            ),
            encoding="utf-8",
        )
        original = self.path.read_bytes()
        preview_run = subprocess.run(
            [
                sys.executable,
                str(tool),
                "--db-path",
                str(self.path),
                "--backup-directory",
                str(self.backups),
                "--config",
                str(config_path),
                "--profile",
                "production",
                "--requested-by",
                "operator",
                "--reason",
                "reason",
            ],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )
        self.assertEqual(preview_run.returncode, 0, preview_run.stderr)
        payload = json.loads(preview_run.stdout)
        self.assertEqual(payload["status"], "eligible")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_fixture_preview_is_explicit_and_side_effect_free(self) -> None:
        fixture, _production, config, request = self._fixture_context()
        original = fixture.read_bytes()
        result = AssetIdentityInsertAuthorizationReconciler(config).preview(request)
        self.assertEqual(result["status"], "eligible")
        self.assertEqual(result["target_summary"]["target_kind"], "fixture_or_other")
        self.assertFalse(result["target_summary"]["is_production_target"])
        self.assertTrue(result["target_summary"]["profile_database_match"])
        self.assertEqual(fixture.read_bytes(), original)
        self.assertEqual(list(self.backups.iterdir()), [])
        with closing(sqlite3.connect(fixture)) as conn:
            self.assertNotIn(
                ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
                [row[0] for row in conn.execute("SELECT name FROM sqlite_schema")],
            )

    def test_fixture_cli_preview_without_pythonpath(self) -> None:
        fixture, production, _config, request = self._fixture_context()
        tool = Path(__file__).resolve().parents[1] / "tools" / "reconcile_asset_identity_schema.py"
        config_path = Path(self.tmp.name) / "fixture-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(production),
                        "fixture_path": str(fixture),
                    }
                }
            ),
            encoding="utf-8",
        )
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)
        run = subprocess.run(
            [
                sys.executable,
                str(tool),
                "--db-path",
                str(fixture),
                "--backup-directory",
                str(self.backups),
                "--config",
                str(config_path),
                "--profile",
                request.profile,
                "--requested-by",
                request.requested_by,
                "--reason",
                request.reason,
            ],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["status"], "eligible")
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_fixture_apply_and_rerun_are_verified_and_idempotent(self) -> None:
        fixture, production, config, request = self._fixture_context()
        production_original = production.read_bytes()
        service = AssetIdentityInsertAuthorizationReconciler(config)
        preview = service.preview(request)
        self.assertEqual(preview["status"], "eligible")
        result = service.apply(
            AssetIdentitySchemaReconciliationRequest(
                **{
                    **request.__dict__,
                    "apply": True,
                    "preview_digest": preview["preview_digest"],
                    "acknowledgement": RECONCILIATION_ACKNOWLEDGEMENT,
                }
            )
        )
        self.assertEqual(result["status"], "reconciled")
        self.assertTrue(result["backup_verified"])
        self.assertEqual(result["backup"]["backup_state"], "published_verified")
        with closing(sqlite3.connect(fixture)) as conn:
            self.assertEqual(
                [
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_schema WHERE type='trigger' AND name=?",
                        (ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,),
                    )
                ],
                [ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER],
            )
            self.assertTrue(inspect_asset_identity_schema_connection(conn)["schema_ready"])
        again = service.apply(
            AssetIdentitySchemaReconciliationRequest(
                **{
                    **request.__dict__,
                    "apply": True,
                    "preview_digest": preview["preview_digest"],
                    "acknowledgement": RECONCILIATION_ACKNOWLEDGEMENT,
                }
            )
        )
        self.assertEqual(again["status"], "already_ready")
        self.assertEqual(production.read_bytes(), production_original)

    def test_fixture_apply_stale_digest_blocks(self) -> None:
        fixture, _production, config, request = self._fixture_context()
        service = AssetIdentityInsertAuthorizationReconciler(config)
        preview = service.preview(request)
        with closing(sqlite3.connect(fixture)) as conn:
            conn.execute("INSERT INTO files(file_id,path) VALUES (3,'three.jpg')")
            conn.commit()
        result = service.apply(
            AssetIdentitySchemaReconciliationRequest(
                **{
                    **request.__dict__,
                    "apply": True,
                    "preview_digest": preview["preview_digest"],
                    "acknowledgement": RECONCILIATION_ACKNOWLEDGEMENT,
                }
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["failure_classification"], "stale_preview")
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_fixture_and_production_profiles_do_not_replay_digests(self) -> None:
        fixture, production, config, fixture_request = self._fixture_context()
        service = AssetIdentityInsertAuthorizationReconciler(config)
        production_request = AssetIdentitySchemaReconciliationRequest(
            database_path=production,
            backup_directory=self.backups,
            requested_by="fixture operator",
            reason="reconcile disposable fixture",
            profile="production",
            timeout_seconds=30,
        )
        fixture_preview = service.preview(fixture_request)
        production_preview = service.preview(production_request)
        fixture_as_production = service.apply(
            AssetIdentitySchemaReconciliationRequest(
                **{
                    **production_request.__dict__,
                    "apply": True,
                    "preview_digest": fixture_preview["preview_digest"],
                    "acknowledgement": RECONCILIATION_ACKNOWLEDGEMENT,
                }
            )
        )
        production_as_fixture = service.apply(
            AssetIdentitySchemaReconciliationRequest(
                **{
                    **fixture_request.__dict__,
                    "apply": True,
                    "preview_digest": production_preview["preview_digest"],
                    "acknowledgement": RECONCILIATION_ACKNOWLEDGEMENT,
                }
            )
        )
        self.assertEqual(fixture_as_production["status"], "blocked")
        self.assertEqual(production_as_fixture["status"], "blocked")
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_production_profile_rejects_fixture_and_fixture_cannot_relabel_production(self) -> None:
        fixture, production, config, fixture_request = self._fixture_context()
        service = AssetIdentityInsertAuthorizationReconciler(config)
        wrong_production = service.preview(
            AssetIdentitySchemaReconciliationRequest(
                database_path=fixture,
                backup_directory=self.backups,
                requested_by="operator",
                reason="wrong profile",
                profile="production",
                timeout_seconds=30,
            )
        )
        relabeled_production = service.preview(
            AssetIdentitySchemaReconciliationRequest(
                database_path=production,
                backup_directory=self.backups,
                requested_by=fixture_request.requested_by,
                reason=fixture_request.reason,
                profile="fixture",
                timeout_seconds=30,
            )
        )
        self.assertEqual(wrong_production["status"], "blocked")
        self.assertEqual(relabeled_production["status"], "blocked")
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_writer_phase_failures_return_structured_recovery(self) -> None:
        class BeginFailure(AssetIdentityInsertAuthorizationReconciler):
            @staticmethod
            def _begin_writer_transaction(conn) -> None:
                raise RuntimeError("injected begin failure")

        class PostRevalidationFailure(AssetIdentityInsertAuthorizationReconciler):
            def _after_writer_revalidation(self) -> None:
                raise RuntimeError("injected post-revalidation failure")

        for implementation in (BeginFailure, PostRevalidationFailure):
            with self.subTest(implementation=implementation.__name__):
                service = implementation(self.config)
                preview = service.preview(self._request())
                result = service.apply(
                    self._request(
                        apply=True,
                        preview_digest=preview["preview_digest"],
                        acknowledgement=RECONCILIATION_ACKNOWLEDGEMENT,
                    )
                )
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["failure_classification"], "writer_phase_failed")
                self.assertTrue(result["backup_verified"])
                self.assertFalse(result["trigger_created"])
                self.assertEqual(result["durable_state"], "source_exact")
                self.assertFalse(result["transaction_active"])
                self.assertNotIn(
                    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
                    self._schema_names(),
                )


if __name__ == "__main__":
    unittest.main()
