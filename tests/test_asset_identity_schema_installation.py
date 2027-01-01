from __future__ import annotations
from contextlib import closing
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
import importlib.util
import io
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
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
import library_manager.asset_identity_schema_installation as installation_module
import library_manager.db.verified_sqlite_backup as backup_module
from library_manager.config import AppConfig
from library_manager.config import LibraryRootConfig, REPO_ROOT
from library_manager.ingestion_registration import (
    ControlledFileRegistrationService,
    registration_database_target_summary,
)
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.controlled_writer import RegistrationDeadlineExceededError


def _artifact_snapshot(path: Path) -> dict[str, int | str]:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    details = os.lstat(path)
    return {
        "sha256": digest,
        "device": int(details.st_dev),
        "inode": int(details.st_ino),
        "file_type": int(stat.S_IFMT(details.st_mode)),
        "link_count": int(details.st_nlink),
        "size_bytes": int(details.st_size),
        "mtime_ns": int(details.st_mtime_ns),
        "ctime_ns": int(details.st_ctime_ns),
        "creation_time_ns": int(
            getattr(details, "st_birthtime_ns", details.st_ctime_ns)
        ),
        "file_attributes": int(
            getattr(details, "st_file_attributes", 0) or 0
        ),
    }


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

    def _create_observed_sidecar(
        self,
        service: AssetIdentitySchemaInstaller,
        reservation,
        *,
        journal_mode: str,
    ) -> Path:
        role = "journal" if journal_mode == "PERSIST" else "wal"
        suffix = "-journal" if role == "journal" else "-wal"
        conn = service._backup_connection(
            reservation.temporary_path,
            "rw",
            service._clock() + 120,
            "owned_sidecar_test",
            reservation=reservation,
        )
        try:
            self.assertEqual(
                conn.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0],
                journal_mode.lower(),
            )
            if journal_mode == "WAL":
                conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("UPDATE unrelated SET value='owned-sidecar'")
            conn.commit()
            sidecar = Path(str(reservation.temporary_path) + suffix)
            self.assertTrue(sidecar.is_file())
            service._observe_owned_temporary_sidecars(reservation)
        finally:
            service._close_backup_connection(
                conn,
                reservation,
                observe_temporary_sidecars=True,
            )
        observations = reservation.runtime_state.sidecar_observations[role]
        self.assertGreaterEqual(len(observations), 2)
        self.assertTrue(
            all(
                item.stable_filesystem_identity
                == observations[0].stable_filesystem_identity
                for item in observations
            )
        )
        self.assertTrue(
            {
                "device",
                "inode",
                "file_type",
                "file_attributes",
                "link_count",
                "size_bytes",
                "atime_ns",
                "mtime_ns",
                "ctime_ns",
                "creation_time_ns",
            }
            <= set(observations[0].stat_evidence)
        )
        return sidecar

    def _apply_with_copy_connection_factory(
        self,
        connection_factory,
    ):
        service = AssetIdentitySchemaInstaller(self.config)
        request = SchemaInstallationRequest(
            self.path,
            self.backups,
            False,
            None,
            None,
            "retirement-gate-operation",
            "retirement-gate-operator",
            "prove retirement gates the success path",
        )
        preview = service.preview(request)
        original_copy = service._copy_sqlite_backup
        original_connect = sqlite3.connect
        original_unlink = Path.unlink

        def guarded_connect(*args, **kwargs):
            kwargs["factory"] = connection_factory
            return original_connect(*args, **kwargs)

        def guarded_copy(*args, **kwargs):
            with patch.object(
                installation_module.sqlite3,
                "connect",
                side_effect=guarded_connect,
            ):
                return original_copy(*args, **kwargs)

        def observed_unlink(path, *args, **kwargs):
            return original_unlink(path, *args, **kwargs)

        with patch.object(
            service._verified_backup, "_copy_sqlite_backup", side_effect=guarded_copy
        ), patch.object(service._verified_backup, "_hash_and_fsync_backup") as hashing, patch.object(
            service._verified_backup, "_stream_hash_and_seal_temporary_database"
        ) as sealing, patch.object(
            service._verified_backup, "_fsync_backup_directory"
        ) as fsync_directory, patch.object(
            service._verified_backup, "_publish_backup"
        ) as publication, patch.object(
            service, "_open_writer_connection"
        ) as writer, patch.object(
            service, "_begin_writer_transaction"
        ) as transaction_start, patch.object(
            installation_module, "install_asset_identity_schema_in_transaction"
        ) as ddl, patch.object(
            Path, "unlink", autospec=True, side_effect=observed_unlink
        ) as unlink:
            result = service.apply(
                SchemaInstallationRequest(
                    self.path,
                    self.backups,
                    True,
                    preview["preview_digest"],
                    SCHEMA_INSTALL_ACKNOWLEDGEMENT,
                    "retirement-gate-operation",
                    "retirement-gate-operator",
                    "prove retirement gates the success path",
                )
            )
        hashing.assert_not_called()
        sealing.assert_not_called()
        fsync_directory.assert_not_called()
        publication.assert_not_called()
        unlink.assert_not_called()
        writer.assert_not_called()
        transaction_start.assert_not_called()
        ddl.assert_not_called()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["failure_classification"],
            "backup_connection_retirement_unproven",
        )
        self.assertEqual(result["recovery_status"], "failed_cleanup_unproven")
        self.assertFalse(result["database_written"])
        self.assertFalse(result["backup_verified"])
        self.assertFalse(result["schema_installed"])
        self.assertTrue(
            any(
                path.name.startswith(".asset_identity_v1_")
                for path in self.backups.iterdir()
            )
        )
        self.assertFalse(
            any(
                path.name.startswith("asset_identity_v1_preinstall_")
                for path in self.backups.iterdir()
            )
        )
        with closing(sqlite3.connect(self.path)) as check:
            self.assertEqual(
                check.execute(
                    "SELECT COUNT(*) FROM sqlite_schema "
                    "WHERE name='asset_identities'"
                ).fetchone()[0],
                0,
            )
        return result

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

        with patch.object(service._verified_backup, "_read_hash_chunk", side_effect=observed):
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

        with patch.object(expiring._verified_backup, "_read_hash_chunk", side_effect=advances_clock):
            with self.assertRaises(BackupError):
                expiring._hash_and_fsync_backup(reservation, 1.0)
        self.assertEqual(
            expiring._cleanup_backup_temporary(reservation),
            "failed_cleanup_unproven",
        )
        self.assertTrue(reservation.temporary_path.exists())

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

    def test_deadline_during_wal_backup_verification_removes_every_owned_temporary_artifact(self) -> None:
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            conn.execute("INSERT INTO files VALUES (3, 'wal-deadline.jpg')")
            conn.commit()

        unrelated = {
            "neighbor.sqlite": b"database",
            "neighbor.sqlite-wal": b"wal",
            "neighbor.sqlite-shm": b"shm",
            "neighbor.sqlite-journal": b"journal",
            "ordinary.txt": b"ordinary",
            ".asset_identity_v1_unrelated.tmp-wal": b"other nonce",
        }
        for name, contents in unrelated.items():
            (self.backups / name).write_bytes(contents)
        unrelated_before = {
            name: _artifact_snapshot(self.backups / name) for name in unrelated
        }

        service = AssetIdentitySchemaInstaller(self.config, backup_page_batch_size=1)
        descriptor, source, _target, facts = self._private_backup_inputs(service)
        original_capture = (
            installation_module.capture_registration_database_identity_connection
        )

        def expire_after_integrity_check(database_path, connection, *args, **kwargs):
            if Path(database_path).name.startswith(".asset_identity_v1_"):
                # The installer-owned read-only connection is still open, so its
                # finalizer can capture the WAL/SHM identities before retirement.
                raise RegistrationDeadlineExceededError("backup verification")
            return original_capture(database_path, connection, *args, **kwargs)

        with patch.object(
            installation_module,
            "capture_registration_database_identity_connection",
            side_effect=expire_after_integrity_check,
        ):
            with self.assertRaises(BackupError) as failure:
                service._create_verified_backup(
                    source,
                    descriptor,
                    facts,
                    deadline=service._clock() + 120,
                )

        self.assertEqual(failure.exception.classification, "backup_deadline_exceeded")
        self.assertEqual(failure.exception.recovery_status, "failed_cleanup_proven")
        cleanup = failure.exception.evidence["temporary_cleanup"]
        self.assertEqual(cleanup["status"], "failed_cleanup_proven")
        self.assertEqual(cleanup["failure_count"], 0)
        self.assertEqual(
            set(cleanup["removed_roles"])
            | set(cleanup["proven_absent_roles"]),
            {"database", "wal", "shm", "journal"},
        )
        self.assertFalse(
            any(
                path.name.startswith(".asset_identity_v1_")
                and path.name != ".asset_identity_v1_unrelated.tmp-wal"
                for path in self.backups.iterdir()
            )
        )
        for name in unrelated:
            self.assertEqual(
                _artifact_snapshot(self.backups / name), unrelated_before[name]
            )

    def test_failure_cleanup_removes_owned_persistent_rollback_journal(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        descriptor, source, _target, facts = self._private_backup_inputs(service)

        def fail_after_real_persistent_journal(reservation, *_args, **_kwargs):
            conn = service._backup_connection(
                reservation.temporary_path,
                "rw",
                service._clock() + 120,
                "persistent_journal_test",
                reservation=reservation,
            )
            try:
                self.assertEqual(
                    conn.execute("PRAGMA journal_mode=PERSIST").fetchone()[0],
                    "persist",
                )
                conn.execute("UPDATE unrelated SET value='temporary-only'")
                conn.commit()
                self.assertTrue(
                    Path(str(reservation.temporary_path) + "-journal").is_file()
                )
            finally:
                service._close_backup_connection(
                    conn,
                    reservation,
                    observe_temporary_sidecars=True,
                )
            raise BackupError(
                "backup_logical_verification_failed",
                "copied",
                recovery_status="failed_cleanup_proven",
            )

        source_before = self.path.read_bytes()
        with patch.object(
            service, "_verify_backup", side_effect=fail_after_real_persistent_journal
        ):
            with self.assertRaises(BackupError) as failure:
                service._create_verified_backup(
                    source,
                    descriptor,
                    facts,
                    deadline=service._clock() + 120,
                )
        self.assertEqual(
            failure.exception.classification,
            "backup_logical_verification_failed",
        )
        self.assertEqual(failure.exception.recovery_status, "failed_cleanup_proven")
        self.assertIn(
            "journal",
            failure.exception.evidence["temporary_cleanup"]["removed_roles"],
        )
        self.assertEqual(self.path.read_bytes(), source_before)
        self.assertFalse(
            any(path.name.startswith(".asset_identity_v1_") for path in self.backups.iterdir())
        )

    def test_owned_temporary_cleanup_is_idempotent_and_never_removes_published_backup(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        descriptor, source, _target, facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        service._copy_sqlite_backup(source, reservation, service._clock() + 120)
        logical = service._verify_backup(
            reservation, descriptor, facts, service._clock() + 120
        )
        hashed = service._hash_and_fsync_backup(
            reservation, service._clock() + 120
        )
        hashed["logical_verification"] = logical
        published = service._publish_backup(
            reservation, hashed, service._clock() + 120
        )
        final = self.backups / published["name"]
        final_companions = {
            final: final.read_bytes(),
            Path(str(final) + "-wal"): b"published-wal-neighbor",
            Path(str(final) + "-shm"): b"published-shm-neighbor",
            Path(str(final) + "-journal"): b"published-journal-neighbor",
        }
        for path, contents in tuple(final_companions.items())[1:]:
            path.write_bytes(contents)
        adjacent_database = self.backups / "adjacent.sqlite"
        with closing(sqlite3.connect(adjacent_database)) as conn:
            conn.execute("CREATE TABLE preserved(value TEXT)")
            conn.execute("INSERT INTO preserved VALUES ('yes')")
            conn.commit()
        adjacent = {
            adjacent_database,
            Path(str(adjacent_database) + "-wal"),
            Path(str(adjacent_database) + "-shm"),
            Path(str(adjacent_database) + "-journal"),
            self.backups / "ordinary-preserved.txt",
            *final_companions,
        }
        for path in adjacent - {adjacent_database, *final_companions}:
            path.write_bytes(f"preserved:{path.name}".encode("utf-8"))
        before = {path: _artifact_snapshot(path) for path in adjacent}
        complete_before = {
            path: installation_module._artifact_stat_evidence(os.lstat(path))
            for path in adjacent
        }

        first: dict[str, object] = {}
        second: dict[str, object] = {}
        self.assertEqual(
            service._cleanup_backup_temporary(reservation, diagnostics=first),
            "failed_cleanup_proven",
        )
        self.assertEqual(
            service._cleanup_backup_temporary(reservation, diagnostics=second),
            "failed_cleanup_proven",
        )
        self.assertEqual(first["removed_count"], 0)
        self.assertEqual(second["removed_count"], 0)
        self.assertEqual(first["proven_absent_count"], 4)
        self.assertEqual(second["proven_absent_count"], 4)
        for path in adjacent:
            self.assertEqual(
                installation_module._artifact_stat_evidence(os.lstat(path)),
                complete_before[path],
            )
            self.assertEqual(_artifact_snapshot(path), before[path])

    def test_publication_rejects_same_inode_database_overwrite_after_seal(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        descriptor, source, _target, facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        service._copy_sqlite_backup(source, reservation, service._clock() + 120)
        logical = service._verify_backup(
            reservation, descriptor, facts, service._clock() + 120
        )
        hashed = service._hash_and_fsync_backup(
            reservation, service._clock() + 120
        )
        hashed["logical_verification"] = logical
        before = os.lstat(reservation.temporary_path)
        with reservation.temporary_path.open("r+b") as handle:
            handle.seek(0)
            handle.write(b"not-a-sqlite-header")
            handle.flush()
            os.fsync(handle.fileno())
        after = os.lstat(reservation.temporary_path)
        self.assertEqual(before.st_ino, after.st_ino)
        self.assertEqual(before.st_size, after.st_size)
        self.assertNotEqual(
            installation_module._artifact_stat_evidence(after),
            hashed["publication_seal"].stat_evidence,
        )

        with self.assertRaises(BackupError) as failure:
            service._publish_backup(
                reservation, hashed, service._clock() + 120
            )
        self.assertEqual(
            failure.exception.classification,
            "backup_publication_seal_mismatch",
        )
        self.assertTrue(reservation.temporary_path.exists())
        self.assertFalse(reservation.final_path.exists())
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_unproven",
        )
        self.assertTrue(reservation.temporary_path.exists())

    def test_unobserved_exact_wal_replacement_is_preserved(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        wal = Path(str(reservation.temporary_path) + "-wal")
        wal.write_bytes(b"unrelated single-link replacement")
        before = _artifact_snapshot(wal)

        diagnostics: dict[str, object] = {}
        self.assertEqual(
            service._cleanup_backup_temporary(
                reservation, diagnostics=diagnostics
            ),
            "failed_cleanup_unproven",
        )
        self.assertEqual(_artifact_snapshot(wal), before)
        self.assertIn(
            {"artifact_role": "wal", "reason": "ownership_not_observed"},
            diagnostics["failures"],
        )

    def test_observed_wal_exact_path_replacement_is_preserved(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        service._copy_sqlite_backup(source, reservation, service._clock() + 120)
        wal = self._create_observed_sidecar(
            service, reservation, journal_mode="WAL"
        )
        replacement = self.backups / "replacement-wal.bin"
        replacement.write_bytes(b"unrelated replacement at exact wal path")
        if wal.exists():
            wal.unlink()
        os.replace(replacement, wal)
        before = _artifact_snapshot(wal)
        observed = reservation.runtime_state.sidecar_observations["wal"][0]
        self.assertNotEqual(
            int(os.lstat(wal).st_ino),
            observed.stable_filesystem_identity["inode"],
        )

        diagnostics: dict[str, object] = {}
        self.assertEqual(
            service._cleanup_backup_temporary(
                reservation, diagnostics=diagnostics
            ),
            "failed_cleanup_unproven",
        )
        self.assertEqual(_artifact_snapshot(wal), before)
        self.assertIn(
            {"artifact_role": "wal", "reason": "owned_identity_mismatch"},
            diagnostics["failures"],
        )

    def test_observed_journal_in_place_replacement_is_preserved(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        service._copy_sqlite_backup(source, reservation, service._clock() + 120)
        journal = self._create_observed_sidecar(
            service, reservation, journal_mode="PERSIST"
        )
        sealed = reservation.runtime_state.sidecar_observations["journal"][-1]
        before = os.lstat(journal)
        replacement = b"unrelated same-inode replacement" * 19
        with journal.open("wb") as handle:
            handle.write(replacement)
            handle.flush()
            os.fsync(handle.fileno())
        after = os.lstat(journal)
        replacement_evidence = installation_module._artifact_stat_evidence(after)
        self.assertEqual(
            installation_module._stable_artifact_filesystem_identity(after),
            sealed.stable_filesystem_identity,
        )
        self.assertNotEqual(
            installation_module._artifact_stat_evidence(after),
            sealed.stat_evidence,
        )
        self.assertEqual(before.st_ino, after.st_ino)
        self.assertNotEqual(before.st_size, after.st_size)

        diagnostics: dict[str, object] = {}
        self.assertEqual(
            service._cleanup_backup_temporary(
                reservation, diagnostics=diagnostics
            ),
            "failed_cleanup_unproven",
        )
        self.assertTrue(journal.exists())
        self.assertTrue(
            backup_module._artifact_evidence_matches(
                replacement_evidence,
                installation_module._artifact_stat_evidence(os.lstat(journal)),
            )
        )
        self.assertEqual(journal.read_bytes(), replacement)
        self.assertIn(
            {"artifact_role": "journal", "reason": "owned_identity_mismatch"},
            diagnostics["failures"],
        )

    def test_same_size_in_place_replacement_changes_complete_seal(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        service._copy_sqlite_backup(source, reservation, service._clock() + 120)
        journal = self._create_observed_sidecar(
            service, reservation, journal_mode="PERSIST"
        )
        sealed = reservation.runtime_state.sidecar_observations["journal"][-1]
        original_size = journal.stat().st_size
        replacement = b"R" * original_size
        with journal.open("r+b") as handle:
            handle.seek(0)
            handle.write(replacement)
            handle.truncate(original_size)
            handle.flush()
            os.fsync(handle.fileno())
        changed = os.lstat(journal)
        if (
            installation_module._artifact_stat_evidence(changed)
            == sealed.stat_evidence
        ):
            os.utime(
                journal,
                ns=(changed.st_atime_ns, changed.st_mtime_ns + 2_000_000_000),
            )
            changed = os.lstat(journal)
        self.assertEqual(changed.st_size, original_size)
        self.assertEqual(
            installation_module._stable_artifact_filesystem_identity(changed),
            sealed.stable_filesystem_identity,
        )
        self.assertNotEqual(
            installation_module._artifact_stat_evidence(changed),
            sealed.stat_evidence,
        )
        replacement_evidence = installation_module._artifact_stat_evidence(
            changed
        )
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_unproven",
        )
        self.assertTrue(journal.exists())
        self.assertTrue(
            backup_module._artifact_evidence_matches(
                replacement_evidence,
                installation_module._artifact_stat_evidence(os.lstat(journal)),
            )
        )
        self.assertEqual(journal.read_bytes(), replacement)

    def test_complete_sidecar_seal_includes_available_atime(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        service._copy_sqlite_backup(source, reservation, service._clock() + 120)
        journal = self._create_observed_sidecar(
            service, reservation, journal_mode="PERSIST"
        )
        sealed = reservation.runtime_state.sidecar_observations["journal"][-1]
        current = os.lstat(journal)
        self.assertIn("atime_ns", sealed.stat_evidence)
        self.assertIsInstance(sealed.stat_evidence["atime_ns"], int)
        # SQLite and the observer can read the sidecar after its seal is
        # captured. Last-access time is diagnostic, not a cleanup identity.
        self.assertTrue(
            backup_module._artifact_evidence_matches(
                sealed.stat_evidence,
                installation_module._artifact_stat_evidence(current),
            )
        )
        os.utime(
            journal,
            ns=(current.st_atime_ns + 2_000_000_000, current.st_mtime_ns),
        )
        changed = installation_module._artifact_stat_evidence(os.lstat(journal))
        self.assertNotEqual(changed["atime_ns"], sealed.stat_evidence["atime_ns"])
        self.assertTrue(
            backup_module._artifact_evidence_matches(sealed.stat_evidence, changed)
        )
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_proven",
        )

    def test_same_observed_journal_is_removed_after_connection_retirement(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        service._copy_sqlite_backup(source, reservation, service._clock() + 120)
        journal = self._create_observed_sidecar(
            service, reservation, journal_mode="PERSIST"
        )
        self.assertTrue(journal.exists())
        self.assertEqual(
            reservation.runtime_state.connection_retirement_failures, 0
        )
        self.assertEqual(
            reservation.runtime_state.sidecar_observation_failures, 0
        )

        diagnostics: dict[str, object] = {}
        self.assertEqual(
            service._cleanup_backup_temporary(
                reservation, diagnostics=diagnostics
            ),
            "failed_cleanup_proven",
        )
        self.assertFalse(journal.exists())
        self.assertIn("journal", diagnostics["removed_roles"])

    def test_observed_sidecar_disappearance_is_safe_absence(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        service._copy_sqlite_backup(source, reservation, service._clock() + 120)
        journal = self._create_observed_sidecar(
            service, reservation, journal_mode="PERSIST"
        )
        journal.unlink()
        neighbor = self.backups / "disappearance-neighbor.txt"
        neighbor.write_bytes(b"preserved neighbor")
        before = _artifact_snapshot(neighbor)
        complete_before = installation_module._artifact_stat_evidence(
            os.lstat(neighbor)
        )

        diagnostics: dict[str, object] = {}
        self.assertEqual(
            service._cleanup_backup_temporary(
                reservation, diagnostics=diagnostics
            ),
            "failed_cleanup_proven",
        )
        self.assertIn("journal", diagnostics["proven_absent_roles"])
        self.assertEqual(
            installation_module._artifact_stat_evidence(os.lstat(neighbor)),
            complete_before,
        )
        self.assertEqual(_artifact_snapshot(neighbor), before)

    def test_real_backup_parent_replacement_prevents_every_unlink(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        original_parent = self.backups
        moved_parent = Path(str(original_parent) + "-moved")
        try:
            os.replace(original_parent, moved_parent)
        except OSError as exc:
            self.skipTest(f"directory replacement unavailable: {exc}")
        try:
            original_parent.mkdir()
            replacement_database = original_parent / reservation.temporary_path.name
            replacement_wal = Path(str(replacement_database) + "-wal")
            replacement_database.write_bytes(b"unrelated database replacement")
            replacement_wal.write_bytes(b"unrelated wal replacement")
            before = {
                path: _artifact_snapshot(path)
                for path in (replacement_database, replacement_wal)
            }

            self.assertEqual(
                service._cleanup_backup_temporary(reservation),
                "failed_cleanup_unproven",
            )
            for path, snapshot in before.items():
                self.assertEqual(_artifact_snapshot(path), snapshot)
        finally:
            shutil.rmtree(original_parent, ignore_errors=True)
            os.replace(moved_parent, original_parent)

    def test_cleanup_ambiguities_fail_closed_without_touching_owned_or_adjacent_files(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)

        def reserve_with_neighbor():
            reservation = service._reserve_backup_destination(source, self.backups)
            neighbor = self.backups / f"neighbor-{reservation.artifact_nonce}.txt"
            neighbor.write_bytes(b"neighbor")
            return reservation, neighbor

        for label, mutate in (
            (
                "containment",
                lambda reservation: replace(
                    reservation,
                    owned_temporary_artifacts=(
                        replace(
                            reservation.owned_temporary_artifacts[0],
                            path=reservation.parent.parent / reservation.temporary_path.name,
                        ),
                        *reservation.owned_temporary_artifacts[1:],
                    ),
                ),
            ),
            (
                "canonical_identity",
                lambda reservation: replace(
                    reservation,
                    temporary_canonical_path_key="different-canonical-key",
                ),
            ),
            (
                "parent_identity",
                lambda reservation: replace(
                    reservation,
                    parent_identity={**reservation.parent_identity, "inode": -1},
                ),
            ),
        ):
            with self.subTest(label=label):
                reservation, neighbor = reserve_with_neighbor()
                changed = mutate(reservation)
                self.assertEqual(
                    service._cleanup_backup_temporary(changed),
                    "failed_cleanup_unproven",
                )
                self.assertTrue(reservation.temporary_path.is_file())
                self.assertEqual(neighbor.read_bytes(), b"neighbor")
                self.assertEqual(
                    service._cleanup_backup_temporary(reservation),
                    "failed_cleanup_proven",
                )
                neighbor.unlink()

        reservation, neighbor = reserve_with_neighbor()
        reservation.temporary_path.unlink()
        reservation.temporary_path.write_bytes(b"replacement")
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_unproven",
        )
        self.assertEqual(reservation.temporary_path.read_bytes(), b"replacement")
        self.assertEqual(neighbor.read_bytes(), b"neighbor")
        reservation.temporary_path.unlink()
        neighbor.unlink()

        reservation, neighbor = reserve_with_neighbor()
        wal = Path(str(reservation.temporary_path) + "-wal")
        try:
            os.link(neighbor, wal)
        except OSError as exc:
            service._cleanup_backup_temporary(reservation)
            neighbor.unlink(missing_ok=True)
            self.skipTest(f"hard-link ambiguity unavailable: {exc}")
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_unproven",
        )
        self.assertEqual(wal.read_bytes(), b"neighbor")
        self.assertEqual(neighbor.read_bytes(), b"neighbor")
        wal.unlink()
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_proven",
        )
        neighbor.unlink()

    def test_reparse_temporary_sidecar_fails_closed_when_supported(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        neighbor = self.backups / "reparse-target.txt"
        neighbor.write_bytes(b"neighbor")
        wal = Path(str(reservation.temporary_path) + "-wal")
        try:
            os.symlink(neighbor, wal)
        except OSError as exc:
            wal.write_bytes(b"simulated-reparse")
            original_islink = os.path.islink
            with patch(
                "library_manager.asset_identity_schema_installation.os.path.islink",
                side_effect=lambda path: Path(path) == wal or original_islink(path),
            ):
                self.assertEqual(
                    service._cleanup_backup_temporary(reservation),
                    "failed_cleanup_unproven",
                    str(exc),
                )
            self.assertEqual(wal.read_bytes(), b"simulated-reparse")
        else:
            self.assertEqual(
                service._cleanup_backup_temporary(reservation),
                "failed_cleanup_unproven",
            )
            self.assertTrue(wal.is_symlink())
        self.assertEqual(neighbor.read_bytes(), b"neighbor")
        wal.unlink()
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_proven",
        )

    def test_backup_connections_clear_handlers_and_close_before_failure_cleanup(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        reservation = service._reserve_backup_destination(self.path, self.backups)
        events: list[tuple[str, str]] = []

        class ObservedConnection:
            def __init__(self, label: str, *, fail_backup: bool = False):
                self.label = label
                self.fail_backup = fail_backup

            def backup(self, *_args, **_kwargs):
                events.append((self.label, "backup"))
                if self.fail_backup:
                    raise sqlite3.OperationalError("synthetic copy failure")

            def set_progress_handler(self, *_args):
                events.append((self.label, "progress_removed"))

            def set_trace_callback(self, *_args):
                events.append((self.label, "trace_removed"))

            def close(self):
                events.append((self.label, "closed"))

        source_connection = ObservedConnection("source", fail_backup=True)
        destination_connection = ObservedConnection("destination")
        with patch.object(
            service._verified_backup,
            "_backup_connection",
            side_effect=(source_connection, destination_connection),
        ):
            with self.assertRaisesRegex(sqlite3.OperationalError, "synthetic copy failure"):
                service._copy_sqlite_backup(
                    self.path, reservation, service._clock() + 120
                )

        for label in ("destination", "source"):
            ordered = [event for observed, event in events if observed == label]
            self.assertEqual(
                ordered[-3:],
                ["progress_removed", "trace_removed", "closed"],
            )
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_proven",
        )

        unclosed = service._reserve_backup_destination(self.path, self.backups)

        class CloseFailure(ObservedConnection):
            def close(self):
                events.append((self.label, "close_failed"))
                raise OSError("synthetic close failure")

        with patch.object(
            service._verified_backup,
            "_backup_connection",
            side_effect=(
                ObservedConnection("source-primary", fail_backup=True),
                CloseFailure("destination-unclosed"),
            ),
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "synthetic copy failure"
            ):
                service._copy_sqlite_backup(
                    self.path, unclosed, service._clock() + 120
                )
        diagnostics: dict[str, object] = {}
        self.assertEqual(
            service._cleanup_backup_temporary(
                unclosed, diagnostics=diagnostics
            ),
            "failed_cleanup_unproven",
        )
        self.assertEqual(
            diagnostics["failures"],
            [
                {
                    "artifact_role": "reservation",
                    "reason": "connection_retirement_unproven",
                }
            ],
        )
        self.assertTrue(unclosed.temporary_path.exists())

    def test_callback_or_observation_retirement_failure_prevents_every_unlink(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        events: list[str] = []

        class CallbackFailure:
            def set_progress_handler(self, *_args):
                events.append("progress_removal_failed")
                raise OSError("synthetic callback removal failure")

            def set_trace_callback(self, *_args):
                events.append("trace_removed")

            def close(self):
                events.append("closed")

        callback_reservation = service._reserve_backup_destination(
            self.path, self.backups
        )
        callback_wal = Path(str(callback_reservation.temporary_path) + "-wal")
        callback_wal.write_bytes(b"observed before callback failure")
        callback_before = {
            path: _artifact_snapshot(path)
            for path in (callback_reservation.temporary_path, callback_wal)
        }
        service._close_backup_connection(
            CallbackFailure(),
            callback_reservation,
            observe_temporary_sidecars=True,
        )
        self.assertEqual(
            events,
            ["progress_removal_failed", "trace_removed", "closed"],
        )
        self.assertEqual(
            callback_reservation.runtime_state.connection_retirement_failures,
            1,
        )
        self.assertEqual(
            service._cleanup_backup_temporary(callback_reservation),
            "failed_cleanup_unproven",
        )
        for path, snapshot in callback_before.items():
            self.assertEqual(_artifact_snapshot(path), snapshot)

        observation_reservation = service._reserve_backup_destination(
            self.path, self.backups
        )
        observation_wal = Path(
            str(observation_reservation.temporary_path) + "-wal"
        )
        observation_wal.write_bytes(b"observation failure")
        observation_before = {
            path: _artifact_snapshot(path)
            for path in (observation_reservation.temporary_path, observation_wal)
        }
        class ClosedCleanly:
            def set_progress_handler(self, *_args):
                return None

            def set_trace_callback(self, *_args):
                return None

            def close(self):
                events.append("observation_connection_closed")

        observed_connection = ClosedCleanly()
        with patch.object(
            service._verified_backup,
            "_observe_owned_temporary_sidecars",
            side_effect=OSError("synthetic identity capture failure"),
        ):
            service._close_backup_connection(
                observed_connection,
                observation_reservation,
                observe_temporary_sidecars=True,
            )
        self.assertGreater(
            observation_reservation.runtime_state.sidecar_observation_failures,
            0,
        )
        self.assertIn("observation_connection_closed", events)
        self.assertEqual(
            service._cleanup_backup_temporary(observation_reservation),
            "failed_cleanup_unproven",
        )
        for path, snapshot in observation_before.items():
            self.assertEqual(_artifact_snapshot(path), snapshot)

    def test_real_tracked_cursor_close_failure_is_attempted_once(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        reservation = service._reserve_backup_destination(self.path, self.backups)
        original_connect = sqlite3.connect
        cursor_close_calls: list[int] = []
        connection_close_calls: list[str] = []

        class CursorCloseFailure(sqlite3.Cursor):
            def close(self):
                cursor_close_calls.append(id(self))
                raise OSError("synthetic cursor close failure")

        class TrackedConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                cursor = self.cursor(factory=CursorCloseFailure)
                return cursor.execute(sql, parameters)

            def close(self):
                connection_close_calls.append("attempted")
                return super().close()

        def guarded_connect(*args, **kwargs):
            kwargs["factory"] = TrackedConnection
            return original_connect(*args, **kwargs)

        with patch.object(
            installation_module.sqlite3,
            "connect",
            side_effect=guarded_connect,
        ):
            connection = service._backup_connection(
                self.path,
                "ro",
                service._clock() + 120,
                "cursor_close_test",
                reservation=reservation,
            )
        service._close_backup_connection(connection, reservation)

        state = reservation.runtime_state
        self.assertEqual(len(cursor_close_calls), 1)
        self.assertEqual(connection_close_calls, ["attempted"])
        self.assertEqual(state.backup_cursors_opened, 1)
        self.assertEqual(state.backup_cursors_retired, 0)
        self.assertEqual(len(state.active_backup_cursors), 1)
        self.assertEqual(state.cursor_close_failures, 1)
        self.assertEqual(state.backup_connections_opened, 1)
        self.assertEqual(state.backup_connections_retired, 1)
        self.assertFalse(service._backup_retirement_is_proven(reservation))
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_unproven",
        )
        self.assertTrue(reservation.temporary_path.exists())

    def test_multiple_cursor_closes_callbacks_and_connection_are_independent(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        reservation = service._reserve_backup_destination(self.path, self.backups)
        original_connect = sqlite3.connect
        cursor_count = 0
        events: list[str] = []

        class ObservedCursor(sqlite3.Cursor):
            fail_close = False

            def close(self):
                events.append(
                    "cursor_close_failed" if self.fail_close else "cursor_closed"
                )
                if self.fail_close:
                    raise OSError("synthetic cursor close failure")
                return super().close()

        class ObservedConnection(sqlite3.Connection):
            def cursor(self, *args, **kwargs):
                nonlocal cursor_count
                kwargs["factory"] = ObservedCursor
                cursor = super().cursor(*args, **kwargs)
                cursor.fail_close = cursor_count == 0
                cursor_count += 1
                return cursor

            def execute(self, sql, parameters=()):
                return self.cursor().execute(sql, parameters)

            def set_progress_handler(self, callback, every):
                if callback is None:
                    events.append("progress_removed")
                return super().set_progress_handler(callback, every)

            def set_trace_callback(self, callback):
                if callback is None:
                    events.append("trace_removed")
                return super().set_trace_callback(callback)

            def close(self):
                events.append("connection_closed")
                return super().close()

        def guarded_connect(*args, **kwargs):
            kwargs["factory"] = ObservedConnection
            return original_connect(*args, **kwargs)

        with patch.object(
            installation_module.sqlite3,
            "connect",
            side_effect=guarded_connect,
        ):
            connection = service._backup_connection(
                self.path,
                "ro",
                service._clock() + 120,
                "multiple_cursor_close_test",
                reservation=reservation,
            )
        connection.execute("SELECT 1").fetchone()
        connection.cursor()
        service._close_backup_connection(connection, reservation)

        state = reservation.runtime_state
        self.assertEqual(cursor_count, 3)
        self.assertEqual(events.count("cursor_close_failed"), 1)
        self.assertEqual(events.count("cursor_closed"), 2)
        self.assertIn("progress_removed", events)
        self.assertIn("trace_removed", events)
        self.assertEqual(events[-1], "connection_closed")
        self.assertEqual(state.backup_cursors_opened, 3)
        self.assertEqual(state.backup_cursors_retired, 2)
        self.assertEqual(len(state.active_backup_cursors), 1)
        self.assertEqual(state.cursor_close_failures, 1)
        self.assertEqual(state.backup_connections_retired, 1)
        self.assertFalse(service._backup_retirement_is_proven(reservation))

    def test_controlled_writer_identity_capture_cursors_are_tracked(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        reservation = service._reserve_backup_destination(self.path, self.backups)
        connection = service._backup_connection(
            self.path,
            "ro",
            service._clock() + 120,
            "controlled_writer_cursor_test",
            reservation=reservation,
        )
        opened_before_capture = reservation.runtime_state.backup_cursors_opened
        try:
            identity = (
                installation_module.capture_registration_database_identity_connection(
                    self.path,
                    connection,
                    deadline=service._clock() + 120,
                    clock=service._clock,
                    connection_progress_handler_managed=True,
                )
            )
            self.assertEqual(identity["regular_file"], True)
            self.assertGreater(
                reservation.runtime_state.backup_cursors_opened,
                opened_before_capture,
            )
        finally:
            service._close_backup_connection(connection, reservation)

        state = reservation.runtime_state
        self.assertGreater(state.backup_cursors_opened, 1)
        self.assertEqual(state.backup_cursors_opened, state.backup_cursors_retired)
        self.assertEqual(len(state.active_backup_cursors), 0)
        self.assertEqual(state.cursor_close_failures, 0)
        self.assertTrue(service._backup_retirement_is_proven(reservation))
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_proven",
        )

    def test_successful_backup_retires_every_tracked_cursor(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        descriptor, source, _target, facts = self._private_backup_inputs(service)
        original_reserve = service._reserve_backup_destination
        reservations = []

        def observed_reserve(*args, **kwargs):
            reservation = original_reserve(*args, **kwargs)
            reservations.append(reservation)
            return reservation

        with patch.object(
            service._verified_backup,
            "_reserve_backup_destination",
            side_effect=observed_reserve,
        ):
            published = service._create_verified_backup(
                source,
                descriptor,
                facts,
                deadline=service._clock() + 120,
            )

        self.assertEqual(published["backup_state"], "published_verified")
        self.assertTrue(published["connection_retirement_proven"])
        self.assertEqual(len(reservations), 1)
        state = reservations[0].runtime_state
        self.assertGreater(state.backup_cursors_opened, 0)
        self.assertEqual(state.backup_cursors_opened, state.backup_cursors_retired)
        self.assertEqual(len(state.active_backup_cursors), 0)
        self.assertEqual(state.cursor_close_failures, 0)
        self.assertTrue(service._backup_retirement_is_proven(reservations[0]))

    def test_cursor_close_failure_gates_complete_success_path(self) -> None:
        cursor_close_calls: list[int] = []

        class CursorCloseFailure(sqlite3.Cursor):
            def close(self):
                cursor_close_calls.append(id(self))
                raise OSError("synthetic cursor close failure")

        class CursorFailureConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                cursor = self.cursor(factory=CursorCloseFailure)
                return cursor.execute(sql, parameters)

        result = self._apply_with_copy_connection_factory(
            CursorFailureConnection
        )
        self.assertEqual(len(cursor_close_calls), 2)
        self.assertEqual(
            result["backup"]["cursor_close_failure_count"], 2
        )
        self.assertEqual(
            result["backup"]["active_backup_cursor_count"], 2
        )
        self.assertEqual(
            result["backup"]["temporary_cleanup"]["removed_count"], 0
        )

    def test_cursor_retirement_failure_does_not_replace_primary_copy_error(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        reservation = service._reserve_backup_destination(self.path, self.backups)
        original_connect = sqlite3.connect
        cursor_close_calls: list[int] = []

        class CursorCloseFailure(sqlite3.Cursor):
            def close(self):
                cursor_close_calls.append(id(self))
                raise OSError("synthetic cursor close failure")

        class PrimaryCopyFailureConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                cursor = self.cursor(factory=CursorCloseFailure)
                return cursor.execute(sql, parameters)

            def backup(self, *_args, **_kwargs):
                raise sqlite3.OperationalError("primary copy failure")

        def guarded_connect(*args, **kwargs):
            kwargs["factory"] = PrimaryCopyFailureConnection
            return original_connect(*args, **kwargs)

        with patch.object(
            installation_module.sqlite3,
            "connect",
            side_effect=guarded_connect,
        ), self.assertRaisesRegex(
            sqlite3.OperationalError, "primary copy failure"
        ):
            service._copy_sqlite_backup(
                self.path,
                reservation,
                service._clock() + 120,
            )

        self.assertEqual(len(cursor_close_calls), 2)
        self.assertEqual(reservation.runtime_state.cursor_close_failures, 2)
        self.assertFalse(service._backup_retirement_is_proven(reservation))
        self.assertEqual(
            service._cleanup_backup_temporary(reservation),
            "failed_cleanup_unproven",
        )
        self.assertTrue(reservation.temporary_path.exists())

    def test_two_real_progress_removal_failures_gate_complete_success_path(self) -> None:
        removal_failures: list[str] = []

        class RemovalFailureConnection(sqlite3.Connection):
            def set_progress_handler(self, callback, every):
                if callback is None:
                    removal_failures.append("raised")
                    raise OSError("synthetic progress removal failure")
                return super().set_progress_handler(callback, every)

        result = self._apply_with_copy_connection_factory(
            RemovalFailureConnection
        )
        self.assertEqual(len(removal_failures), 2)
        cleanup = result["backup"]["temporary_cleanup"]
        self.assertEqual(cleanup["removed_count"], 0)
        self.assertEqual(cleanup["proven_absent_count"], 0)

    def test_real_connection_close_failures_gate_complete_success_path(self) -> None:
        close_failures: list[str] = []

        class CloseFailureConnection(sqlite3.Connection):
            def close(self):
                super().close()
                close_failures.append("raised")
                raise OSError("synthetic connection close failure")

        result = self._apply_with_copy_connection_factory(CloseFailureConnection)
        self.assertEqual(len(close_failures), 2)
        self.assertEqual(
            result["backup"]["temporary_cleanup"]["removed_count"], 0
        )

    def test_final_observation_failure_gates_complete_success_path(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        original_unlink = Path.unlink

        def observed_unlink(path, *args, **kwargs):
            return original_unlink(path, *args, **kwargs)

        request = SchemaInstallationRequest(
            self.path,
            self.backups,
            False,
            None,
            None,
            "observation-gate-operation",
            "observation-gate-operator",
            "prove observation gates the success path",
        )
        preview = service.preview(request)
        with patch.object(
            service._verified_backup,
            "_observe_owned_temporary_sidecars",
            side_effect=OSError("synthetic final observation failure"),
        ), patch.object(service._verified_backup, "_hash_and_fsync_backup") as hashing, patch.object(
            service._verified_backup, "_stream_hash_and_seal_temporary_database"
        ) as sealing, patch.object(
            service._verified_backup, "_fsync_backup_directory"
        ) as fsync_directory, patch.object(
            service._verified_backup, "_publish_backup"
        ) as publication, patch.object(
            service, "_open_writer_connection"
        ) as writer, patch.object(
            service, "_begin_writer_transaction"
        ) as transaction_start, patch.object(
            installation_module, "install_asset_identity_schema_in_transaction"
        ) as ddl, patch.object(
            Path, "unlink", autospec=True, side_effect=observed_unlink
        ) as unlink:
            result = service.apply(
                SchemaInstallationRequest(
                    self.path,
                    self.backups,
                    True,
                    preview["preview_digest"],
                    SCHEMA_INSTALL_ACKNOWLEDGEMENT,
                    "observation-gate-operation",
                    "observation-gate-operator",
                    "prove observation gates the success path",
                )
            )
        hashing.assert_not_called()
        sealing.assert_not_called()
        fsync_directory.assert_not_called()
        publication.assert_not_called()
        unlink.assert_not_called()
        writer.assert_not_called()
        transaction_start.assert_not_called()
        ddl.assert_not_called()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["failure_classification"],
            "backup_connection_retirement_unproven",
        )
        self.assertEqual(result["recovery_status"], "failed_cleanup_unproven")
        self.assertFalse(result["backup_verified"])
        self.assertTrue(
            any(
                path.name.startswith(".asset_identity_v1_")
                for path in self.backups.iterdir()
            )
        )

    def test_forced_sidecar_cleanup_failure_preserves_primary_failure_and_redacts_public_result(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        request = SchemaInstallationRequest(
            self.path,
            self.backups,
            False,
            None,
            None,
            "cleanup-operation",
            "cleanup-operator",
            "prove cleanup failure precedence",
        )
        preview = service.preview(request)
        def fail_after_temporary_created(reservation, *_args, **_kwargs):
            raise BackupError(
                "backup_deadline_exceeded",
                "logical_verification",
                recovery_status="failed_cleanup_proven",
            )

        original_delete = service._verified_backup._delete_owned_artifact

        def fail_temporary_unlink(path: Path, expected_identity, expected_evidence):
            if path.name.endswith(".tmp"):
                return False
            return original_delete(path, expected_identity, expected_evidence)

        with patch.object(
            service, "_verify_backup", side_effect=fail_after_temporary_created
        ), patch.object(
            service._verified_backup,
            "_delete_owned_artifact",
            side_effect=fail_temporary_unlink,
        ), patch.object(
            service, "_open_writer_connection"
        ) as writer, patch.object(
            installation_module, "install_asset_identity_schema_in_transaction"
        ) as schema_ddl:
            result = service.apply(
                SchemaInstallationRequest(
                    self.path,
                    self.backups,
                    True,
                    preview["preview_digest"],
                    SCHEMA_INSTALL_ACKNOWLEDGEMENT,
                    "cleanup-operation",
                    "cleanup-operator",
                    "prove cleanup failure precedence",
                )
            )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["failure_classification"], "backup_deadline_exceeded")
        self.assertEqual(result["recovery_status"], "failed_cleanup_unproven")
        self.assertFalse(result["database_written"])
        self.assertFalse(result["schema_installed"])
        self.assertEqual(
            result["backup"]["temporary_cleanup"]["failures"],
            [
                {
                    "artifact_role": "database",
                    "reason": "identity_bound_remove_unavailable",
                }
            ],
        )
        writer.assert_not_called()
        schema_ddl.assert_not_called()
        self._assert_public_output_redacted(
            result,
            str(self.path),
            str(self.backups),
            "cleanup-operation",
            "cleanup-operator",
            "prove cleanup failure precedence",
        )
        rendered = json.dumps(result, sort_keys=True)
        self.assertNotIn(".asset_identity_v1_", rendered)
        self.assertNotIn(str(self.backups), rendered)

    def test_publication_never_overwrites_competitor_and_cleanup_state_is_precise(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        _descriptor, source, _target, _facts = self._private_backup_inputs(service)
        reservation = service._reserve_backup_destination(source, self.backups)
        reservation.final_path.write_bytes(b"competitor")
        with self.assertRaises(BackupError) as collision:
            service._publish_backup(
                reservation,
                {
                    "sha256": "0" * 64,
                    "size_bytes": 0,
                    "logical_verification": {},
                    "directory_fsync": "unsupported",
                },
                service._clock() + 120,
            )
        self.assertEqual(collision.exception.classification, "backup_destination_collision")
        self.assertEqual(reservation.final_path.read_bytes(), b"competitor")
        self.assertEqual(service._cleanup_backup_temporary(reservation), "failed_cleanup_proven")
        reservation.final_path.unlink()

        with patch.object(service._verified_backup, "_copy_sqlite_backup", side_effect=RuntimeError("primary copy failure")), patch.object(service._verified_backup, "_cleanup_backup_temporary", return_value="failed_cleanup_unproven"):
            with self.assertRaises(BackupError) as failure:
                service._create_verified_backup(source, _descriptor, _facts, deadline=service._clock() + 120)
        self.assertEqual(failure.exception.classification, "backup_failed")
        self.assertEqual(failure.exception.recovery_status, "failed_cleanup_unproven")
        # The operation created no final artifact and did not claim one.
        self.assertFalse(any(path.suffix == ".sqlite" for path in self.backups.iterdir()))

    def _apply_with_publication_boundary_failure(self, failure_patch):
        service = AssetIdentitySchemaInstaller(self.config)
        request = SchemaInstallationRequest(
            self.path,
            self.backups,
            False,
            None,
            None,
            "publication-boundary-operation",
            "publication-boundary-operator",
            "prove durable publication translation",
        )
        preview = service.preview(request)
        with failure_patch(service):
            result = service.apply(
                SchemaInstallationRequest(
                    self.path,
                    self.backups,
                    True,
                    preview["preview_digest"],
                    SCHEMA_INSTALL_ACKNOWLEDGEMENT,
                    "publication-boundary-operation",
                    "publication-boundary-operator",
                    "prove durable publication translation",
                )
            )
        return result

    def test_publication_failure_after_link_preserves_translated_durable_state(self) -> None:
        def patch_fsync(_service):
            calls = 0

            def fail_after_link(parent):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("post-link directory fsync failure")
                return "unsupported"

            return patch.object(
                _service._verified_backup,
                "_fsync_backup_directory",
                side_effect=fail_after_link,
            )

        result = self._apply_with_publication_boundary_failure(patch_fsync)
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(result["backup_created"])
        self.assertFalse(result["backup_verified"])
        self.assertEqual(
            result["backup"]["durable_backup_state"], "published"
        )
        self.assertEqual(
            result["backup"]["name"], result["backup"]["published_name"]
        )
        self.assertTrue(
            (self.backups / result["backup"]["name"]).is_file()
        )

    def test_raw_postpublication_verification_failure_is_not_publication_failure(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        descriptor, source, _target, facts = self._private_backup_inputs(service)
        with patch.object(
            service._verified_backup,
            "_verify_published_backup",
            side_effect=OSError("synthetic post-publication reopen failure"),
        ):
            with self.assertRaises(BackupError) as raised:
                service._create_verified_backup(
                    source,
                    descriptor,
                    facts,
                    deadline=service._clock() + 120,
                )

        self.assertEqual(
            raised.exception.classification,
            "backup_postpublication_verification_failed",
        )
        self.assertNotEqual(
            raised.exception.classification,
            "backup_publication_failed",
        )
        self.assertEqual(raised.exception.state, "published_verified")
        self.assertEqual(raised.exception.recovery_status, "published_backup_retained")
        self.assertEqual(raised.exception.evidence["durable_backup_state"], "published")
        self.assertEqual(raised.exception.evidence["cleanup_state"], "complete")
        self.assertEqual(
            raised.exception.evidence["temporary_cleanup"]["status"],
            "complete",
        )
        published_name = raised.exception.evidence["published_name"]
        self.assertTrue((self.backups / published_name).is_file())
        with closing(sqlite3.connect(self.path)) as check:
            self.assertEqual(
                check.execute(
                    "SELECT COUNT(*) FROM sqlite_schema WHERE name='asset_identities'"
                ).fetchone()[0],
                0,
            )

    def test_post_link_filesystem_evidence_failure_preserves_translated_state(self) -> None:
        linked = False
        failed_once = False
        final_path: Path | None = None
        original_link = backup_module.os.link
        original_lstat = backup_module.os.lstat

        def link(source, destination, *args, **kwargs):
            nonlocal linked, final_path
            result = original_link(source, destination, *args, **kwargs)
            linked = True
            final_path = Path(destination)
            return result

        def lstat(path, *args, **kwargs):
            nonlocal failed_once
            if linked and not failed_once and final_path == Path(path):
                failed_once = True
                raise OSError("post-link evidence failure")
            return original_lstat(path, *args, **kwargs)

        def patch_evidence(_service):
            return patch.object(backup_module.os, "link", side_effect=link), patch.object(
                backup_module.os, "lstat", side_effect=lstat
            )

        class _TwoPatches:
            def __enter__(self):
                self.patches = patch_evidence(None)
                for item in self.patches:
                    item.start()
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                for item in reversed(self.patches):
                    item.stop()
                return False

        result = self._apply_with_publication_boundary_failure(
            lambda _service: _TwoPatches()
        )
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(result["backup_created"])
        self.assertEqual(
            result["backup"]["durable_backup_state"], "published"
        )
        self.assertTrue(
            (self.backups / result["backup"]["published_name"]).is_file()
        )

    def test_same_byte_published_object_substitution_blocks_installation(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        descriptor, source, _target, facts = self._private_backup_inputs(service)
        original_publish = service._verified_backup._publish_backup
        genuine_bytes: bytes | None = None

        def publish_then_substitute(reservation, hash_evidence, deadline):
            nonlocal genuine_bytes
            published = original_publish(reservation, hash_evidence, deadline)
            genuine_bytes = reservation.final_path.read_bytes()
            replacement = self.backups / "same-byte-replacement.sqlite"
            replacement.write_bytes(genuine_bytes)
            os.replace(replacement, reservation.final_path)
            return published

        with patch.object(
            service._verified_backup,
            "_publish_backup",
            side_effect=publish_then_substitute,
        ):
            with self.assertRaises(BackupError) as raised:
                service._create_verified_backup(
                    source,
                    descriptor,
                    facts,
                    deadline=service._clock() + 120,
                )

        self.assertEqual(
            raised.exception.classification,
            "backup_postpublication_verification_failed",
        )
        self.assertEqual(
            raised.exception.evidence["durable_backup_state"], "ambiguous"
        )
        published = next(self.backups.glob("asset_identity_v1_preinstall_*.sqlite"))
        self.assertTrue(published.is_file())
        self.assertEqual(published.read_bytes(), genuine_bytes)

    def test_backup_deadline_covers_asset_destination_classifier(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        descriptor, source, _target, facts = self._private_backup_inputs(service)
        original_classifier = service._verified_backup._destination_classifier

        def slow_classifier(source_path, directory):
            time.sleep(0.05)
            return original_classifier(source_path, directory)

        with patch.object(
            service._verified_backup,
            "_destination_classifier",
            side_effect=slow_classifier,
        ):
            with self.assertRaises(BackupError) as raised:
                service._create_verified_backup(
                    source,
                    descriptor,
                    facts,
                    deadline=time.monotonic() + 0.005,
                )
        self.assertEqual(raised.exception.classification, "backup_deadline_exceeded")
        self.assertFalse(any(self.backups.iterdir()))

    def test_successful_publication_with_temporary_unlink_failure_keeps_name(self) -> None:
        service = AssetIdentitySchemaInstaller(self.config)
        request = SchemaInstallationRequest(
            self.path,
            self.backups,
            False,
            None,
            None,
            "temporary-unlink-operation",
            "temporary-unlink-operator",
            "prove publication survives cleanup failure",
        )
        preview = service.preview(request)
        def fail_temporary_unlink(path: Path, *args, **kwargs):
            if path.name.endswith(".tmp"):
                return False
            return True

        with patch.object(
            service._verified_backup,
            "_delete_owned_artifact",
            side_effect=fail_temporary_unlink,
        ):
            result = service.apply(
                SchemaInstallationRequest(
                    self.path,
                    self.backups,
                    True,
                    preview["preview_digest"],
                    SCHEMA_INSTALL_ACKNOWLEDGEMENT,
                    "temporary-unlink-operation",
                    "temporary-unlink-operator",
                    "prove publication survives cleanup failure",
                )
            )
        self.assertEqual(result["status"], "installed")
        self.assertTrue(result["backup"]["name"])
        self.assertFalse(result["backup_cleanup_complete"])
        self.assertEqual(result["backup_cleanup_state"], "incomplete")
        self.assertFalse(result["backup"]["cleanup_complete"])
        self.assertEqual(result["backup"]["cleanup_state"], "incomplete")
        self.assertEqual(result["backup"]["temporary_cleanup"]["status"], "incomplete")
        self.assertTrue((self.backups / result["backup"]["name"]).is_file())
        self.assertTrue(
            any(path.name.startswith(".asset_identity_v1_") for path in self.backups.iterdir())
        )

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

        with patch.object(service._verified_backup, "_copy_sqlite_backup", side_effect=copy_then_replace), patch.object(service, "_open_writer_connection") as writer:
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

        with patch.object(service._verified_backup, "_backup_connection", side_effect=(LockedConnection(), LockedConnection())):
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
