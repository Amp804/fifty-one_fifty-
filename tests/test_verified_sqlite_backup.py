from __future__ import annotations

from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

from library_manager.db.verified_sqlite_backup import (
    VerifiedSQLiteBackup,
    VerifiedSQLiteBackupError,
    VerifiedSQLiteBackupPolicy,
    _artifact_stat_evidence,
    _object_identity,
)
import library_manager.db.verified_sqlite_backup as backup_module
from library_manager.path_identity import canonical_absolute_path_key


class VerifiedSQLiteBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source_root = tempfile.TemporaryDirectory()
        self.backup_root = tempfile.TemporaryDirectory()
        self.source = Path(self.source_root.name) / "source.sqlite"
        self.backups = Path(self.backup_root.name)
        self.engine = VerifiedSQLiteBackup(
            policy=VerifiedSQLiteBackupPolicy(
                temporary_prefix=".operation_",
                temporary_suffix=".tmp",
                published_prefix="operation_backup_",
                published_suffix=".sqlite",
                cleanup_version="operation-backup-cleanup.v1",
                required_false_classification_fields=("forbidden_overlap",),
            ),
            destination_classifier=self._classify,
            backup_page_batch_size=1,
            hash_chunk_size=128,
        )

    def tearDown(self) -> None:
        self.backup_root.cleanup()
        self.source_root.cleanup()

    def _classify(self, _source: Path, directory: Path) -> dict[str, object]:
        parent = Path(os.path.abspath(directory))
        details = os.lstat(parent)
        return {
            "lexical_absolute_parent": str(parent),
            "canonical_parent_key": canonical_absolute_path_key(parent),
            "resolved_parent": str(parent.resolve(strict=True)),
            "parent_filesystem_identity": _object_identity(details),
            "parent_reparse_free": True,
            "forbidden_overlap": False,
            "allowed": stat.S_ISDIR(details.st_mode),
        }

    def _create_source(self, *, rows: int = 3, journal_mode: str = "delete") -> None:
        with closing(sqlite3.connect(self.source)) as connection:
            connection.execute(f"PRAGMA journal_mode={journal_mode}")
            connection.execute("CREATE TABLE sample(id INTEGER PRIMARY KEY, value TEXT)")
            connection.executemany(
                "INSERT INTO sample(value) VALUES (?)",
                [(f"row-{index}",) for index in range(rows)],
            )
            connection.commit()

    @staticmethod
    def _capture(_path: Path, connection: sqlite3.Connection, _deadline: float):
        return {
            "rows": connection.execute("SELECT count(*) FROM sample").fetchone()[0],
            "schema": connection.execute(
                "SELECT group_concat(sql, ';') FROM sqlite_schema WHERE sql IS NOT NULL"
            ).fetchone()[0],
        }

    @staticmethod
    def _verify(connection: sqlite3.Connection, _deadline: float):
        return {
            "row_count": connection.execute("SELECT count(*) FROM sample").fetchone()[0]
        }

    def _run_backup(self, *, immutable: bool = False) -> dict[str, object]:
        with closing(sqlite3.connect(self.source)) as connection:
            expected = self._capture(self.source, connection, time.monotonic() + 30)
        return self.engine.create_verified_backup(
            self.source,
            self.backups,
            deadline=time.monotonic() + 30,
            expected_source_evidence=expected,
            capture_source_evidence=self._capture,
            logical_verifier=self._verify,
            immutable_verification=immutable,
        )

    def _source_digest(self) -> str:
        return hashlib.sha256(self.source.read_bytes()).hexdigest()

    def test_delete_journal_nonempty_backup_is_verified_and_digest_matches(self) -> None:
        self._create_source(rows=5)
        result = self._run_backup()
        published = self.backups / str(result["name"])
        self.assertTrue(published.is_file())
        self.assertEqual(hashlib.sha256(published.read_bytes()).hexdigest(), result["sha256"])
        self.assertEqual(result["logical_verification"]["row_count"], 5)
        self.assertTrue(result["postpublication_verified"])
        self.assertFalse(any(path.name.startswith(".operation_") for path in self.backups.iterdir()))

    def test_empty_database_backup(self) -> None:
        self._create_source(rows=0)
        result = self._run_backup()
        self.assertEqual(result["logical_verification"]["row_count"], 0)

    def test_wal_visible_rows_are_copied(self) -> None:
        self._create_source(rows=2, journal_mode="wal")
        writer = sqlite3.connect(self.source)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("INSERT INTO sample(value) VALUES ('wal-visible')")
            writer.commit()
            result = self._run_backup(immutable=True)
        finally:
            writer.close()
        self.assertEqual(result["logical_verification"]["row_count"], 3)

    def test_successful_publication_retires_wal_probe_sidecars(self) -> None:
        self._create_source(journal_mode="wal")

        def verify_with_independent_probe(connection, deadline):
            path = Path(connection.execute("PRAGMA database_list").fetchone()[2])
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as probe:
                self.assertEqual(probe.execute("SELECT count(*) FROM sample").fetchone()[0], 3)
            return self._verify(connection, deadline)

        with closing(sqlite3.connect(self.source)) as keeper:
            keeper.execute("SELECT count(*) FROM sample").fetchone()
            expected = self._capture(self.source, keeper, time.monotonic() + 30)
            result = self.engine.create_verified_backup(
                self.source, self.backups, deadline=time.monotonic() + 30,
                expected_source_evidence=expected, capture_source_evidence=self._capture,
                logical_verifier=verify_with_independent_probe, immutable_verification=True,
            )
        self.assertTrue(result["cleanup_complete"])
        self.assertTrue(result["postpublication_verified"])
        cleanup = result["temporary_cleanup"]
        self.assertEqual(cleanup["candidate_count"], 4)
        self.assertEqual(
            set(cleanup["removed_roles"]) | set(cleanup["proven_absent_roles"]),
            {"database", "wal", "shm", "journal"},
        )
        self.assertEqual([path.name for path in self.backups.iterdir()], [result["name"]])

    def test_successful_publication_reports_unobserved_sidecar(self) -> None:
        self._create_source()
        original_publish = self.engine._publish_backup
        sidecar = None

        def publish_with_unobserved_sidecar(reservation, *args):
            nonlocal sidecar
            sidecar = Path(str(reservation.temporary_path) + "-journal")
            sidecar.write_bytes(b"unobserved")
            return original_publish(reservation, *args)

        with patch.object(self.engine, "_publish_backup", side_effect=publish_with_unobserved_sidecar):
            result = self._run_backup()
        self.assertTrue(result["postpublication_verified"])
        self.assertFalse(result["cleanup_complete"])
        self.assertIn(
            {"artifact_role": "journal", "reason": "ownership_not_observed"},
            result["temporary_cleanup"]["failures"],
        )
        self.assertIsNotNone(sidecar)
        self.assertEqual(sidecar.read_bytes(), b"unobserved")
        self.assertTrue((self.backups / result["name"]).is_file())

    def test_validation_has_no_backup_side_effects(self) -> None:
        self._create_source()
        source_before = self._source_digest()
        classification = self.engine.validate_destination(self.source, self.backups)
        self.assertTrue(classification["allowed"])
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertEqual(self._source_digest(), source_before)

    def test_publication_never_overwrites_existing_destination(self) -> None:
        self._create_source()
        nonce = "1" * 32
        competitor = self.backups / f"operation_backup_{nonce}.sqlite"
        competitor.write_bytes(b"competitor")
        with patch("library_manager.db.verified_sqlite_backup.secrets.token_hex", return_value=nonce):
            with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                self.engine._reserve_backup_destination(self.source, self.backups)
        self.assertEqual(raised.exception.classification, "backup_name_reservation_exhausted")
        self.assertEqual(competitor.read_bytes(), b"competitor")

    def test_preexisting_exact_sidecar_blocks_nonce_and_is_preserved(self) -> None:
        self._create_source()
        nonce = "2" * 32
        sidecar = self.backups / f".operation_{nonce}.tmp-wal"
        sidecar.write_bytes(b"competitor-sidecar")
        with patch(
            "library_manager.db.verified_sqlite_backup.secrets.token_hex",
            return_value=nonce,
        ):
            with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                self.engine._reserve_backup_destination(self.source, self.backups)
        self.assertEqual(
            raised.exception.classification, "backup_name_reservation_exhausted"
        )
        self.assertEqual(sidecar.read_bytes(), b"competitor-sidecar")

    def test_preflight_rejection_is_side_effect_free(self) -> None:
        self._create_source()
        rejected = VerifiedSQLiteBackup(
            policy=self.engine._policy,
            destination_classifier=lambda source, directory: {
                **self._classify(source, directory),
                "allowed": False,
                "forbidden_overlap": True,
            },
        )
        before = self._source_digest()
        with self.assertRaises(VerifiedSQLiteBackupError) as raised:
            rejected.create_verified_backup(
                self.source,
                self.backups,
                deadline=time.monotonic() + 10,
                expected_source_evidence={},
                capture_source_evidence=self._capture,
                logical_verifier=self._verify,
            )
        self.assertEqual(raised.exception.classification, "backup_preflight_rejected")
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertEqual(self._source_digest(), before)

    def test_failure_stages_preserve_source_and_report_artifact_state(self) -> None:
        stages = (
            ("_reserve_backup_destination", "preflight_validated", "backup_temporary_reservation_failed"),
            ("_capture_source_evidence", "temporary_created", "backup_source_open_failed"),
            ("_copy_sqlite_backup", "source_verified", "backup_execution_failed"),
            ("_verify_backup", "copied", "backup_verification_failed"),
            ("_hash_and_fsync_backup", "logically_verified", "backup_hashing_failed"),
            ("_publish_backup", "hashed", "backup_publication_failed"),
        )
        for method, expected_prior_state, classification in stages:
            with self.subTest(method=method):
                for path in tuple(self.backups.iterdir()):
                    path.unlink()
                if self.source.exists():
                    self.source.unlink()
                self._create_source()
                before = self._source_digest()
                with patch.object(self.engine, method, side_effect=OSError(method)):
                    with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                        self._run_backup()
                self.assertEqual(raised.exception.classification, classification)
                self.assertEqual(self._source_digest(), before)
                self.assertEqual(raised.exception.evidence["durable_backup_state"], "absent")
                self.assertFalse(any(path.name.startswith("operation_backup_") for path in self.backups.iterdir()))
                self.assertIn(expected_prior_state, {raised.exception.state, raised.exception.evidence["backup_state"]})

    def test_postpublication_failure_reports_durable_backup(self) -> None:
        self._create_source()
        before = self._source_digest()
        with patch.object(
            self.engine,
            "_verify_published_backup",
            side_effect=OSError("post-publication reopen failed"),
        ):
            with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                self._run_backup()
        self.assertEqual(
            raised.exception.classification,
            "backup_postpublication_verification_failed",
        )
        self.assertEqual(raised.exception.evidence["durable_backup_state"], "published")
        self.assertEqual(len(list(self.backups.glob("operation_backup_*.sqlite"))), 1)
        self.assertEqual(self._source_digest(), before)

    def test_postpublication_reopen_and_evidence_failures_retain_backup(self) -> None:
        for method in ("_open_published_backup", "_capture_published_digest"):
            with self.subTest(method=method):
                for path in tuple(self.backups.iterdir()):
                    path.unlink()
                if self.source.exists():
                    self.source.unlink()
                self._create_source()
                with patch.object(self.engine, method, side_effect=OSError(method)):
                    with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                        self._run_backup()
                self.assertEqual(
                    raised.exception.classification,
                    "backup_postpublication_verification_failed",
                )
                self.assertEqual(
                    raised.exception.evidence["durable_backup_state"], "published"
                )
                self.assertEqual(
                    len(list(self.backups.glob("operation_backup_*.sqlite"))), 1
                )

    def test_successful_publication_reports_incomplete_temporary_cleanup(self) -> None:
        self._create_source()
        unrelated = self.backups / "unrelated.bin"
        unrelated.write_bytes(b"keep")
        original_delete = self.engine._delete_owned_artifact

        def fail_temporary(path, expected_identity, expected_evidence):
            if path.name.startswith(".operation_"):
                return False
            return original_delete(path, expected_identity, expected_evidence)

        with patch.object(
            self.engine,
            "_delete_owned_artifact",
            side_effect=fail_temporary,
        ):
            result = self._run_backup()

        published = self.backups / str(result["name"])
        temporary = next(self.backups.glob(".operation_*.tmp"))
        self.assertTrue(published.is_file())
        self.assertTrue(temporary.is_file())
        self.assertTrue(result["postpublication_verified"])
        self.assertFalse(result["cleanup_complete"])
        self.assertEqual(result["cleanup_state"], "incomplete")
        self.assertEqual(result["temporary_cleanup"]["status"], "incomplete")
        self.assertEqual(result["temporary_cleanup"]["failure_count"], 1)
        self.assertEqual(unrelated.read_bytes(), b"keep")

    def test_postpublication_same_byte_object_substitution_is_rejected(self) -> None:
        self._create_source()
        replacement = self.backups / "replacement.sqlite"
        original_publish = self.engine._publish_backup
        genuine_bytes: bytes | None = None

        def publish_then_substitute(reservation, hash_evidence, deadline):
            nonlocal genuine_bytes
            published = original_publish(reservation, hash_evidence, deadline)
            genuine_bytes = reservation.final_path.read_bytes()
            replacement.write_bytes(genuine_bytes)
            os.replace(replacement, reservation.final_path)
            return published

        with patch.object(
            self.engine, "_publish_backup", side_effect=publish_then_substitute
        ):
            with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                self._run_backup()

        self.assertEqual(
            raised.exception.classification,
            "backup_postpublication_verification_failed",
        )
        self.assertEqual(
            raised.exception.evidence["durable_backup_state"], "ambiguous"
        )
        published = self.backups / next(
            path.name for path in self.backups.glob("operation_backup_*.sqlite")
        )
        self.assertEqual(published.read_bytes(), genuine_bytes)
        self.assertTrue(published.exists())

    def test_deadline_covers_slow_destination_classification(self) -> None:
        self._create_source()
        original_classify = self.engine._destination_classifier

        def slow_classify(source, directory):
            time.sleep(0.05)
            return original_classify(source, directory)

        before = self._source_digest()
        with patch.object(
            self.engine, "_destination_classifier", side_effect=slow_classify
        ):
            with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                self.engine.create_verified_backup(
                    self.source,
                    self.backups,
                    deadline=time.monotonic() + 0.005,
                    expected_source_evidence={},
                    capture_source_evidence=self._capture,
                    logical_verifier=self._verify,
                )
        self.assertEqual(raised.exception.classification, "backup_deadline_exceeded")
        self.assertEqual(raised.exception.state, "not_started")
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertEqual(self._source_digest(), before)

    def test_expired_budget_before_reservation_creates_no_temporary(self) -> None:
        self._create_source()

        class Clock:
            value = 0.0

            def __call__(self):
                return self.value

        clock = Clock()
        engine = VerifiedSQLiteBackup(
            policy=self.engine._policy,
            destination_classifier=self._classify,
            clock=clock,
        )
        classification = engine.validate_destination(
            self.source, self.backups, deadline=10.0
        )
        clock.value = 10.0
        with self.assertRaises(VerifiedSQLiteBackupError) as raised:
            engine._reserve_backup_destination(
                self.source,
                self.backups,
                deadline=10.0,
                classification=classification,
            )
        self.assertEqual(raised.exception.classification, "backup_deadline_exceeded")
        self.assertEqual(raised.exception.state, "destination_reservation")
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_ambiguous_durable_state_is_reported_without_deleting_publication(self) -> None:
        self._create_source()
        with patch.object(
            self.engine,
            "_verify_published_backup",
            side_effect=OSError("post-publication evidence failed"),
        ), patch.object(
            self.engine, "_published_durable_state", return_value="ambiguous"
        ):
            with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                self._run_backup()
        self.assertEqual(
            raised.exception.evidence["durable_backup_state"], "ambiguous"
        )
        self.assertEqual(len(list(self.backups.glob("operation_backup_*.sqlite"))), 1)

    def test_file_fsync_and_hash_read_failures_are_classified(self) -> None:
        for target in ("os.fsync", "VerifiedSQLiteBackup._read_hash_chunk"):
            with self.subTest(target=target):
                for path in tuple(self.backups.iterdir()):
                    path.unlink()
                if self.source.exists():
                    self.source.unlink()
                self._create_source()
                qualified = f"library_manager.db.verified_sqlite_backup.{target}"
                with patch(qualified, side_effect=OSError(target)):
                    with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                        self._run_backup()
                self.assertEqual(raised.exception.classification, "backup_hashing_failed")
                self.assertEqual(raised.exception.evidence["durable_backup_state"], "absent")

    def test_cleanup_failure_remains_explicit(self) -> None:
        self._create_source()
        with patch.object(self.engine, "_copy_sqlite_backup", side_effect=OSError("copy")), patch.object(
            self.engine, "_cleanup_backup_temporary", return_value="failed_cleanup_unproven"
        ):
            with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                self._run_backup()
        self.assertEqual(raised.exception.recovery_status, "failed_cleanup_unproven")

    def test_unobserved_exact_sidecars_and_unrelated_lookalikes_are_preserved(self) -> None:
        self._create_source()
        reservation = self.engine._reserve_backup_destination(self.source, self.backups)
        exact_sidecars = tuple(path for _role, path in self.engine._owned_temporary_paths(reservation.temporary_path))[1:]
        unrelated = self.backups / "unrelated-wal"
        for path in (*exact_sidecars, unrelated):
            path.write_bytes(b"not-owned")
        self.assertEqual(self.engine._cleanup_backup_temporary(reservation), "failed_cleanup_unproven")
        self.assertTrue(all(path.exists() for path in (*exact_sidecars, unrelated)))

    def test_observed_wal_shm_and_journal_are_removed_without_directory_scan(self) -> None:
        self._create_source()
        reservation = self.engine._reserve_backup_destination(self.source, self.backups)
        sidecars = tuple(path for _role, path in self.engine._owned_temporary_paths(reservation.temporary_path))[1:]
        neighbor = self.backups / "neighbor.tmp-wal"
        neighbor.write_bytes(b"unrelated")
        for path in sidecars:
            path.write_bytes(path.name.encode("ascii"))
        sealed = self.engine._observe_owned_temporary_sidecars(reservation)
        self.assertEqual(len(sealed), 3)
        self.engine._seal_temporary_database_after_connection_close(reservation)
        self.assertEqual(self.engine._cleanup_backup_temporary(reservation), "failed_cleanup_proven")
        self.assertFalse(any(path.exists() for path in sidecars))
        self.assertEqual(neighbor.read_bytes(), b"unrelated")

    @unittest.skipUnless(os.name == "nt", "Windows access-time behaviour")
    def test_access_time_change_does_not_invalidate_observed_sidecar(self) -> None:
        self._create_source()
        reservation = self.engine._reserve_backup_destination(self.source, self.backups)
        journal = Path(str(reservation.temporary_path) + "-journal")
        journal.write_bytes(b"owned")
        sealed = self.engine._observe_owned_temporary_sidecars(reservation)
        original = os.lstat(journal)
        os.utime(journal, ns=(original.st_atime_ns + 2_000_000_000, original.st_mtime_ns))
        self.assertNotEqual(os.lstat(journal).st_atime_ns, original.st_atime_ns)
        self.engine._validate_sidecars_after_connection_close(reservation, sealed)
        self.assertEqual(reservation.runtime_state.sidecar_observation_failures, 0)
        self.engine._seal_temporary_database_after_connection_close(reservation)
        self.assertEqual(self.engine._cleanup_backup_temporary(reservation), "failed_cleanup_proven")
        self.assertFalse(journal.exists())

    def test_replaced_or_hardlinked_sidecar_is_preserved(self) -> None:
        self._create_source()
        reservation = self.engine._reserve_backup_destination(self.source, self.backups)
        journal = Path(str(reservation.temporary_path) + "-journal")
        journal.write_bytes(b"owned")
        self.engine._observe_owned_temporary_sidecars(reservation)
        journal.write_bytes(b"changed")
        current = os.lstat(journal)
        self.assertNotEqual(
            reservation.runtime_state.sidecar_observations["journal"][-1].stat_evidence,
            _artifact_stat_evidence(current),
        )
        self.assertEqual(self.engine._cleanup_backup_temporary(reservation), "failed_cleanup_unproven")
        self.assertTrue(journal.exists())

    def test_hardlinked_sidecar_is_ambiguous_and_preserved(self) -> None:
        self._create_source()
        reservation = self.engine._reserve_backup_destination(self.source, self.backups)
        wal = Path(str(reservation.temporary_path) + "-wal")
        outside = Path(self.source_root.name) / "outside-wal"
        outside.write_bytes(b"outside")
        os.link(outside, wal)
        self.assertEqual(self.engine._cleanup_backup_temporary(reservation), "failed_cleanup_unproven")
        self.assertTrue(wal.exists())
        self.assertTrue(outside.exists())

    def test_cleanup_preserves_replacement_at_delete_boundary(self) -> None:
        if os.name != "nt":
            self.skipTest("identity-bound delete is Windows-specific")
        self._create_source()
        reservation = self.engine._reserve_backup_destination(self.source, self.backups)
        journal = Path(str(reservation.temporary_path) + "-journal")
        journal.write_bytes(b"owned")
        self.engine._observe_owned_temporary_sidecars(reservation)
        replacement = self.backups / "replacement.bin"
        replacement.write_bytes(b"replacement")
        original_open = backup_module._open_windows_delete_handle
        substitutions = []

        def substitute(path: Path):
            if path == journal and replacement.exists():
                substitutions.append(path)
                os.replace(replacement, journal)
            return original_open(path)

        with patch(
            "library_manager.db.verified_sqlite_backup._open_windows_delete_handle",
            side_effect=substitute,
        ):
            status = self.engine._cleanup_backup_temporary(reservation)

        self.assertEqual(status, "failed_cleanup_unproven")
        self.assertEqual(substitutions, [journal])
        self.assertTrue(journal.exists())
        self.assertEqual(journal.read_bytes(), b"replacement")

    @unittest.skipUnless(os.name == "nt", "identity-bound delete is Windows-specific")
    def test_same_inode_mutation_at_delete_boundary_is_preserved(self) -> None:
        self._create_source()
        reservation = self.engine._reserve_backup_destination(self.source, self.backups)
        journal = Path(str(reservation.temporary_path) + "-journal")
        journal.write_bytes(b"owned")
        self.engine._observe_owned_temporary_sidecars(reservation)
        original_open = backup_module._open_windows_delete_handle
        mutations = []

        def mutate(path: Path):
            if path == journal:
                mutations.append(path)
                journal.write_bytes(b"changed before handle acquisition")
            return original_open(path)

        with patch.object(backup_module, "_open_windows_delete_handle", side_effect=mutate):
            status = self.engine._cleanup_backup_temporary(reservation)
        self.assertEqual(status, "failed_cleanup_unproven")
        self.assertEqual(mutations, [journal])
        self.assertEqual(journal.read_bytes(), b"changed before handle acquisition")

    def test_reservation_evidence_failure_cleans_owned_temporary(self) -> None:
        self._create_source()
        original_evidence = _artifact_stat_evidence
        calls = 0

        def fail_initial_evidence(details):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("initial evidence failure")
            return original_evidence(details)

        with patch(
            "library_manager.db.verified_sqlite_backup._artifact_stat_evidence",
            side_effect=fail_initial_evidence,
        ):
            with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                self._run_backup()

        self.assertEqual(
            raised.exception.classification,
            "backup_temporary_reservation_failed",
        )
        self.assertEqual(raised.exception.recovery_status, "failed_cleanup_proven")
        self.assertEqual(
            list(self.backups.iterdir()),
            [],
        )
        self.assertEqual(calls, 1)

    def test_reservation_revalidation_failure_preserves_replacement_cleanup_evidence(self) -> None:
        self._create_source()
        before = self._source_digest()
        replacement_bytes = b"replacement-at-reservation-boundary"
        replacement_path: Path | None = None
        original_revalidate = self.engine._revalidate_backup_reservation

        def replace_before_revalidation(reservation):
            nonlocal replacement_path
            replacement_path = reservation.temporary_path
            replacement = reservation.parent / "replacement-at-reservation-boundary.bin"
            replacement.write_bytes(replacement_bytes)
            os.replace(replacement, reservation.temporary_path)
            original_revalidate(reservation)

        with patch.object(
            self.engine,
            "_revalidate_backup_reservation",
            side_effect=replace_before_revalidation,
        ):
            with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                self._run_backup()

        self.assertIsNotNone(replacement_path)
        assert replacement_path is not None
        self.assertTrue(replacement_path.exists())
        self.assertEqual(replacement_path.read_bytes(), replacement_bytes)
        self.assertEqual(self._source_digest(), before)
        self.assertFalse(any(path.name.startswith("operation_backup_") for path in self.backups.iterdir()))
        self.assertNotEqual(raised.exception.recovery_status, "failed_cleanup_proven")
        cleanup = raised.exception.evidence["temporary_cleanup"]
        self.assertGreater(cleanup["candidate_count"], 0)
        self.assertEqual(cleanup["status"], "failed_cleanup_unproven")
        self.assertTrue(
            any(
                failure["artifact_role"] == "database"
                for failure in cleanup["failures"]
            )
        )

    def test_postpublication_failure_preserves_incomplete_temporary_cleanup_evidence(self) -> None:
        self._create_source()

        original_delete = self.engine._delete_owned_artifact

        def fail_temporary(path, expected_identity, expected_evidence):
            if path.name.startswith(".operation_"):
                return False
            return original_delete(path, expected_identity, expected_evidence)

        with patch.object(
            self.engine,
            "_delete_owned_artifact",
            side_effect=fail_temporary,
        ), patch.object(
            self.engine,
            "_verify_published_backup",
            side_effect=OSError("post-publication verification failed"),
        ):
            with self.assertRaises(VerifiedSQLiteBackupError) as raised:
                self._run_backup()

        self.assertEqual(
            raised.exception.classification,
            "backup_postpublication_verification_failed",
        )
        self.assertEqual(raised.exception.recovery_status, "published_backup_retained")
        self.assertEqual(raised.exception.evidence["durable_backup_state"], "published")
        self.assertFalse(raised.exception.evidence["cleanup_complete"])
        self.assertEqual(raised.exception.evidence["cleanup_state"], "incomplete")
        self.assertEqual(raised.exception.evidence["temporary_cleanup"]["status"], "incomplete")
        self.assertGreater(raised.exception.evidence["temporary_cleanup"]["failure_count"], 0)
        self.assertTrue(
            any(path.name.startswith("operation_backup_") for path in self.backups.iterdir())
        )
        self.assertTrue(
            any(path.name.startswith(".operation_") for path in self.backups.iterdir())
        )

    def test_deadline_exhaustion_is_bounded_at_open_and_hashing(self) -> None:
        self._create_source()
        started = time.monotonic()
        with self.assertRaises(VerifiedSQLiteBackupError) as raised:
            self.engine.create_verified_backup(
                self.source,
                self.backups,
                deadline=started - 1,
                expected_source_evidence={},
                capture_source_evidence=self._capture,
                logical_verifier=self._verify,
            )
        self.assertEqual(raised.exception.classification, "backup_deadline_exceeded")
        self.assertLess(time.monotonic() - started, 1.0)

        reservation = self.engine._reserve_backup_destination(self.source, self.backups)
        self.engine._copy_sqlite_backup(self.source, reservation, time.monotonic() + 10)
        with self.assertRaises(VerifiedSQLiteBackupError) as hashing:
            self.engine._hash_and_fsync_backup(reservation, time.monotonic() - 1)
        self.assertEqual(hashing.exception.classification, "backup_deadline_exceeded")
        self.engine._cleanup_backup_temporary(reservation)


if __name__ == "__main__":
    unittest.main()
