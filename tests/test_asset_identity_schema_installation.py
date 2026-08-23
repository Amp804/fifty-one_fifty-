from __future__ import annotations
from contextlib import closing
from contextlib import redirect_stdout
from copy import deepcopy
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from library_manager.asset_identity_schema_installation import (
    AssetIdentitySchemaInstaller,
    BackupError,
    SCHEMA_INSTALL_ACKNOWLEDGEMENT,
    SchemaInstallationRequest,
    _canonical_sha256,
    _required_provenance,
)
from library_manager.config import AppConfig
from library_manager.config import LibraryRootConfig, REPO_ROOT
from library_manager.ingestion_registration import (
    ControlledFileRegistrationService,
    registration_database_target_summary,
)
from library_manager.db.readonly import ReadOnlySQLite


class AssetIdentitySchemaInstallationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "legacy.sqlite"
        self.backup_tmp = tempfile.TemporaryDirectory()
        self.backups = Path(self.backup_tmp.name)
        self.config = AppConfig.from_dict({"database": {"production_path": str(self.path), "fixture_path": str(self.path)}})
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript("CREATE TABLE files(file_id INTEGER PRIMARY KEY,path TEXT NOT NULL UNIQUE); CREATE TABLE unrelated(value TEXT);")
            conn.executemany("INSERT INTO files VALUES (?,?)", [(1,"a.jpg"),(2,"b.jpg")])
            conn.execute("INSERT INTO unrelated VALUES ('preserved')")
            conn.commit()

    def tearDown(self) -> None:
        self.backup_tmp.cleanup()
        self.tmp.cleanup()

    def _assert_public_output_redacted(self, payload, *forbidden: str) -> None:
        def walk(value) -> None:
            if isinstance(value, dict):
                for child in value.values():
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)
            elif isinstance(value, str):
                for text in forbidden:
                    self.assertNotIn(text, value)
        walk(payload)

    def test_dry_run_is_read_only_and_apply_installs_only_canonical_schema(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        request = SchemaInstallationRequest(self.path, self.backups, False, None, None, "schema-install-1", "test operator", "install canonical schema")
        preview = service.preview(request)
        self.assertEqual(preview["status"], "installable")
        self.assertFalse(preview["database_written"])
        self.assertEqual(list(self.backups.iterdir()), [])
        applied = service.apply(SchemaInstallationRequest(self.path, self.backups, True, preview["preview_digest"], SCHEMA_INSTALL_ACKNOWLEDGEMENT, "schema-install-1", "test operator", "install canonical schema"))
        self.assertEqual(applied["status"], "installed")
        self.assertTrue(applied["backup_verified"])
        self.assertEqual(applied["backup"]["backup_state"], "published_verified")
        self.assertTrue((self.backups / applied["backup"]["name"]).is_file())
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM unrelated").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM asset_identities").fetchone()[0], 0)
        again = service.preview(request)
        self.assertEqual(again["status"], "already_installed")

    def test_stale_digest_blocks_before_backup(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        preview = service.preview(SchemaInstallationRequest(self.path, self.backups))
        result = service.apply(SchemaInstallationRequest(self.path, self.backups, True, "0" * 64, SCHEMA_INSTALL_ACKNOWLEDGEMENT, "schema-install-2", "test operator", "install canonical schema"))
        self.assertEqual(result["failure_classification"], "stale_preview")
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_public_target_summary_is_the_registration_projection_and_paths_never_escape(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        request = SchemaInstallationRequest(self.path, self.backups)
        preview = service.preview(request)
        registration = ControlledFileRegistrationService(
            ReadOnlySQLite(self.path), config=self.config
        )
        classified = registration._registration_database_target("production")
        self.assertEqual(
            preview["target_summary"],
            registration_database_target_summary(classified),
        )
        blocked = service.apply(
            SchemaInstallationRequest(
                self.path, self.backups, True, "0" * 64,
                SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason",
            )
        )
        forbidden = [str(self.path), str(self.backups), str(Path(__file__).resolve()), str(self.tmp.name)]
        for payload in (preview, blocked):
            rendered = repr(payload)
            for value in forbidden:
                self.assertNotIn(value, rendered)

    def test_private_descriptor_digest_binds_every_authorization_fact(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        request = SchemaInstallationRequest(
            self.path, self.backups, False, None, None,
            "operation", "operator", "reason", 37, "production",
        )
        options = {
            "profile": "production", "timeout_seconds": 37, "preview_digest": None,
            "operation_id": "operation", "requested_by": "operator", "reason": "reason",
        }
        descriptor, _source, _target, _facts = service._build_private_descriptor(
            request, options, stage="test"
        )
        baseline = _canonical_sha256(descriptor)
        changes = (
            ("asset_identity_schema.definition_fingerprint", "different-schema"),
            ("database_identity.schema_fingerprint", "different-database"),
            ("database_identity.schema_facts.journal_mode", "wal"),
            ("target_classification.target_kind", "fixture_or_other"),
            ("existing_schema.schema_status", "partial"),
            ("existing_counts.files_rows", 999),
            ("backup_parent.canonical_directory_key", "different-backup"),
            ("provenance.reason", "different reason"),
            ("request_options.timeout_seconds", 38),
            ("request_options.profile", "fixture"),
        )
        for dotted, replacement in changes:
            changed = deepcopy(descriptor)
            cursor = changed
            *parents, leaf = dotted.split(".")
            for parent in parents:
                cursor = cursor[parent]
            cursor[leaf] = replacement
            self.assertNotEqual(baseline, _canonical_sha256(changed), dotted)

    def test_apply_invalid_inputs_and_stale_digest_touch_no_backup_or_writer(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        invalid = (
            SchemaInstallationRequest(self.path, self.backups, True, "0" * 64, SCHEMA_INSTALL_ACKNOWLEDGEMENT, None, "operator", "reason"),
            SchemaInstallationRequest(self.path, self.backups, True, "0" * 64, SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason", 0),
            SchemaInstallationRequest(self.path, self.backups, True, "0" * 64, SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason", 120, "unknown"),
        )
        with patch.object(service, "_create_verified_backup") as backup, patch.object(service, "_open_writer_connection") as writer:
            for request in invalid:
                result = service.apply(request)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["failure_classification"], "invalid_request")
            stale = service.apply(SchemaInstallationRequest(self.path, self.backups, True, "0" * 64, SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason"))
        self.assertEqual(stale["failure_classification"], "stale_preview")
        backup.assert_not_called()
        writer.assert_not_called()
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_apply_target_mismatch_is_blocked_without_backup(self) -> None:
        other = Path(self.tmp.name) / "other.sqlite"
        with closing(sqlite3.connect(other)) as conn:
            conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY,path TEXT NOT NULL UNIQUE)")
            conn.commit()
        service = AssetIdentitySchemaInstaller(self.config)
        with patch.object(service, "_create_verified_backup") as backup:
            result = service.apply(SchemaInstallationRequest(other, self.backups, True, "0" * 64, SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason"))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["failure_classification"], "target_or_backup_validation_failed")
        backup.assert_not_called()

    def test_fixture_profile_against_configured_production_is_blocked(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        result = service.preview(
            SchemaInstallationRequest(self.path, self.backups, profile="fixture")
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["failure_classification"], "target_or_backup_validation_failed")

    def test_resolved_alias_has_the_same_configured_target_classification(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        alias = Path(self.tmp.name) / "." / self.path.name
        preview = service.preview(SchemaInstallationRequest(alias, self.backups))
        self.assertEqual(preview["status"], "installable")
        self.assertEqual(preview["target_summary"]["match_basis"], "canonical_path")

    def test_case_alias_has_the_same_configured_target_classification_on_windows(self) -> None:
        if os.name != "nt":
            self.skipTest("case-insensitive filesystem alias is a Windows-only regression")
        service = AssetIdentitySchemaInstaller(self.config)
        alias = self.path.with_name(self.path.name.upper())
        preview = service.preview(SchemaInstallationRequest(alias, self.backups))
        self.assertEqual(preview["status"], "installable")
        self.assertEqual(preview["target_summary"]["match_basis"], "canonical_path")

    def test_hard_link_alias_has_the_same_configured_target_classification(self) -> None:
        alias = Path(self.tmp.name) / "hard-link.sqlite"
        try:
            os.link(self.path, alias)
        except OSError as exc:
            self.skipTest(f"hard links unavailable: {exc}")
        service = AssetIdentitySchemaInstaller(self.config)
        preview = service.preview(SchemaInstallationRequest(alias, self.backups))
        self.assertEqual(preview["status"], "installable")
        self.assertEqual(preview["target_summary"]["match_basis"], "filesystem_identity")

    def test_provenance_wrapper_matches_controlled_registration_limits(self) -> None:
        forbidden = ("\t", "\r", "\n", "\x85", "\u2028", "\u2029", "\u200e", "\0")
        for limit in (128, 256, 2048):
            for character in forbidden:
                for value in (f"{character}valid", f"valid{character}text", f"valid{character}"):
                    with self.assertRaises(ValueError):
                        _required_provenance(value, "field", limit, True)
            for value in (None, 1, "", " " * 3, "x" * (limit + 1)):
                with self.assertRaises(ValueError):
                    _required_provenance(value, "field", limit, True)
            self.assertEqual(_required_provenance("  café 世界  ", "field", limit, True), "café 世界")

    def test_revalidation_disagreement_before_backup_blocks_without_backup(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        preview = service.preview(SchemaInstallationRequest(self.path, self.backups, False, None, None, "operation", "operator", "reason"))
        original = service._revalidate_target

        def changed(request, options, *, stage):
            source, target = original(request, options, stage=stage)
            if stage == "before_backup":
                target = deepcopy(target)
                target["match_basis"] = "filesystem_identity"
            return source, target

        with patch.object(service, "_revalidate_target", side_effect=changed), patch.object(service, "_create_verified_backup") as backup:
            result = service.apply(SchemaInstallationRequest(self.path, self.backups, True, preview["preview_digest"], SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason"))
        self.assertEqual(result["failure_classification"], "target_changed_before_backup")
        backup.assert_not_called()

    def test_real_target_replacement_before_backup_is_blocked(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        preview = service.preview(SchemaInstallationRequest(self.path, self.backups, False, None, None, "operation", "operator", "reason"))
        replacement = Path(self.tmp.name) / "replacement.sqlite"
        shutil.copy2(self.path, replacement)
        original = service._revalidate_target

        def replace_before_backup(request, options, *, stage):
            if stage == "before_backup":
                os.replace(replacement, self.path)
            return original(request, options, stage=stage)

        with patch.object(service, "_revalidate_target", side_effect=replace_before_backup), patch.object(service, "_create_verified_backup") as backup:
            result = service.apply(SchemaInstallationRequest(self.path, self.backups, True, preview["preview_digest"], SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason"))
        self.assertEqual(result["failure_classification"], "target_changed_before_backup")
        backup.assert_not_called()

    def test_real_target_replacement_before_writer_is_blocked(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        preview = service.preview(SchemaInstallationRequest(self.path, self.backups, False, None, None, "operation", "operator", "reason"))
        replacement = Path(self.tmp.name) / "replacement.sqlite"
        shutil.copy2(self.path, replacement)

        def replace_after_backup(*_args, **_kwargs):
            os.replace(replacement, self.path)
            return {"backup_state": "published_verified", "name": "synthetic.sqlite", "sha256": "0" * 64, "size_bytes": 1, "logical_verification": {}, "directory_fsync": "unsupported"}

        with patch.object(service, "_create_verified_backup", side_effect=replace_after_backup), patch.object(service, "_open_writer_connection") as writer:
            result = service.apply(SchemaInstallationRequest(self.path, self.backups, True, preview["preview_digest"], SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason"))
        self.assertEqual(result["failure_classification"], "source_changed_during_backup")
        writer.assert_not_called()

    def test_revalidation_at_writer_begin_and_commit_blocks_without_schema_install(self) -> None:
        for stage, expected in (
            ("before_writer_connection", "source_changed_during_backup"),
            ("after_begin", "descriptor_changed_after_begin"),
            ("before_commit", "precommit_revalidation_failed"),
        ):
            with self.subTest(stage=stage):
                local = tempfile.TemporaryDirectory()
                backups = Path(local.name)
                service = AssetIdentitySchemaInstaller(self.config)
                preview = service.preview(SchemaInstallationRequest(self.path, backups, False, None, None, "operation", "operator", "reason"))
                original = service._revalidate_target

                # Retain the test stage as a default argument so each closure
                # uses this subtest's boundary rather than a later iteration.
                def changed_bound(request, options, *, stage, _stage=stage):
                    source, target = original(request, options, stage=stage)
                    if stage == _stage:
                        target = deepcopy(target)
                        target["match_basis"] = "filesystem_identity"
                    return source, target

                with patch.object(service, "_revalidate_target", side_effect=changed_bound):
                    result = service.apply(SchemaInstallationRequest(self.path, backups, True, preview["preview_digest"], SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason"))
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["failure_classification"], expected)
                with closing(sqlite3.connect(self.path)) as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE name='asset_identities'").fetchone()[0], 0)
                local.cleanup()

    def _private_backup_inputs(self, service: AssetIdentitySchemaInstaller):
        request = SchemaInstallationRequest(
            self.path, self.backups, False, None, None,
            "backup-operation", "backup-operator", "backup reason",
        )
        options = {
            "profile": "production", "timeout_seconds": 120,
            "preview_digest": None, "operation_id": "backup-operation",
            "requested_by": "backup-operator", "reason": "backup reason",
        }
        return service._build_private_descriptor(request, options, stage="backup-test")

    def test_wal_visible_backup_is_logically_verified_without_source_artifacts(self) -> None:
        writer = sqlite3.connect(self.path)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO files VALUES (3, 'wal-visible.jpg')")
        writer.commit()
        main_before = self.path.read_bytes()
        wal_path = Path(str(self.path) + "-wal")
        wal_before = wal_path.read_bytes()
        service = AssetIdentitySchemaInstaller(self.config, backup_page_batch_size=1)
        descriptor, source, _target, facts = self._private_backup_inputs(service)
        backup = service._create_verified_backup(source, descriptor, facts, deadline=service._clock() + 120)
        final = self.backups / backup["name"]
        self.assertEqual(main_before, self.path.read_bytes())
        self.assertEqual(wal_before, wal_path.read_bytes())
        self.assertFalse(Path(str(self.path) + "-journal").exists())
        with closing(sqlite3.connect(final)) as check:
            self.assertEqual(check.execute("SELECT COUNT(*) FROM files").fetchone()[0], 3)
        self.assertTrue(backup["logical_verification"]["integrity_check_ok"])
        writer.close()

    def test_backup_destination_classification_blocks_source_repository_and_media_roots(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        for directory in (self.path.parent, REPO_ROOT):
            result = service.preview(SchemaInstallationRequest(self.path, directory))
            self.assertEqual(result["status"], "blocked")
        media = Path(self.tmp.name) / "media"
        media.mkdir()
        config = AppConfig.from_dict({
            "database": {"production_path": str(self.path), "fixture_path": str(self.path)},
            "library_roots": [{"root_id": "media", "root_name": "Media", "path": str(media)}],
        })
        result = AssetIdentitySchemaInstaller(config).preview(SchemaInstallationRequest(self.path, media))
        self.assertEqual(result["status"], "blocked")

    def test_streaming_hash_uses_multiple_bounded_reads_and_deadline(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config, hash_chunk_size=32)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        with open(reservation.temporary_path, "wb") as handle:
            handle.write(b"x" * 160)
        calls: list[int] = []
        original = service._read_hash_chunk

        def observed(descriptor: int, size: int) -> bytes:
            calls.append(size)
            return original(descriptor, size)

        with patch.object(service, "_read_hash_chunk", side_effect=observed):
            evidence = service._hash_and_fsync_backup(reservation, service._clock() + 120)
        self.assertGreater(evidence["hash_chunks"], 1)
        self.assertGreater(len(calls), 2)
        self.assertTrue(all(size == 32 for size in calls))
        service._cleanup_backup_temporary(reservation)

        class Clock:
            value = 0.0
            def __call__(self):
                return self.value

        clock = Clock()
        expiring = AssetIdentitySchemaInstaller(self.config, clock=clock, hash_chunk_size=32)
        reservation = expiring._reserve_backup_destination(source, self.backups)
        with open(reservation.temporary_path, "wb") as handle:
            handle.write(b"x" * 160)
        original = expiring._read_hash_chunk

        def advances_clock(descriptor: int, size: int) -> bytes:
            clock.value += 1.0
            return original(descriptor, size)

        with patch.object(expiring, "_read_hash_chunk", side_effect=advances_clock):
            with self.assertRaises(BackupError):
                expiring._hash_and_fsync_backup(reservation, 1.0)
        self.assertEqual(expiring._cleanup_backup_temporary(reservation), "failed_cleanup_proven")

    def test_published_backup_survives_later_schema_failure_and_public_result_is_redacted(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        preview = service.preview(SchemaInstallationRequest(self.path, self.backups, False, None, None, "operation", "operator", "reason"))
        with patch("library_manager.asset_identity_schema_installation.install_asset_identity_schema_in_transaction", side_effect=RuntimeError("synthetic ddl failure")):
            result = service.apply(SchemaInstallationRequest(self.path, self.backups, True, preview["preview_digest"], SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason"))
        self.assertEqual(result["failure_classification"], "schema_installation_failed")
        self.assertEqual(result["backup"]["backup_state"], "published_verified")
        self.assertTrue((self.backups / result["backup"]["name"]).is_file())
        self.assertNotIn(str(self.backups), repr(result))

    def test_copy_and_logical_verification_deadlines_use_real_sqlite_work(self) -> None:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executemany("INSERT INTO files VALUES (?, ?)", [(index, f"{index}.jpg") for index in range(3, 4000)])
            conn.commit()

        class IncrementingClock:
            def __init__(self):
                self.value = 0.0
            def __call__(self):
                value = self.value
                self.value += 0.1
                return value

        clock = IncrementingClock()
        service = AssetIdentitySchemaInstaller(self.config, clock=clock, backup_page_batch_size=1)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        with self.assertRaises(BackupError) as copied:
            service._copy_sqlite_backup(source, reservation, 0.25)
        self.assertEqual(copied.exception.classification, "backup_deadline_exceeded")
        service._cleanup_backup_temporary(reservation)

        # First make one real copied SQLite backup, then expire while SQLite
        # executes integrity_check through the guarded progress callback.
        stable = AssetIdentitySchemaInstaller(self.config, backup_page_batch_size=1)
        _descriptor, source, _target, facts = self._private_backup_inputs(stable)
        reservation = stable._reserve_backup_destination(source, self.backups)
        stable._copy_sqlite_backup(source, reservation, stable._clock() + 120)
        clock = IncrementingClock()
        expiring = AssetIdentitySchemaInstaller(self.config, clock=clock)
        with self.assertRaises(BackupError) as verified:
            expiring._verify_backup(reservation, _descriptor, facts, 0.25)
        self.assertEqual(verified.exception.classification, "backup_deadline_exceeded")
        self.assertEqual(stable._cleanup_backup_temporary(reservation), "failed_cleanup_proven")

    def test_publication_never_overwrites_competitor_and_cleanup_state_is_precise(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        reservation.final_path.write_bytes(b"competitor")
        with self.assertRaises(BackupError) as collision:
            service._publish_backup(reservation, {"sha256": "0" * 64, "size_bytes": 0, "logical_verification": {}, "directory_fsync": "unsupported"})
        self.assertEqual(collision.exception.classification, "backup_destination_collision")
        self.assertEqual(reservation.final_path.read_bytes(), b"competitor")
        self.assertEqual(service._cleanup_backup_temporary(reservation), "failed_cleanup_proven")
        reservation.final_path.unlink()

        with patch.object(service, "_copy_sqlite_backup", side_effect=RuntimeError("primary copy failure")), patch.object(service, "_cleanup_backup_temporary", return_value="failed_cleanup_unproven"):
            with self.assertRaises(BackupError) as failure:
                service._create_verified_backup(source, _descriptor, _facts, deadline=service._clock() + 120)
        self.assertEqual(failure.exception.classification, "backup_failed")
        self.assertEqual(failure.exception.recovery_status, "failed_cleanup_unproven")
        # The operation created no final artifact and did not claim one.
        self.assertFalse(any(path.suffix == ".sqlite" for path in self.backups.iterdir()))

    def test_reparse_alias_is_blocked_when_supported(self) -> None:
        alias = Path(self.tmp.name) / "backup-alias"
        try:
            os.symlink(self.backups, alias, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"directory symlink unavailable: {exc}")
        result = AssetIdentitySchemaInstaller(self.config).preview(SchemaInstallationRequest(self.path, alias))
        self.assertEqual(result["status"], "blocked")

    def test_windows_directory_junction_is_blocked_when_creation_is_available(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction regression")
        alias = Path(self.tmp.name) / "backup-junction"
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(alias), str(self.backups)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            self.skipTest(f"junction creation failed: {completed.stderr.strip() or completed.stdout.strip()}")
        result = AssetIdentitySchemaInstaller(self.config).preview(SchemaInstallationRequest(self.path, alias))
        self.assertEqual(result["status"], "blocked")

    def test_source_change_during_real_backup_blocks_writer_and_retains_backup(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        preview = service.preview(SchemaInstallationRequest(self.path, self.backups, False, None, None, "operation", "operator", "reason"))
        replacement = Path(self.tmp.name) / "replacement.sqlite"
        shutil.copy2(self.path, replacement)
        original = service._copy_sqlite_backup

        def copy_then_replace(*args, **kwargs):
            original(*args, **kwargs)
            os.replace(replacement, self.path)

        with patch.object(service, "_copy_sqlite_backup", side_effect=copy_then_replace), patch.object(service, "_open_writer_connection") as writer:
            result = service.apply(SchemaInstallationRequest(self.path, self.backups, True, preview["preview_digest"], SCHEMA_INSTALL_ACKNOWLEDGEMENT, "operation", "operator", "reason"))
        self.assertEqual(result["failure_classification"], "source_changed_during_backup")
        self.assertEqual(result["backup"]["backup_state"], "published_verified")
        writer.assert_not_called()

    def test_rw_writer_mode_does_not_create_a_missing_database(self) -> None:
        missing = Path(self.tmp.name) / "missing.sqlite"
        service = AssetIdentitySchemaInstaller(self.config)
        with self.assertRaises(sqlite3.OperationalError):
            service._open_writer_connection(missing.as_uri() + "?mode=rw", timeout=0.0)
        self.assertFalse(missing.exists())

    def test_precommit_error_rolls_back_and_independently_confirms_original_state(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        operation_id, requested_by, reason = r"C:\commit\pre", "/commit/pre", r"C:\commit\reason"
        preview = service.preview(SchemaInstallationRequest(self.path, self.backups, False, None, None, operation_id, requested_by, reason))
        observed: list[bool] = []
        import library_manager.asset_identity_schema_installation as installation
        original = installation.install_asset_identity_schema_in_transaction

        def inside_transaction(conn):
            observed.append(conn.in_transaction)
            return original(conn)

        with patch("library_manager.asset_identity_schema_installation.install_asset_identity_schema_in_transaction", side_effect=inside_transaction), patch.object(service, "_commit_writer", side_effect=sqlite3.OperationalError("synthetic commit failure")):
            result = service.apply(SchemaInstallationRequest(self.path, self.backups, True, preview["preview_digest"], SCHEMA_INSTALL_ACKNOWLEDGEMENT, operation_id, requested_by, reason))
        self.assertEqual(observed, [True])
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["failure_classification"], "commit_not_applied")
        self.assertFalse(result["database_written"])
        self.assertFalse(result["schema_installed"])
        self.assertTrue(result["commit_recovery"]["rollback"]["rollback_completed"])
        self._assert_public_output_redacted(result, operation_id, requested_by, reason, str(self.path), str(self.backups))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE name='asset_identities'").fetchone()[0], 0)

    def test_commit_then_error_reports_durably_committed_recovery_required_state(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        operation_id, requested_by, reason = r"C:\commit\confirmed", "/commit/confirmed", r"C:\commit\reason"
        request = SchemaInstallationRequest(
            self.path, self.backups, False, None, None,
            operation_id, requested_by, reason,
        )
        preview = service.preview(request)

        def commit_then_raise(conn):
            conn.commit()
            raise sqlite3.OperationalError("synthetic post-commit error")

        with patch.object(service, "_commit_writer", side_effect=commit_then_raise):
            result = service.apply(SchemaInstallationRequest(
                self.path, self.backups, True, preview["preview_digest"],
                SCHEMA_INSTALL_ACKNOWLEDGEMENT, operation_id, requested_by, reason,
            ))
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["failure_classification"], "commit_confirmed_after_error")
        self.assertTrue(result["database_written"])
        self.assertTrue(result["schema_installed"])
        self.assertIsNone(result["commit_recovery"]["rollback"])
        self._assert_public_output_redacted(result, operation_id, requested_by, reason, str(self.path), str(self.backups))
        self.assertEqual(result["recovery_status"], "commit_confirmed_after_error_backup_retained")
        self.assertTrue((self.backups / result["backup"]["name"]).is_file())
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE name='asset_identities'").fetchone()[0], 1)

    def test_failed_independent_commit_inspection_is_explicitly_indeterminate(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        operation_id, requested_by, reason = r"C:\commit\indeterminate", "/commit/indeterminate", r"C:\commit\reason"
        preview = service.preview(SchemaInstallationRequest(
            self.path, self.backups, False, None, None,
            operation_id, requested_by, reason,
        ))
        import library_manager.asset_identity_schema_installation as installation
        original_reader = installation.ReadOnlySQLite
        inspection_should_fail = False

        def reader_factory(*args, **kwargs):
            if inspection_should_fail:
                raise RuntimeError("synthetic independent inspection failure")
            return original_reader(*args, **kwargs)

        def commit_then_raise(conn):
            nonlocal inspection_should_fail
            conn.commit()
            inspection_should_fail = True
            raise sqlite3.OperationalError("synthetic post-commit error")

        with patch("library_manager.asset_identity_schema_installation.ReadOnlySQLite", side_effect=reader_factory), patch.object(service, "_commit_writer", side_effect=commit_then_raise):
            result = service.apply(SchemaInstallationRequest(
                self.path, self.backups, True, preview["preview_digest"],
                SCHEMA_INSTALL_ACKNOWLEDGEMENT, operation_id, requested_by, reason,
            ))
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["failure_classification"], "commit_outcome_indeterminate")
        self.assertIsNone(result["database_written"])
        self.assertIsNone(result["schema_installed"])
        self._assert_public_output_redacted(result, operation_id, requested_by, reason, str(self.path), str(self.backups))
        self.assertEqual(result["recovery_status"], "commit_outcome_indeterminate_backup_retained")
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE name='asset_identities'").fetchone()[0], 1)

    def test_real_exclusive_lock_deadline_is_bounded_and_cleans_only_temporary_backup(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        reservation = service._reserve_backup_destination(self.path, self.backups)
        lock = sqlite3.connect(self.path, timeout=0.0)
        lock.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        try:
            with self.assertRaises(BackupError) as raised:
                service._copy_sqlite_backup(self.path, reservation, started + 0.15)
        finally:
            elapsed = time.monotonic() - started
            lock.rollback()
            lock.close()
        self.assertEqual(raised.exception.classification, "backup_deadline_exceeded")
        self.assertLess(elapsed, 1.0)
        self.assertEqual(service._cleanup_backup_temporary(reservation), "failed_cleanup_proven")
        self.assertFalse(any(item.suffix == ".sqlite" for item in self.backups.iterdir()))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE name='asset_identities'").fetchone()[0], 0)

    def test_locked_backup_verification_is_bounded_after_copy(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        descriptor, source, _target, facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        service._copy_sqlite_backup(source, reservation, time.monotonic() + 10)
        lock = sqlite3.connect(reservation.temporary_path, timeout=0.0)
        lock.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        try:
            with self.assertRaises(BackupError) as raised:
                service._verify_backup(reservation, descriptor, facts, started + 0.15)
        finally:
            elapsed = time.monotonic() - started
            lock.rollback()
            lock.close()
        self.assertEqual(raised.exception.classification, "backup_deadline_exceeded")
        self.assertLess(elapsed, 1.0)
        self.assertEqual(service._cleanup_backup_temporary(reservation), "failed_cleanup_proven")

    def test_nonexpired_backup_locked_error_remains_sqlite_error(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        reservation = service._reserve_backup_destination(self.path, self.backups)

        class LockedConnection:
            def backup(self, *_args, **_kwargs):
                raise sqlite3.OperationalError("database is locked")
            def set_progress_handler(self, *_args):
                return None
            def close(self):
                return None

        with patch.object(service, "_backup_connection", side_effect=(LockedConnection(), LockedConnection())):
            with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                service._copy_sqlite_backup(self.path, reservation, time.monotonic() + 10)
        self.assertEqual(service._cleanup_backup_temporary(reservation), "failed_cleanup_proven")

    def test_provenance_is_private_across_service_and_cli_results(self) -> None:
        operation_id = r"C:\provenance\operation"
        requested_by = "/provenance/requested-by"
        reason = r"C:\provenance\reason"
        forbidden = (operation_id, requested_by, reason, str(self.path), str(self.backups))
        service = AssetIdentitySchemaInstaller(self.config)
        request = SchemaInstallationRequest(
            self.path, self.backups, False, None, None,
            operation_id, requested_by, reason,
        )
        preview = service.preview(request)
        changed = service.preview(SchemaInstallationRequest(
            self.path, self.backups, False, None, None,
            operation_id, requested_by, reason + "-changed",
        ))
        self.assertNotEqual(preview["preview_digest"], changed["preview_digest"])
        self.assertTrue(preview["provenance_bound"])
        self._assert_public_output_redacted(preview, *forbidden)
        stale = service.apply(SchemaInstallationRequest(
            self.path, self.backups, True, "0" * 64,
            SCHEMA_INSTALL_ACKNOWLEDGEMENT, operation_id, requested_by, reason,
        ))
        self._assert_public_output_redacted(stale, *forbidden)
        with patch.object(service, "_create_verified_backup", side_effect=BackupError("synthetic_backup_failure", "not_started", recovery_status="failed_cleanup_proven")):
            backup_failure = service.apply(SchemaInstallationRequest(
                self.path, self.backups, True, preview["preview_digest"],
                SCHEMA_INSTALL_ACKNOWLEDGEMENT, operation_id, requested_by, reason,
            ))
        self._assert_public_output_redacted(backup_failure, *forbidden)

        script = Path(__file__).resolve().parents[1] / "tools" / "install_asset_identity_schema.py"
        spec = importlib.util.spec_from_file_location("schema_install_cli_redaction", script)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with patch.object(module, "AssetIdentitySchemaInstaller", return_value=service), redirect_stdout(io.StringIO()) as output:
            exit_code = module.main([
                "--db-path", str(self.path), "--backup-dir", str(self.backups),
                "--operation-id", operation_id, "--requested-by", requested_by,
                "--reason", reason,
            ])
        self.assertEqual(exit_code, 0)
        self._assert_public_output_redacted(json.loads(output.getvalue()), *forbidden)
        success = service.apply(SchemaInstallationRequest(
            self.path, self.backups, True, preview["preview_digest"],
            SCHEMA_INSTALL_ACKNOWLEDGEMENT, operation_id, requested_by, reason,
        ))
        self.assertEqual(success["status"], "installed")
        self._assert_public_output_redacted(success, *forbidden)

    def test_partial_schema_blocks_installer_without_mutation(self) -> None:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TABLE asset_identities(file_id INTEGER)")
            conn.commit()
        result = AssetIdentitySchemaInstaller(self.config).preview(SchemaInstallationRequest(self.path, self.backups))
        self.assertEqual(result["status"], "requires_reconciliation")
        self.assertFalse(result["database_written"])

    def test_cli_is_dry_run_first_and_has_no_uuid_or_http_surface(self) -> None:
        script = Path(__file__).resolve().parents[1] / "tools" / "install_asset_identity_schema.py"
        spec = importlib.util.spec_from_file_location("schema_install_cli_test", script)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        requests: list[SchemaInstallationRequest] = []

        class FakeInstaller:
            def preview(self, request):
                requests.append(request)
                return {"status": "installable", "database_written": False}
            def apply(self, request):
                requests.append(request)
                if request.operation_id == "recovery":
                    return {
                        "status": "recovery_required",
                        "database_written": True,
                        "failure_classification": "commit_confirmed_after_error",
                        "recovery_status": "commit_confirmed_after_error_backup_retained",
                    }
                return {"status": "blocked", "database_written": False}

        with patch.object(module, "AssetIdentitySchemaInstaller", FakeInstaller), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(module.main(["--db-path", "fixture.sqlite", "--backup-dir", "backup"]), 0)
            self.assertEqual(module.main(["--db-path", "fixture.sqlite", "--backup-dir", "backup", "--apply", "--preview-digest", "0" * 64, "--acknowledgement", SCHEMA_INSTALL_ACKNOWLEDGEMENT, "--operation-id", "op", "--requested-by", "operator", "--reason", "reason"]), 2)
            self.assertEqual(module.main(["--db-path", "fixture.sqlite", "--backup-dir", "backup", "--apply", "--preview-digest", "0" * 64, "--acknowledgement", SCHEMA_INSTALL_ACKNOWLEDGEMENT, "--operation-id", "recovery", "--requested-by", "operator", "--reason", "reason"]), 3)
        self.assertFalse(requests[0].apply)
        self.assertTrue(requests[1].apply)
        self.assertEqual(requests[1].preview_digest, "0" * 64)
        self.assertEqual(requests[1].acknowledgement, SCHEMA_INSTALL_ACKNOWLEDGEMENT)
        cli_payloads = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(cli_payloads[-1]["failure_classification"], "commit_confirmed_after_error")
        self.assertEqual(cli_payloads[-1]["recovery_status"], "commit_confirmed_after_error_backup_retained")
        source = script.read_text(encoding="utf-8")
        self.assertNotIn("uuid", source.lower())
        self.assertNotIn("backfill", source.lower())
        self.assertNotIn("fastapi", source.lower())
