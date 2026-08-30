from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from library_manager.asset_identity import install_asset_identity_schema
from library_manager.config import AppConfig
import library_manager.guarded_operation_checkpoint as checkpoint
import library_manager.guarded_operation_checkpoint_schema_installation as installation
from library_manager.guarded_operation_checkpoint_schema_installation import (
    CHECKPOINT_SCHEMA_INSTALL_ACKNOWLEDGEMENT,
    CheckpointSchemaInstallationRequest,
    EXPECTED_OBJECT_COUNTS,
    GuardedOperationCheckpointSchemaInstaller,
)


class CheckpointSchemaInstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database_tmp = tempfile.TemporaryDirectory()
        self.backup_tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.database_tmp.name) / "fixture.sqlite"
        self.backups = Path(self.backup_tmp.name)
        self.other = Path(self.database_tmp.name) / "other.sqlite"
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript(
                "CREATE TABLE files(file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE);"
                "CREATE TABLE unrelated(value TEXT NOT NULL);"
            )
            conn.executemany(
                "INSERT INTO files(file_id,path) VALUES (?,?)",
                ((1, "a.jpg"), (2, "b.jpg")),
            )
            conn.execute("INSERT INTO unrelated VALUES ('preserved')")
            conn.commit()
            install_asset_identity_schema(conn)
        with closing(sqlite3.connect(self.other)) as conn:
            conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY,path TEXT)")
            conn.commit()
        self.config = AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(self.path),
                    "fixture_path": str(self.other),
                }
            }
        )
        self.uuid_calls = 0

        def uuid_factory() -> uuid.UUID:
            self.uuid_calls += 1
            return uuid.UUID("12345678-1234-4234-9234-123456789abc")

        self.uuid_factory = uuid_factory

    def tearDown(self) -> None:
        self.backup_tmp.cleanup()
        self.database_tmp.cleanup()

    def request(self, **changes: object) -> CheckpointSchemaInstallationRequest:
        request = CheckpointSchemaInstallationRequest(
            database_path=self.path,
            backup_directory=self.backups,
            profile="production",
            operation_id="checkpoint-install-1",
            requested_by="test-operator",
            reason="install canonical checkpoint schema",
        )
        return replace(request, **changes)

    def apply_request(self, digest: str, **changes: object) -> CheckpointSchemaInstallationRequest:
        values = {
            "apply": True,
            "preview_digest": digest,
            "acknowledgement": CHECKPOINT_SCHEMA_INSTALL_ACKNOWLEDGEMENT,
            **changes,
        }
        return self.request(**values)

    def service(self, cls=GuardedOperationCheckpointSchemaInstaller):
        return cls(self.config, uuid_factory=self.uuid_factory)

    def schema(self) -> dict[str, object]:
        with closing(sqlite3.connect(self.path)) as conn:
            return checkpoint.inspect_guarded_operation_checkpoint_schema_connection(conn)

    def wal_writer(self, *, checkpoint_wal: bool = False) -> sqlite3.Connection:
        """Create a committed WAL-mode fixture and retain its source handle."""

        writer = sqlite3.connect(self.path)
        self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO unrelated VALUES ('wal-visible')")
        writer.commit()
        if checkpoint_wal:
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        return writer

    def test_preview_is_deterministic_read_only_and_generates_no_uuid(self) -> None:
        service = self.service()
        first = service.preview(self.request())
        second = service.preview(self.request())
        self.assertEqual(first["status"], "installable")
        self.assertEqual(first["preview_digest"], second["preview_digest"])
        self.assertEqual(self.uuid_calls, 0)
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertEqual(first["descriptor"]["source_state"]["checkpoint_classification"], "absent")
        self.assertEqual(
            first["descriptor"]["source_state"]["sqlite"]["journal_mode"],
            "delete",
        )
        self.assertNotIn("database_instance_id", first["descriptor"]["schema"])
        self.assertFalse(self.schema()["schema_ready"])

    def test_preview_binds_wal_journal_mode_deterministically(self) -> None:
        writer = self.wal_writer()
        try:
            first = self.service().preview(self.request())
            second = self.service().preview(self.request())
        finally:
            writer.close()
        self.assertEqual(first["status"], "installable")
        self.assertEqual(
            first["descriptor"]["source_state"]["sqlite"]["journal_mode"],
            "wal",
        )
        self.assertEqual(first["preview_digest"], second["preview_digest"])
        self.assertEqual(self.uuid_calls, 0)

    def test_journal_mode_change_makes_authorized_preview_stale_without_backup(self) -> None:
        service = self.service()
        preview = service.preview(self.request())
        with closing(sqlite3.connect(self.path)) as writer:
            self.assertEqual(
                writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal"
            )
        result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["failure_classification"], "stale_preview")
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertEqual(self.uuid_calls, 0)

    def test_delete_source_uses_normal_temporary_verification(self) -> None:
        service = self.service()
        preview = service.preview(self.request())
        with patch.object(
            service._verified_backup,
            "create_verified_backup",
            wraps=service._verified_backup.create_verified_backup,
        ) as backup:
            result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertEqual(result["status"], "installed")
        self.assertIs(backup.call_args.kwargs["immutable_verification"], False)
        self.assertEqual(self.uuid_calls, 1)

    def test_empty_wal_source_uses_immutable_destination_verification(self) -> None:
        writer = self.wal_writer(checkpoint_wal=True)
        try:
            wal_path = Path(str(self.path) + "-wal")
            self.assertTrue(wal_path.exists())
            self.assertEqual(wal_path.stat().st_size, 0)
            service = self.service()
            preview = service.preview(self.request())
            with patch.object(
                service._verified_backup,
                "create_verified_backup",
                wraps=service._verified_backup.create_verified_backup,
            ) as backup:
                result = service.apply(self.apply_request(preview["preview_digest"]))
        finally:
            writer.close()
        self.assertEqual(result["status"], "installed")
        self.assertTrue(result["backup_verified"])
        self.assertIs(backup.call_args.kwargs["immutable_verification"], True)
        self.assertEqual(self.uuid_calls, 1)

    def test_committed_wal_frames_are_backed_up_with_immutable_destination_verification(self) -> None:
        writer = self.wal_writer()
        try:
            wal_path = Path(str(self.path) + "-wal")
            self.assertGreater(wal_path.stat().st_size, 0)
            service = self.service()
            preview = service.preview(self.request())
            with patch.object(
                service._verified_backup,
                "create_verified_backup",
                wraps=service._verified_backup.create_verified_backup,
            ) as backup:
                result = service.apply(self.apply_request(preview["preview_digest"]))
        finally:
            writer.close()
        self.assertEqual(result["status"], "installed")
        self.assertIs(backup.call_args.kwargs["immutable_verification"], True)
        published = self.backups / str(result["backup"]["name"])
        with closing(sqlite3.connect(published)) as copied:
            self.assertEqual(
                copied.execute("SELECT COUNT(*) FROM unrelated").fetchone()[0], 2
            )
            self.assertEqual(
                copied.execute(
                    "SELECT COUNT(*) FROM unrelated WHERE value='wal-visible'"
                ).fetchone()[0],
                1,
            )
        self.assertEqual(self.uuid_calls, 1)

    def test_wal_backup_keeps_data_version_watcher_race_proof(self) -> None:
        class InterveningWriter(GuardedOperationCheckpointSchemaInstaller):
            def _after_backup(inner) -> None:
                with closing(sqlite3.connect(self.path)) as writer:
                    writer.execute("INSERT INTO unrelated VALUES ('intervening')")
                    writer.commit()

        source_writer = self.wal_writer()
        try:
            service = self.service(InterveningWriter)
            preview = service.preview(self.request())
            with patch.object(
                service._verified_backup,
                "create_verified_backup",
                wraps=service._verified_backup.create_verified_backup,
            ) as backup:
                result = service.apply(self.apply_request(preview["preview_digest"]))
        finally:
            source_writer.close()
        self.assertEqual(result["failure_classification"], "backup_stale_after_concurrent_commit")
        self.assertIs(backup.call_args.kwargs["immutable_verification"], True)
        self.assertFalse(self.schema()["schema_ready"])
        self.assertEqual(self.uuid_calls, 0)

    def test_apply_installs_exact_schema_and_is_idempotent(self) -> None:
        service = self.service()
        preview = service.preview(self.request())
        result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertEqual(result["status"], "installed")
        self.assertEqual(result["checkpoint_object_counts"], EXPECTED_OBJECT_COUNTS)
        self.assertEqual(self.uuid_calls, 1)
        self.assertEqual(len(list(self.backups.iterdir())), 1)
        facts = self.schema()
        self.assertTrue(facts["schema_ready"])
        instance_id = facts["database_instance_id"]
        self.assertEqual(instance_id, "12345678-1234-4234-9234-123456789abc")
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operation_checkpoint_installation").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operations").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operation_checkpoints").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT value FROM unrelated").fetchone()[0], "preserved")
        backup_count = len(list(self.backups.iterdir()))
        ready_preview = service.preview(self.request())
        again = service.apply(self.apply_request(ready_preview["preview_digest"]))
        self.assertEqual(again["status"], "already_installed")
        self.assertEqual(again["database_instance_id"], instance_id)
        self.assertEqual(len(list(self.backups.iterdir())), backup_count)
        self.assertEqual(self.uuid_calls, 1)

    def test_partial_schema_blocks(self) -> None:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TABLE guarded_operations(value TEXT)")
            conn.commit()
        result = self.service().preview(self.request())
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["checkpoint_source_classification"], "partial")
        self.assertEqual(self.uuid_calls, 0)

    def test_wrong_ack_and_stale_digest_block_before_backup(self) -> None:
        service = self.service()
        preview = service.preview(self.request())
        wrong = service.apply(
            self.apply_request(preview["preview_digest"], acknowledgement="WRONG")
        )
        stale = service.apply(self.apply_request("0" * 64))
        self.assertEqual(wrong["failure_classification"], "acknowledgement_invalid")
        self.assertEqual(stale["failure_classification"], "stale_preview")
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertEqual(self.uuid_calls, 0)

    def test_production_target_mismatch_blocks(self) -> None:
        config = AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(self.other),
                    "fixture_path": str(self.path),
                }
            }
        )
        result = GuardedOperationCheckpointSchemaInstaller(config).preview(self.request())
        self.assertEqual(result["status"], "blocked")

    def test_fixture_profile_accepts_only_configured_fixture_and_cannot_relabel_production(self) -> None:
        fixture_config = AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(self.other),
                    "fixture_path": str(self.path),
                }
            }
        )
        accepted = GuardedOperationCheckpointSchemaInstaller(fixture_config).preview(
            self.request(profile="fixture")
        )
        rejected = self.service().preview(self.request(profile="fixture"))
        self.assertEqual(accepted["status"], "installable")
        self.assertEqual(rejected["status"], "blocked")

    def test_in_transaction_primitive_requires_and_preserves_caller_transaction(self) -> None:
        with closing(sqlite3.connect(self.path)) as conn:
            with self.assertRaises(checkpoint.GuardedOperationCheckpointError):
                checkpoint.install_guarded_operation_checkpoint_schema_in_transaction(conn)
            conn.execute("BEGIN IMMEDIATE")
            checkpoint.install_guarded_operation_checkpoint_schema_in_transaction(
                conn,
                database_instance_id="12345678-1234-4234-9234-123456789abc",
                installed_at="2026-08-29T12:00:00.000Z",
            )
            self.assertTrue(conn.in_transaction)
            self.assertTrue(
                checkpoint.inspect_guarded_operation_checkpoint_schema_connection(conn)[
                    "schema_ready"
                ]
            )
            conn.rollback()
        self.assertFalse(self.schema()["schema_ready"])

    def test_changed_source_before_backup_blocks_without_uuid(self) -> None:
        class ChangedBefore(GuardedOperationCheckpointSchemaInstaller):
            def _create_backup(inner, source, directory, descriptor, *, deadline):
                with closing(sqlite3.connect(source)) as conn:
                    conn.execute("INSERT INTO unrelated VALUES ('changed')")
                    conn.commit()
                return super()._create_backup(source, directory, descriptor, deadline=deadline)

        service = self.service(ChangedBefore)
        preview = service.preview(self.request())
        result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertEqual(result["failure_classification"], "source_changed_before_backup")
        self.assertEqual(self.uuid_calls, 0)

    def test_changed_source_during_backup_blocks_without_uuid(self) -> None:
        class ChangedDuring(GuardedOperationCheckpointSchemaInstaller):
            changed = False

            def _capture_source_evidence(inner, source, conn, *, deadline):
                evidence = super()._capture_source_evidence(
                    source, conn, deadline=deadline
                )
                if not inner.changed:
                    inner.changed = True
                    with closing(sqlite3.connect(source)) as writer:
                        writer.execute("INSERT INTO unrelated VALUES ('changed')")
                        writer.commit()
                return evidence

        service = self.service(ChangedDuring)
        preview = service.preview(self.request())
        result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertNotEqual(result["status"], "installed")
        self.assertEqual(self.uuid_calls, 0)

    def test_writer_commit_after_backup_is_rejected_inside_installer_lock(self) -> None:
        class InterveningWriter(GuardedOperationCheckpointSchemaInstaller):
            def _after_backup(inner) -> None:
                with closing(sqlite3.connect(self.path)) as conn:
                    conn.execute("INSERT INTO unrelated VALUES ('intervening')")
                    conn.commit()

        service = self.service(InterveningWriter)
        preview = service.preview(self.request())
        result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertEqual(result["failure_classification"], "backup_stale_after_concurrent_commit")
        self.assertEqual(self.uuid_calls, 0)
        self.assertFalse(self.schema()["schema_ready"])
        self.assertEqual(len(list(self.backups.iterdir())), 1)

    def test_second_writer_cannot_commit_while_installer_holds_lock(self) -> None:
        completed = threading.Event()
        started = threading.Event()

        class ProbeLock(GuardedOperationCheckpointSchemaInstaller):
            def _after_writer_revalidation(inner, conn) -> None:
                def other_writer() -> None:
                    with closing(sqlite3.connect(self.path, timeout=5)) as other:
                        started.set()
                        other.execute("INSERT INTO unrelated VALUES ('later')")
                        other.commit()
                    completed.set()

                thread = threading.Thread(target=other_writer)
                thread.start()
                self.assertTrue(started.wait(1))
                time.sleep(0.1)
                self.assertFalse(completed.is_set())
                inner.probe_thread = thread

        service = self.service(ProbeLock)
        preview = service.preview(self.request())
        result = service.apply(self.apply_request(preview["preview_digest"]))
        service.probe_thread.join(5)
        self.assertEqual(result["status"], "installed")
        self.assertTrue(completed.is_set())

    def test_ddl_and_singleton_failures_roll_back_to_absent(self) -> None:
        for failure_target in ("ddl", "singleton"):
            with self.subTest(failure_target=failure_target):
                service = self.service()
                preview = service.preview(self.request())
                if failure_target == "ddl":
                    context = patch(
                        "library_manager.guarded_operation_checkpoint_schema_installation.install_guarded_operation_checkpoint_schema_in_transaction",
                        side_effect=RuntimeError("ddl failed"),
                    )
                else:
                    context = patch.object(
                        checkpoint, "_execute_exact", side_effect=RuntimeError("singleton failed")
                    )
                with context:
                    result = service.apply(self.apply_request(preview["preview_digest"]))
                self.assertEqual(result["status"], "blocked")
                self.assertFalse(self.schema()["schema_ready"])
                if failure_target == "ddl":
                    self.assertEqual(self.uuid_calls, 1)
                if failure_target == "singleton":
                    break

    def test_verification_failure_rolls_back(self) -> None:
        service = self.service()
        preview = service.preview(self.request())
        original = installation._logical_state

        def fail_ready(conn):
            value = original(conn)
            if value["checkpoint_classification"] == "ready":
                value["checkpoint_object_counts"] = {"table": 2, "index": 3, "trigger": 9}
            return value

        with patch.object(installation, "_logical_state", side_effect=fail_ready):
            result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertEqual(result["failure_classification"], "post_install_verification_failed")
        self.assertFalse(self.schema()["schema_ready"])

    def test_rollback_failure_is_recovery_required(self) -> None:
        service = self.service()
        preview = service.preview(self.request())
        with patch(
            "library_manager.guarded_operation_checkpoint_schema_installation.install_guarded_operation_checkpoint_schema_in_transaction",
            side_effect=RuntimeError("ddl failed"),
        ), patch.object(service, "_rollback", return_value={"attempted": True, "completed": False}):
            result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["failure_classification"], "rollback_outcome_indeterminate")

    def test_commit_then_raise_is_classified_by_fresh_inspection(self) -> None:
        class CommitThenRaise(GuardedOperationCheckpointSchemaInstaller):
            @staticmethod
            def _commit_writer(conn) -> None:
                conn.commit()
                raise sqlite3.OperationalError("synthetic post-commit error")

        service = self.service(CommitThenRaise)
        preview = service.preview(self.request())
        result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["failure_classification"], "commit_confirmed_after_error")
        self.assertTrue(self.schema()["schema_ready"])

    def test_commit_not_applied_and_inspection_unavailable_classifications(self) -> None:
        class NoCommit(GuardedOperationCheckpointSchemaInstaller):
            @staticmethod
            def _commit_writer(conn) -> None:
                raise sqlite3.OperationalError("synthetic pre-commit error")

        service = self.service(NoCommit)
        preview = service.preview(self.request())
        result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertEqual(result["failure_classification"], "commit_not_applied")
        self.assertFalse(self.schema()["schema_ready"])

        class NoInspection(NoCommit):
            def _durable_outcome(inner, source, before, expected_uuid):
                return "commit_outcome_indeterminate", None

        service = self.service(NoInspection)
        preview = service.preview(self.request())
        result = service.apply(self.apply_request(preview["preview_digest"]))
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["failure_classification"], "commit_outcome_indeterminate")


if __name__ == "__main__":
    unittest.main()
