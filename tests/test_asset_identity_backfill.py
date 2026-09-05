from __future__ import annotations

from contextlib import closing
import hashlib
import sqlite3
import tempfile
from pathlib import Path
import threading
import time
import unittest
from unittest import mock

from library_manager.asset_identity import (
    ASSET_IDENTITY_TABLE,
    install_asset_identity_schema,
    insert_asset_identity,
    validate_asset_id,
)
from library_manager.asset_identity_backfill import (
    BACKFILL_ACKNOWLEDGEMENT,
    BACKFILL_OPERATION_KIND,
    AssetIdentityBackfillExecutor,
    BackfillRequest,
    parse_prepared_payload,
    encode_prepared_payload,
)
from library_manager.guarded_operation_checkpoint import (
    GuardedOperationCheckpointError,
    GuardedOperationCommitOutcomeError,
    append_committed_checkpoint,
    append_mapping_applied_checkpoint,
    append_prepared_checkpoint,
    complete_guarded_operation,
    initialize_guarded_operation,
    abandon_guarded_operation,
    install_guarded_operation_checkpoint_schema,
    inspect_guarded_operation,
    _install_deny_functions,
)
import library_manager.asset_identity_backfill as backfill_module
import library_manager.asset_identity as asset_identity_module


class AssetIdentityBackfillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.backup_tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "fixture.sqlite"
        self.backups = Path(self.backup_tmp.name)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)")
            conn.executemany("INSERT INTO files(file_id,path) VALUES (?,?)", [(10, "a.jpg"), (20, "b.jpg"), (30, "c.jpg")])
            conn.commit()
            install_asset_identity_schema(conn)
            install_guarded_operation_checkpoint_schema(conn)

    def tearDown(self) -> None:
        self.backup_tmp.cleanup()
        self.tmp.cleanup()

    def _request(self, **changes: object) -> BackfillRequest:
        values: dict[str, object] = {
            "database_path": self.path, "backup_directory": self.backups,
            "requested_by": "test.operator", "reason": "synthetic integration test",
            "batch_size": 2, "timeout_seconds": 60,
        }
        values.update(changes)
        return BackfillRequest(**values)  # type: ignore[arg-type]

    def _new_fixture(self, name: str) -> Path:
        path = Path(self.tmp.name) / name
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)")
            conn.executemany("INSERT INTO files(file_id,path) VALUES (?,?)", [(10, "a.jpg"), (20, "b.jpg"), (30, "c.jpg")])
            conn.commit()
            install_asset_identity_schema(conn)
            install_guarded_operation_checkpoint_schema(conn)
        return path

    def _wal_writer(self, path: Path | None = None) -> sqlite3.Connection:
        """Open a disposable WAL fixture while retaining committed WAL frames."""

        writer = sqlite3.connect(path or self.path)
        self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE IF NOT EXISTS wal_marker(value TEXT NOT NULL)")
        writer.commit()
        writer.execute("INSERT INTO wal_marker(value) VALUES ('committed-through-wal')")
        writer.commit()
        self.assertGreater(Path(str(path or self.path) + "-wal").stat().st_size, 0)
        return writer

    def _preview(self) -> dict[str, object]:
        result = AssetIdentityBackfillExecutor().preview(self._request())
        self.assertEqual(result["status"], "preview")
        return result

    def test_preview_is_readonly_and_deterministic(self) -> None:
        first = self._preview()
        second = self._preview()
        self.assertEqual(first["preview_digest"], second["preview_digest"])
        self.assertEqual(first["uuid_values_generated"], 0)
        self.assertFalse(first["backup_created"])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operations").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operation_checkpoints").fetchone()[0], 0)

    def test_pair_verification_uses_bounded_parameters_for_terminal_scale(self) -> None:
        """A normal 5,000-row batch cannot grow terminal SQL parameters."""
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executemany(
                "INSERT INTO files(file_id,path) VALUES (?,?)",
                [(number, f"{number}.jpg") for number in range(40, 5_040)],
            )
            conn.commit()
        request = self._request(batch_size=5_000)
        preview = AssetIdentityBackfillExecutor().preview(request)
        result = AssetIdentityBackfillExecutor().apply(request.__class__(**{
            **request.__dict__, "apply": True,
            "preview_digest": preview["preview_digest"],
            "acknowledgement": BACKFILL_ACKNOWLEDGEMENT,
        }))
        self.assertEqual(result["status"], "complete")
        with closing(sqlite3.connect(self.path)) as conn:
            pairs = tuple((int(row[0]), str(row[1])) for row in conn.execute(
                f"SELECT file_id,asset_id FROM {ASSET_IDENTITY_TABLE} ORDER BY file_id"
            ))
            class VariableBoundConnection:
                def execute(self, sql: str, parameters: object = ()) -> object:
                    self_outer.assertLessEqual(len(tuple(parameters)), 2)
                    return conn.execute(sql, parameters)
            self_outer = self
            self.assertTrue(AssetIdentityBackfillExecutor._verify_pairs(
                VariableBoundConnection(), pairs
            ))

    def test_batch_mapping_reuses_schema_readiness_proof(self) -> None:
        """Full composite readiness must not scale with mapping row count."""

        observed: dict[int, int] = {}
        for batch_size in (1, 10, 100, 5_000):
            case = type(self)(methodName=self._testMethodName)
            case.setUp()
            try:
                with closing(sqlite3.connect(case.path)) as conn:
                    conn.executemany(
                        "INSERT INTO files(file_id,path) VALUES (?,?)",
                        [
                            (number, f"{number}.jpg")
                            for number in range(40, 40 + batch_size)
                        ],
                    )
                    conn.commit()
                request = case._request(
                    batch_size=batch_size,
                    timeout_seconds=60,
                )
                preview = AssetIdentityBackfillExecutor().preview(request)
                apply_request = request.__class__(
                    **{
                        **request.__dict__,
                        "apply": True,
                        "preview_digest": preview["preview_digest"],
                        "acknowledgement": BACKFILL_ACKNOWLEDGEMENT,
                    }
                )
                calls = {"count": 0}
                original = asset_identity_module.inspect_file_location_namespace_generation_connection

                def observe(conn: sqlite3.Connection) -> dict[str, object]:
                    calls["count"] += 1
                    return original(conn)

                with mock.patch.object(
                    asset_identity_module,
                    "inspect_file_location_namespace_generation_connection",
                    side_effect=observe,
                ):
                    result = AssetIdentityBackfillExecutor().apply(apply_request)
                self.assertEqual(result["status"], "complete")
                observed[batch_size] = calls["count"]
            finally:
                case.tearDown()

        self.assertLessEqual(observed[1], 24)
        self.assertEqual(observed[10], observed[100])
        self.assertEqual(observed[100], observed[5_000])
        self.assertLessEqual(observed[5_000], 24)

    def test_pair_verification_rejects_missing_wrong_and_duplicate_prepared_evidence(self) -> None:
        first = "00000000-0000-4000-8000-000000000010"
        second = "00000000-0000-4000-8000-000000000020"
        pairs = ((10, first), (20, second))
        class Rows:
            def __init__(self, rows: list[tuple[int, str]]) -> None:
                self.rows = rows
            def execute(self, _sql: str, parameters: object = ()) -> list[tuple[int, str]]:
                self_outer.assertLessEqual(len(tuple(parameters)), 2)
                return self.rows
        self_outer = self
        self.assertTrue(AssetIdentityBackfillExecutor._verify_pairs(Rows(list(pairs)), pairs))
        self.assertFalse(AssetIdentityBackfillExecutor._verify_pairs(Rows([(10, first)]), pairs))
        self.assertFalse(AssetIdentityBackfillExecutor._verify_pairs(
            Rows([(10, first), (20, first)]), pairs
        ))
        self.assertFalse(AssetIdentityBackfillExecutor._verify_pairs(
            Rows(list(pairs)), ((10, first), (10, second))
        ))
        self.assertFalse(AssetIdentityBackfillExecutor._verify_pairs(
            Rows(list(pairs)), ((10, first), (20, first))
        ))

    def test_preview_binds_journal_mode_and_mode_drift_stales_authorization(self) -> None:
        preview = self._preview()
        self.assertEqual(
            preview["descriptor"]["state"]["sqlite"]["journal_mode"], "delete"
        )
        with closing(sqlite3.connect(self.path)) as writer:
            self.assertEqual(
                writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal"
            )
        result = AssetIdentityBackfillExecutor().apply(
            self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
            )
        )
        self.assertEqual(result["failure_classification"], "stale_preview")
        self.assertEqual(result["uuid_values_generated"], 0)
        self.assertFalse(result["backup_created"])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operations").fetchone()[0], 0)
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0], 0)

    def test_delete_backfill_uses_normal_destination_verification(self) -> None:
        executor = AssetIdentityBackfillExecutor()
        preview = self._preview()
        with mock.patch.object(
            executor._backup,
            "create_verified_backup",
            wraps=executor._backup.create_verified_backup,
        ) as backup:
            result = executor.apply(
                self._request(
                    apply=True,
                    preview_digest=preview["preview_digest"],
                    acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
                )
            )
        self.assertEqual(result["status"], "complete")
        self.assertIs(backup.call_args.kwargs["immutable_verification"], False)

    def test_committed_wal_backup_uses_immutable_verification_and_preserves_rows(self) -> None:
        writer = self._wal_writer()
        try:
            executor = AssetIdentityBackfillExecutor()
            preview = executor.preview(self._request())
            self.assertEqual(
                preview["descriptor"]["state"]["sqlite"]["journal_mode"], "wal"
            )
            with mock.patch.object(
                executor._backup,
                "create_verified_backup",
                wraps=executor._backup.create_verified_backup,
            ) as backup:
                result = executor.apply(
                    self._request(
                        apply=True,
                        preview_digest=preview["preview_digest"],
                        acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
                    )
                )
        finally:
            writer.close()
        self.assertEqual(result["status"], "complete")
        self.assertIs(backup.call_args.kwargs["immutable_verification"], True)
        self.assertTrue(result["backup"]["postpublication_verified"])
        self.assertTrue(result["backup"]["logical_verification"]["integrity_check_ok"])
        published = self.backups / str(result["backup"]["name"])
        with closing(sqlite3.connect(published)) as copied:
            self.assertEqual(
                copied.execute(
                    "SELECT value FROM wal_marker ORDER BY rowid"
                ).fetchall(),
                [("committed-through-wal",)],
            )

    def test_wal_backup_freshness_race_still_blocks_before_mapping(self) -> None:
        writer = self._wal_writer()
        try:
            preview = self._preview()
            executor = AssetIdentityBackfillExecutor()
            original = executor._backup_with_freshness

            def stale(*args: object, **kwargs: object):
                backup, watcher, version = original(*args, **kwargs)  # type: ignore[misc]
                with closing(sqlite3.connect(self.path)) as other:
                    other.execute("INSERT INTO wal_marker(value) VALUES ('intervening')")
                    other.commit()
                return backup, watcher, version

            with mock.patch.object(executor, "_backup_with_freshness", side_effect=stale):
                result = executor.apply(
                    self._request(
                        apply=True,
                        preview_digest=preview["preview_digest"],
                        acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
                    )
                )
        finally:
            writer.close()
        self.assertEqual(result["failure_classification"], "backup_stale_before_first_writer")
        self.assertEqual(result["uuid_values_generated"], 0)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operations").fetchone()[0], 0)

    def test_non_wal_journal_values_keep_immutable_verification_disabled(self) -> None:
        executor = AssetIdentityBackfillExecutor()
        for mode in ("delete", "truncate", "persist", "memory", "off"):
            with self.subTest(mode=mode):
                snapshot = {
                    "asset_identity_schema_ready": True,
                    "checkpoint_schema_ready": True,
                    "sqlite": {"journal_mode": mode},
                }
                with mock.patch.object(
                    executor._backup,
                    "create_verified_backup",
                    return_value={"name": "synthetic.sqlite"},
                ) as backup:
                    _backup, watcher, _version = executor._backup_with_freshness(
                        self.path,
                        self.backups,
                        snapshot,
                        time.monotonic() + 60,
                    )
                watcher.close()
                self.assertIs(backup.call_args.kwargs["immutable_verification"], False)

    def test_preview_does_not_create_backup_parent_or_filesystem_artifacts(self) -> None:
        missing_parent = Path(self.backup_tmp.name) / "preview-only" / "nested"
        self.assertFalse(missing_parent.exists())
        result = AssetIdentityBackfillExecutor().preview(self._request(backup_directory=missing_parent))
        self.assertEqual(result["status"], "preview")
        self.assertFalse(missing_parent.exists())
        self.assertEqual(list(Path(self.tmp.name).glob("*backfill*")), [])

    def test_apply_uses_backup_pr0a_and_checkpoint_atomicity(self) -> None:
        preview = self._preview()
        result = AssetIdentityBackfillExecutor().apply(self._request(
            apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
        ))
        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["backup_created"])
        with closing(sqlite3.connect(self.path)) as conn:
            rows = conn.execute(f"SELECT file_id,asset_id FROM {ASSET_IDENTITY_TABLE} ORDER BY file_id").fetchall()
            self.assertEqual([row[0] for row in rows], [10, 20, 30])
            self.assertTrue(all(validate_asset_id(row[1]) == row[1] for row in rows))
            operation = inspect_guarded_operation(conn, str(result["operation_id"]))
            self.assertEqual(operation["lifecycle"], "complete")
            self.assertTrue(operation["chain_valid"])
        ready = AssetIdentityBackfillExecutor().preview(self._request())
        self.assertEqual(ready["status"], "already_complete")
        self.assertTrue(ready["registration_ready"])

    def test_prepared_resume_reuses_sqlite_payload_without_generator(self) -> None:
        preview = AssetIdentityBackfillExecutor().preview(self._request(batch_size=3))
        executor = AssetIdentityBackfillExecutor()
        with mock.patch.object(executor, "_apply_mapping", side_effect=RuntimeError("synthetic stop after prepared")), self.assertRaisesRegex(RuntimeError, "synthetic stop"):
            executor.apply(self._request(batch_size=3,
                apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
            ))
        with closing(sqlite3.connect(self.path)) as conn:
            _install_deny_functions(conn)
            operation_id = str(conn.execute("SELECT operation_id FROM guarded_operations").fetchone()[0])
            payload = conn.execute("SELECT prepared_payload FROM guarded_operation_checkpoints WHERE checkpoint_type='prepared'").fetchone()[0]
            self.assertEqual([pair[0] for pair in parse_prepared_payload(payload)], [10, 20, 30])
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0], 0)
        resumed = AssetIdentityBackfillExecutor(uuid_factory=lambda: (_ for _ in ()).throw(AssertionError("generator called"))).resume(
            self._request(batch_size=3, resume=True, operation_id=operation_id, preview_digest=preview["preview_digest"])
        )
        self.assertEqual(resumed["status"], "complete")

    def test_stale_preview_and_schema_absence_block(self) -> None:
        preview = self._preview()
        blocked = AssetIdentityBackfillExecutor().apply(self._request(
            apply=True, preview_digest="0" * 64, acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
        ))
        self.assertEqual(blocked["failure_classification"], "stale_preview")
        with closing(sqlite3.connect(Path(self.tmp.name) / "empty.sqlite")) as conn:
            conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY, path TEXT)")
        missing = AssetIdentityBackfillExecutor().preview(self._request(database_path=Path(self.tmp.name) / "empty.sqlite"))
        self.assertEqual(missing["failure_classification"], "schema_not_ready")

    def test_authorization_options_and_schema_trigger_drift_block_before_backup(self) -> None:
        request = self._request(batch_size=2)
        preview = AssetIdentityBackfillExecutor().preview(request)
        wrong_ack_result = AssetIdentityBackfillExecutor().apply(request.__class__(**{**request.__dict__, "apply": True, "preview_digest": preview["preview_digest"], "acknowledgement": "WRONG"}))
        self.assertEqual(wrong_ack_result["failure_classification"], "acknowledgement_invalid")
        changed_options = AssetIdentityBackfillExecutor().apply(request.__class__(**{**request.__dict__, "apply": True, "batch_size": 3, "preview_digest": preview["preview_digest"], "acknowledgement": BACKFILL_ACKNOWLEDGEMENT}))
        self.assertEqual(changed_options["failure_classification"], "stale_preview")
        changed_target = AssetIdentityBackfillExecutor().preview(self._request(profile="production"))
        self.assertEqual(changed_target["failure_classification"], "target_profile_mismatch")

        for trigger in ("trg_asset_identities_authorize_insert", "trg_guarded_checkpoints_authorize_insert"):
            path = self._new_fixture(f"altered_{trigger}.sqlite")
            with closing(sqlite3.connect(path)) as conn:
                conn.execute(f"DROP TRIGGER {trigger}")
                conn.commit()
            altered = AssetIdentityBackfillExecutor().preview(self._request(database_path=path))
            self.assertEqual(altered["failure_classification"], "schema_not_ready")

    def test_midpoint_mapping_failure_rolls_back_effect_but_preserves_prepared(self) -> None:
        preview = AssetIdentityBackfillExecutor().preview(self._request(batch_size=3))
        real_insert = backfill_module._insert_asset_identity_prevalidated
        calls = 0
        def fail_second(*args: object, **kwargs: object) -> str:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("synthetic midpoint failure")
            return real_insert(*args, **kwargs)  # type: ignore[arg-type]
        with mock.patch.object(backfill_module, "_insert_asset_identity_prevalidated", side_effect=fail_second), self.assertRaisesRegex(RuntimeError, "midpoint"):
            AssetIdentityBackfillExecutor().apply(self._request(
                batch_size=3, apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
            ))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "prepared")

    def test_mapping_applied_restart_appends_committed_without_reinsert(self) -> None:
        preview = AssetIdentityBackfillExecutor().preview(self._request(batch_size=3))
        with mock.patch.object(backfill_module, "append_committed_checkpoint", side_effect=RuntimeError("synthetic stop after mapping")), self.assertRaisesRegex(RuntimeError, "after mapping"):
            AssetIdentityBackfillExecutor().apply(self._request(
                batch_size=3, apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
            ))
        with closing(sqlite3.connect(self.path)) as conn:
            operation_id = str(conn.execute("SELECT operation_id FROM guarded_operations").fetchone()[0])
            self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "mapping_applied")
        with mock.patch.object(backfill_module, "_insert_asset_identity_prevalidated", side_effect=AssertionError("mapping reinserted")):
            result = AssetIdentityBackfillExecutor().resume(self._request(batch_size=3, resume=True, operation_id=operation_id, preview_digest=preview["preview_digest"]))
        self.assertEqual(result["status"], "complete")

    def test_unrelated_commit_between_backup_and_writer_blocks(self) -> None:
        preview = self._preview()
        executor = AssetIdentityBackfillExecutor()
        original = executor._backup_with_freshness
        def stale(*args: object, **kwargs: object):
            backup, watcher, version = original(*args, **kwargs)  # type: ignore[misc]
            with closing(sqlite3.connect(self.path)) as other:
                other.execute("CREATE TABLE unrelated_writer_marker(value INTEGER)")
                other.commit()
            return backup, watcher, version
        with mock.patch.object(executor, "_backup_with_freshness", side_effect=stale):
            result = executor.apply(self._request(apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        self.assertEqual(result["failure_classification"], "backup_stale_before_first_writer")
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operations").fetchone()[0], 0)

    def test_backup_freshness_predicate_holds_writer_lock(self) -> None:
        preview = self._preview()
        entered = threading.Event(); attempting = threading.Event(); committed = threading.Event(); release = threading.Event()
        executor = AssetIdentityBackfillExecutor()
        original_initialize = backfill_module.initialize_guarded_operation
        def wrapped_initialize(*args: object, **kwargs: object):
            predicate = kwargs["precondition"]
            def paused(read_conn: object) -> bool:
                entered.set(); self.assertTrue(attempting.wait(2)); self.assertFalse(committed.wait(.25)); release.set()
                return predicate(read_conn)
            kwargs["precondition"] = paused
            return original_initialize(*args, **kwargs)
        def competing_writer() -> None:
            self.assertTrue(entered.wait(2))
            with closing(sqlite3.connect(self.path, timeout=3)) as other:
                attempting.set(); other.execute("CREATE TABLE freshness_writer_marker(value INTEGER)"); other.commit(); committed.set()
        worker = threading.Thread(target=competing_writer); worker.start()
        with mock.patch.object(backfill_module, "initialize_guarded_operation", side_effect=wrapped_initialize):
            result = executor.apply(self._request(apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        release.set(); worker.join(3)
        self.assertEqual(result["status"], "complete")
        self.assertTrue(committed.is_set())

    def test_matching_active_operation_resumes_and_different_descriptor_blocks(self) -> None:
        preview = self._preview()
        first = AssetIdentityBackfillExecutor()
        with mock.patch.object(first, "_run_active", return_value={"status": "active"}):
            initialized = first.apply(self._request(apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        self.assertEqual(initialized["status"], "active")
        with closing(sqlite3.connect(self.path)) as conn:
            operation_id = str(conn.execute("SELECT operation_id FROM guarded_operations").fetchone()[0])
        # A different batch size changes its descriptor and cannot take the
        # protected scope over while the first operation remains active.
        changed_preview = AssetIdentityBackfillExecutor().preview(self._request(batch_size=3))
        changed = AssetIdentityBackfillExecutor().apply(self._request(batch_size=3, apply=True, preview_digest=changed_preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        self.assertEqual(changed["failure_classification"], "active_operation_descriptor_mismatch")
        resumed = AssetIdentityBackfillExecutor().apply(self._request(apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        self.assertEqual(resumed["status"], "complete")
        self.assertEqual(resumed["operation_id"], operation_id)

    def test_prepared_payload_is_strict_canonical_and_domain_bound(self) -> None:
        pairs = ((10, "00000000-0000-4000-8000-000000000010"), (20, "00000000-0000-4000-8000-000000000020"))
        payload = encode_prepared_payload(pairs)
        self.assertEqual(parse_prepared_payload(payload), pairs)
        duplicate_uuid_pairs = ((10, pairs[0][1]), (20, pairs[0][1]))
        with self.assertRaisesRegex(ValueError, "UUIDs must be unique"):
            encode_prepared_payload(duplicate_uuid_pairs)
        duplicate_uuid_payload = (
            b"asset-identity-uuid-prepared-payload.v1\n"
            b"10\t00000000-0000-4000-8000-000000000010\n"
            b"20\t00000000-0000-4000-8000-000000000010\n"
        )
        with self.assertRaisesRegex(ValueError, "UUIDs must be unique"):
            parse_prepared_payload(duplicate_uuid_payload)
        invalid = (
            payload.replace(b"10\t", b"20\t", 1),
            payload.replace(b"asset-identity-uuid-prepared-payload.v1", b"wrong.v1"),
            payload + b"garbage",
            b"asset-identity-uuid-prepared-payload.v1\n20\t00000000-0000-4000-8000-000000000020\n10\t00000000-0000-4000-8000-000000000010\n",
            b"asset-identity-uuid-prepared-payload.v1\n10\t00000000-0000-4000-8000-000000000010\n10\t00000000-0000-4000-8000-000000000020\n",
        )
        for candidate in invalid:
            with self.subTest(candidate=candidate):
                with self.assertRaises(ValueError):
                    parse_prepared_payload(candidate)

    def test_duplicate_uuid_pair_set_cannot_reach_prepared_checkpoint(self) -> None:
        preview = self._preview()
        duplicate_uuid = "00000000-0000-4000-8000-000000000010"
        executor = AssetIdentityBackfillExecutor()
        with mock.patch.object(
            executor,
            "_generate_pairs",
            return_value=(((10, duplicate_uuid), (20, duplicate_uuid)), 2),
        ):
            result = executor.apply(self._request(
                batch_size=2,
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
            ))
        self.assertEqual(result["status"], "blocked")
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM guarded_operation_checkpoints WHERE checkpoint_type='prepared'").fetchone()[0],
                0,
            )
            self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "initialized")

    def test_collision_with_authoritative_mapping_retries_before_prepared(self) -> None:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            from library_manager.asset_identity import insert_asset_identity
            insert_asset_identity(conn, 10, asset_id_factory=lambda: "00000000-0000-4000-8000-000000000010")
            conn.commit()
        preview = AssetIdentityBackfillExecutor().preview(self._request(batch_size=2))
        generated = iter(("00000000-0000-4000-8000-000000000010", "00000000-0000-4000-8000-000000000020", "00000000-0000-4000-8000-000000000030"))
        result = AssetIdentityBackfillExecutor(uuid_factory=lambda: next(generated)).apply(self._request(batch_size=2, apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["uuid_values_generated"], 3)

    def test_before_first_insert_failure_leaves_prepared_only(self) -> None:
        path = self._new_fixture("before_insert.sqlite")
        request = self._request(database_path=path, batch_size=3)
        preview = AssetIdentityBackfillExecutor().preview(request)
        with mock.patch.object(backfill_module, "_insert_asset_identity_prevalidated", side_effect=RuntimeError("before first insert")), self.assertRaisesRegex(RuntimeError, "before first"):
            AssetIdentityBackfillExecutor().apply(request.__class__(**{**request.__dict__, "apply": True, "preview_digest": preview["preview_digest"], "acknowledgement": BACKFILL_ACKNOWLEDGEMENT}))
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "prepared")
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0], 0)

    def test_effect_callback_cannot_control_helper_transaction(self) -> None:
        request = self._request(batch_size=3)
        preview = AssetIdentityBackfillExecutor().preview(request)
        def transaction_attack(conn: object, *_args: object, **_kwargs: object) -> object:
            conn.execute("/* leading comment */ COMMIT")  # type: ignore[attr-defined]
            return "unreachable"
        with mock.patch.object(backfill_module, "_insert_asset_identity_prevalidated", side_effect=transaction_attack):
            result = AssetIdentityBackfillExecutor().apply(request.__class__(**{**request.__dict__, "apply": True, "preview_digest": preview["preview_digest"], "acknowledgement": BACKFILL_ACKNOWLEDGEMENT}))
        self.assertEqual(result["status"], "blocked")
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "prepared")
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0], 0)

    def test_restart_from_initialized_and_committed_boundaries(self) -> None:
        request = self._request(batch_size=3)
        preview = AssetIdentityBackfillExecutor().preview(request)
        first = AssetIdentityBackfillExecutor()
        with mock.patch.object(first, "_run_active", return_value={"status": "active"}):
            first.apply(request.__class__(**{**request.__dict__, "apply": True, "preview_digest": preview["preview_digest"], "acknowledgement": BACKFILL_ACKNOWLEDGEMENT}))
        with closing(sqlite3.connect(self.path)) as conn:
            operation_id = str(conn.execute("SELECT operation_id FROM guarded_operations").fetchone()[0])
        resumed = AssetIdentityBackfillExecutor().resume(request.__class__(**{**request.__dict__, "resume": True, "operation_id": operation_id, "preview_digest": preview["preview_digest"]}))
        self.assertEqual(resumed["status"], "complete")

        path = self._new_fixture("committed_restart.sqlite")
        committed_request = self._request(database_path=path, batch_size=2)
        committed_preview = AssetIdentityBackfillExecutor().preview(committed_request)
        original_prepared = backfill_module.append_prepared_checkpoint
        prepared_calls = {"count": 0}
        def stop_on_second(*args: object, **kwargs: object):
            prepared_calls["count"] += 1
            if prepared_calls["count"] == 2:
                raise RuntimeError("stop after committed batch")
            return original_prepared(*args, **kwargs)
        with mock.patch.object(backfill_module, "append_prepared_checkpoint", side_effect=stop_on_second), self.assertRaisesRegex(RuntimeError, "committed batch"):
            AssetIdentityBackfillExecutor().apply(committed_request.__class__(**{**committed_request.__dict__, "apply": True, "preview_digest": committed_preview["preview_digest"], "acknowledgement": BACKFILL_ACKNOWLEDGEMENT}))
        with closing(sqlite3.connect(path)) as conn:
            operation_id = str(conn.execute("SELECT operation_id FROM guarded_operations").fetchone()[0])
            self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "committed")
        resumed = AssetIdentityBackfillExecutor().resume(committed_request.__class__(**{**committed_request.__dict__, "resume": True, "operation_id": operation_id, "preview_digest": committed_preview["preview_digest"]}))
        self.assertEqual(resumed["status"], "complete")

    def test_terminal_committed_recovery_completes_without_backup_or_uuid_regeneration(self) -> None:
        request = self._request(batch_size=2)
        preview = AssetIdentityBackfillExecutor().preview(request)
        paused = AssetIdentityBackfillExecutor()
        with mock.patch.object(paused, "_verify_completion", side_effect=RuntimeError("pause at terminal proof")), self.assertRaisesRegex(RuntimeError, "terminal proof"):
            paused.apply(request.__class__(**{
                **request.__dict__, "apply": True,
                "preview_digest": preview["preview_digest"],
                "acknowledgement": BACKFILL_ACKNOWLEDGEMENT,
            }))
        with closing(sqlite3.connect(self.path)) as conn:
            operation_id = str(conn.execute("SELECT operation_id FROM guarded_operations").fetchone()[0])
            self.assertEqual(conn.execute("SELECT lifecycle FROM guarded_operations").fetchone()[0], "active")
            self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "committed")
            self.assertEqual(conn.execute("SELECT head_batch_number FROM guarded_operations").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operation_checkpoints WHERE checkpoint_type='prepared'").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operation_checkpoints WHERE checkpoint_type='mapping_applied'").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operation_checkpoints WHERE checkpoint_type='committed'").fetchone()[0], 2)
            before = conn.execute("SELECT COUNT(*) FROM guarded_operation_checkpoints").fetchone()[0]
        resumed = AssetIdentityBackfillExecutor(uuid_factory=lambda: (_ for _ in ()).throw(AssertionError("terminal resume regenerated UUID"))).resume(request.__class__(**{
            **request.__dict__, "resume": True, "operation_id": operation_id,
            "preview_digest": preview["preview_digest"],
        }))
        self.assertEqual(resumed["status"], "complete")
        self.assertFalse(resumed["backup_created"])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT lifecycle FROM guarded_operations WHERE operation_id=?", (operation_id,)).fetchone()[0], "complete")
            self.assertEqual(conn.execute("SELECT descriptor_sha256 FROM guarded_operations WHERE operation_id=?", (operation_id,)).fetchone()[0], preview["preview_digest"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM guarded_operation_checkpoints").fetchone()[0], before + 1)

    def test_checkpoint_head_and_postcondition_failures_rollback_mapping_effect(self) -> None:
        checkpoint = __import__("library_manager.guarded_operation_checkpoint", fromlist=["_execute_exact"])
        for label, fail_function in (("checkpoint", checkpoint._CHECKPOINT_FUNCTION), ("head", checkpoint._HEAD_FUNCTION)):
            path = self._new_fixture(f"{label}.sqlite")
            request = self._request(database_path=path, batch_size=3)
            preview = AssetIdentityBackfillExecutor().preview(request)
            original = checkpoint._execute_exact
            calls = {"count": 0}
            def fail_after_prepared(conn: object, function: str, *args: object, **kwargs: object):
                if function == fail_function:
                    calls["count"] += 1
                    if calls["count"] >= 2:
                        raise RuntimeError(f"synthetic {label} failure")
                return original(conn, function, *args, **kwargs)
            with mock.patch.object(checkpoint, "_execute_exact", side_effect=fail_after_prepared), self.assertRaisesRegex(RuntimeError, label):
                AssetIdentityBackfillExecutor().apply(request.__class__(**{**request.__dict__, "apply": True, "preview_digest": preview["preview_digest"], "acknowledgement": BACKFILL_ACKNOWLEDGEMENT}))
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "prepared")
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0], 0)

        path = self._new_fixture("postcondition.sqlite")
        request = self._request(database_path=path, batch_size=3)
        preview = AssetIdentityBackfillExecutor().preview(request)
        with mock.patch.object(AssetIdentityBackfillExecutor, "_verify_pairs", return_value=False):
            # This raises from PR 1 after the real PR 0A insert callback, so
            # the helper-owned rollback is exercised rather than mocked away.
            result = AssetIdentityBackfillExecutor().apply(request.__class__(**{**request.__dict__, "apply": True, "preview_digest": preview["preview_digest"], "acknowledgement": BACKFILL_ACKNOWLEDGEMENT}))
        self.assertEqual(result["status"], "blocked")
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "prepared")
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0], 0)

    def test_multibatch_boundaries_are_deterministic_and_complete(self) -> None:
        request = self._request(batch_size=2)
        preview = AssetIdentityBackfillExecutor().preview(request)
        self.assertEqual(preview["candidate_count"], 3)
        self.assertEqual(preview["expected_batch_count"], 2)
        result = AssetIdentityBackfillExecutor().apply(request.__class__(**{**request.__dict__, "apply": True, "preview_digest": preview["preview_digest"], "acknowledgement": BACKFILL_ACKNOWLEDGEMENT}))
        self.assertEqual(result["status"], "complete")
        with closing(sqlite3.connect(self.path)) as conn:
            batches = conn.execute("SELECT checkpoint_type,batch_number FROM guarded_operation_checkpoints WHERE checkpoint_type IN ('prepared','committed') ORDER BY sequence_number").fetchall()
        self.assertEqual(batches, [("prepared", 1), ("committed", 1), ("prepared", 2), ("committed", 2)])

    def test_indeterminate_postcommit_observation_is_reported_and_resumable(self) -> None:
        import library_manager.guarded_operation_checkpoint as checkpoint
        preview = AssetIdentityBackfillExecutor().preview(self._request(batch_size=3))
        original = checkpoint._fresh_head_observation
        def unavailable(conn: object, operation_id: str, *, expected_head: tuple[object, ...], previous_head: tuple[object, ...] | None):
            if len(expected_head) > 2 and expected_head[2] == "mapping_applied":
                return "inspection_failed"
            return original(conn, operation_id, expected_head=expected_head, previous_head=previous_head)
        with mock.patch.object(checkpoint, "_fresh_head_observation", side_effect=unavailable):
            result = AssetIdentityBackfillExecutor().apply(self._request(batch_size=3, apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        self.assertEqual(result["status"], "indeterminate")
        self.assertEqual(result["failure_classification"], "postcommit_verification_indeterminate")
        with closing(sqlite3.connect(self.path)) as conn:
            operation_id = str(conn.execute("SELECT operation_id FROM guarded_operations").fetchone()[0])
            self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "mapping_applied")
        resumed = AssetIdentityBackfillExecutor(uuid_factory=lambda: (_ for _ in ()).throw(AssertionError("regenerated after indeterminate"))).resume(self._request(batch_size=3, resume=True, operation_id=operation_id, preview_digest=preview["preview_digest"]))
        self.assertEqual(resumed["status"], "complete")

    def test_failure_before_final_mapping_commit_rolls_back_and_is_indeterminate(self) -> None:
        import library_manager.guarded_operation_checkpoint as checkpoint
        request = self._request(batch_size=3)
        preview = AssetIdentityBackfillExecutor().preview(request)
        original = checkpoint._commit_with_recovery
        def fail_mapping_commit(conn: object, operation_id: str, *, expected_head: tuple[object, ...], previous_head: tuple[object, ...] | None):
            if len(expected_head) > 2 and expected_head[2] == "mapping_applied":
                raise GuardedOperationCommitOutcomeError("commit_outcome_indeterminate")
            return original(conn, operation_id, expected_head=expected_head, previous_head=previous_head)
        with mock.patch.object(checkpoint, "_commit_with_recovery", side_effect=fail_mapping_commit):
            result = AssetIdentityBackfillExecutor().apply(request.__class__(**{**request.__dict__, "apply": True, "preview_digest": preview["preview_digest"], "acknowledgement": BACKFILL_ACKNOWLEDGEMENT}))
        self.assertEqual(result["status"], "indeterminate")
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT head_checkpoint_type FROM guarded_operations").fetchone()[0], "prepared")
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}").fetchone()[0], 0)

    def test_accepted_prepared_uuid_conflict_blocks_without_regeneration(self) -> None:
        preview = AssetIdentityBackfillExecutor().preview(self._request(batch_size=2))
        executor = AssetIdentityBackfillExecutor()
        with mock.patch.object(executor, "_apply_mapping", side_effect=RuntimeError("pause")), self.assertRaisesRegex(RuntimeError, "pause"):
            executor.apply(self._request(batch_size=2, apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        with closing(sqlite3.connect(self.path)) as conn:
            operation_id = str(conn.execute("SELECT operation_id FROM guarded_operations").fetchone()[0])
            payload = conn.execute("SELECT prepared_payload FROM guarded_operation_checkpoints WHERE checkpoint_type='prepared'").fetchone()[0]
            accepted_uuid = parse_prepared_payload(payload)[0][1]
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            from library_manager.asset_identity import insert_asset_identity
            insert_asset_identity(conn, 30, asset_id_factory=lambda: accepted_uuid)
            conn.commit()
        resumed = AssetIdentityBackfillExecutor(uuid_factory=lambda: (_ for _ in ()).throw(AssertionError("regenerated conflicting UUID"))).resume(self._request(batch_size=2, resume=True, operation_id=operation_id, preview_digest=preview["preview_digest"]))
        self.assertEqual(resumed["status"], "blocked")
        self.assertEqual(resumed["failure_classification"], "resume_state_drift")

    def test_resume_rejects_candidate_mapping_and_schema_drift(self) -> None:
        for label in ("candidate", "mapping", "schema"):
            path = self._new_fixture(f"drift_{label}.sqlite")
            request = self._request(database_path=path, batch_size=2)
            preview = AssetIdentityBackfillExecutor().preview(request)
            executor = AssetIdentityBackfillExecutor()
            with mock.patch.object(executor, "_apply_mapping", side_effect=RuntimeError("pause")), self.assertRaisesRegex(RuntimeError, "pause"):
                executor.apply(request.__class__(**{**request.__dict__, "apply": True, "preview_digest": preview["preview_digest"], "acknowledgement": BACKFILL_ACKNOWLEDGEMENT}))
            with closing(sqlite3.connect(path)) as conn:
                operation_id = str(conn.execute("SELECT operation_id FROM guarded_operations").fetchone()[0])
                if label == "candidate":
                    conn.execute("INSERT INTO files(file_id,path) VALUES (?,?)", (40, "d.jpg"))
                elif label == "mapping":
                    conn.execute("PRAGMA foreign_keys=ON")
                    conn.execute("BEGIN IMMEDIATE")
                    from library_manager.asset_identity import insert_asset_identity
                    insert_asset_identity(conn, 30, asset_id_factory=lambda: "00000000-0000-4000-8000-000000000030")
                    conn.commit()
                else:
                    conn.execute("DROP TRIGGER trg_asset_identities_authorize_insert")
                conn.commit()
            resumed = AssetIdentityBackfillExecutor(uuid_factory=lambda: (_ for _ in ()).throw(AssertionError("regenerated during drift"))).resume(request.__class__(**{**request.__dict__, "resume": True, "operation_id": operation_id, "preview_digest": preview["preview_digest"]}))
            self.assertEqual(resumed["status"], "blocked")
            self.assertIn(resumed["failure_classification"], {"resume_state_drift", "schema_drift", "resume_failed"})

    def test_active_operation_states_never_report_registration_ready(self) -> None:
        for state in ("initialized", "prepared", "mapping_applied", "committed"):
            with self.subTest(state=state):
                path = self._new_fixture(f"state_{state}.sqlite")
                request = self._request(database_path=path, batch_size=2)
                preview = AssetIdentityBackfillExecutor().preview(request)
                descriptor = preview["descriptor"]
                identity = str(descriptor["checkpoint_schema"]["database_identity_sha256"])
                operation_id = f"00000000-0000-4000-8000-0000000000{10 + len(state):02d}"
                with closing(sqlite3.connect(path)) as conn:
                    _install_deny_functions(conn)
                    initialize_guarded_operation(conn, operation_id=operation_id, operation_kind=BACKFILL_OPERATION_KIND, protected_scope="asset_identity:uuid_backfill:" + identity[:48], descriptor_sha256=str(preview["preview_digest"]), expected_batch_count=2, provenance="test.operator | synthetic integration test")
                if state in {"prepared", "mapping_applied", "committed"}:
                    payload = encode_prepared_payload(((10, "00000000-0000-4000-8000-000000000010"), (20, "00000000-0000-4000-8000-000000000020")))
                    with closing(sqlite3.connect(path)) as conn:
                        conn.execute("PRAGMA foreign_keys=ON")
                        _install_deny_functions(conn)
                        append_prepared_checkpoint(conn, operation_id=operation_id, batch_number=1, payload=payload, pair_count=2, range_start_file_id=10, range_end_file_id=20, effect_sha256=hashlib.sha256(b"effect").hexdigest())
                        if state in {"mapping_applied", "committed"}:
                            def effect(effect_conn: object) -> int:
                                insert_asset_identity(effect_conn, 10, asset_id_factory=lambda: "00000000-0000-4000-8000-000000000010", assignment_source="legacy_uuid_backfill")
                                insert_asset_identity(effect_conn, 20, asset_id_factory=lambda: "00000000-0000-4000-8000-000000000020", assignment_source="legacy_uuid_backfill")
                                return 2
                            append_mapping_applied_checkpoint(conn, operation_id=operation_id, batch_number=1, prepared_payload_sha256=hashlib.sha256(payload).hexdigest(), effect_sha256=hashlib.sha256(b"effect").hexdigest(), effect=effect, verify_effect=lambda _conn, result: result == 2)
                        if state == "committed":
                            append_committed_checkpoint(conn, operation_id=operation_id, batch_number=1, effect_sha256=hashlib.sha256(b"effect").hexdigest())
                result = AssetIdentityBackfillExecutor().preview(request)
                self.assertEqual(result["status"], "active")
                self.assertFalse(result["registration_ready"])
                self.assertEqual(result["head_checkpoint_type"], state)

    def test_complete_and_abandoned_states_have_explicit_readiness(self) -> None:
        complete_path = self._new_fixture("complete_state.sqlite")
        complete_request = self._request(database_path=complete_path, batch_size=2)
        complete_preview = AssetIdentityBackfillExecutor().preview(complete_request)
        complete_result = AssetIdentityBackfillExecutor().apply(complete_request.__class__(**{
            **complete_request.__dict__,
            "apply": True,
            "preview_digest": complete_preview["preview_digest"],
            "acknowledgement": BACKFILL_ACKNOWLEDGEMENT,
        }))
        self.assertEqual(complete_result["status"], "complete")
        with closing(sqlite3.connect(complete_path)) as conn:
            conn.execute("INSERT INTO files(file_id,path) VALUES (40,'new.jpg')")
            conn.commit()
        drifted_complete = AssetIdentityBackfillExecutor().preview(complete_request)
        self.assertEqual(drifted_complete["status"], "blocked")
        self.assertFalse(drifted_complete["registration_ready"])
        self.assertEqual(drifted_complete["failure_classification"], "coverage_incomplete")

        path = self._new_fixture("terminal_states.sqlite")
        request = self._request(database_path=path, batch_size=2)
        preview = AssetIdentityBackfillExecutor().preview(request)
        descriptor = preview["descriptor"]
        identity = str(descriptor["checkpoint_schema"]["database_identity_sha256"])
        with closing(sqlite3.connect(path)) as conn:
            op = "00000000-0000-4000-8000-000000000111"
            initialize_guarded_operation(conn, operation_id=op, operation_kind=BACKFILL_OPERATION_KIND, protected_scope="asset_identity:uuid_backfill:" + identity[:48], descriptor_sha256=str(preview["preview_digest"]), expected_batch_count=2, provenance="test.operator | synthetic integration test")
            abandon_guarded_operation(conn, operation_id=op, administrative_provenance="test.admin", administrative_reason="synthetic abandonment")
        abandoned = AssetIdentityBackfillExecutor().preview(request)
        self.assertEqual(abandoned["status"], "blocked")
        self.assertFalse(abandoned["registration_ready"])
        self.assertEqual(abandoned["failure_classification"], "operation_abandoned")

    def test_completion_predicate_blocks_before_lock_and_holds_lock(self) -> None:
        path = self._new_fixture("completion_races.sqlite")
        request = self._request(database_path=path, batch_size=3)
        preview = AssetIdentityBackfillExecutor().preview(request)
        executor = AssetIdentityBackfillExecutor()
        original_complete = backfill_module.complete_guarded_operation
        def insert_before_lock(*args: object, **kwargs: object):
            with closing(sqlite3.connect(path)) as other:
                other.execute("INSERT INTO files(file_id,path) VALUES (40,'new.jpg')")
                other.commit()
            return original_complete(*args, **kwargs)
        with mock.patch.object(backfill_module, "complete_guarded_operation", side_effect=insert_before_lock):
            result = executor.apply(self._request(database_path=path, batch_size=3, apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        self.assertEqual(result["status"], "blocked")
        self.assertIn(result["failure_classification"], {"coverage_incomplete", "backfill_apply_failed", "relevant_database_drift"})
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("SELECT lifecycle FROM guarded_operations").fetchone()[0], "active")

        path = self._new_fixture("completion_lock.sqlite")
        request = self._request(database_path=path, batch_size=3)
        preview = AssetIdentityBackfillExecutor().preview(request)
        entered = threading.Event(); attempting = threading.Event(); committed = threading.Event(); release = threading.Event(); observed: list[str] = []
        executor = AssetIdentityBackfillExecutor()
        original_predicate = executor._verify_completion_predicate
        def paused(read_conn: object, operation_id: str, *, deadline: float | None = None) -> bool:
            entered.set(); self.assertTrue(attempting.wait(2)); self.assertFalse(committed.wait(.25)); release.set()
            return original_predicate(read_conn, operation_id, deadline=deadline)
        def competing_writer() -> None:
            self.assertTrue(entered.wait(2))
            with closing(sqlite3.connect(path, timeout=3)) as other:
                attempting.set(); other.execute("INSERT INTO files(file_id,path) VALUES (40,'new.jpg')"); other.commit(); observed.append(str(other.execute("SELECT lifecycle FROM guarded_operations").fetchone()[0])); committed.set()
        worker = threading.Thread(target=competing_writer); worker.start()
        with mock.patch.object(executor, "_verify_completion_predicate", side_effect=paused):
            result = executor.apply(self._request(database_path=path, batch_size=3, apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        release.set(); worker.join(3)
        self.assertEqual(result["status"], "complete"); self.assertEqual(observed, ["complete"]); self.assertTrue(committed.is_set())

    def test_active_mapping_applied_reentry_uses_durable_head(self) -> None:
        preview = AssetIdentityBackfillExecutor().preview(self._request(batch_size=3))
        executor = AssetIdentityBackfillExecutor()
        with mock.patch.object(executor, "_apply_mapping", side_effect=RuntimeError("pause after prepared")), self.assertRaisesRegex(RuntimeError, "pause"):
            executor.apply(self._request(batch_size=3, apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        with closing(sqlite3.connect(self.path)) as conn:
            operation_id = str(conn.execute("SELECT operation_id FROM guarded_operations").fetchone()[0])
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            _install_deny_functions(conn)
            payload = conn.execute("SELECT prepared_payload FROM guarded_operation_checkpoints WHERE checkpoint_type='prepared'").fetchone()[0]
            pairs = parse_prepared_payload(payload)
            def effect(effect_conn: object) -> int:
                for file_id, asset_id in pairs:
                    insert_asset_identity(effect_conn, file_id, asset_id_factory=lambda asset_id=asset_id: asset_id, assignment_source="legacy_uuid_backfill")
                return len(pairs)
            append_mapping_applied_checkpoint(conn, operation_id=operation_id, batch_number=1, prepared_payload_sha256=hashlib.sha256(payload).hexdigest(), effect_sha256=backfill_module.mapping_effect_sha256(pairs), effect=effect, verify_effect=lambda _conn, result: result == len(pairs))
        result = AssetIdentityBackfillExecutor(uuid_factory=lambda: (_ for _ in ()).throw(AssertionError("regenerated"))).apply(self._request(batch_size=3, apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT))
        self.assertEqual(result["status"], "complete")

    def test_one_absolute_deadline_is_forwarded_to_guarded_stages(self) -> None:
        preview = AssetIdentityBackfillExecutor().preview(self._request(batch_size=3, timeout_seconds=10))
        observed: list[float] = []
        executor = AssetIdentityBackfillExecutor()
        functions = ("initialize_guarded_operation", "append_prepared_checkpoint", "append_mapping_applied_checkpoint", "append_committed_checkpoint", "complete_guarded_operation")
        patches = []
        for name in functions:
            original = getattr(backfill_module, name)
            def wrapper(*args: object, _original=original, **kwargs: object):
                if "deadline" in kwargs:
                    observed.append(float(kwargs["deadline"]))
                return _original(*args, **kwargs)
            patches.append(mock.patch.object(backfill_module, name, side_effect=wrapper))
        for patcher in patches:
            patcher.start()
        try:
            result = executor.apply(self._request(batch_size=3, apply=True, preview_digest=preview["preview_digest"], acknowledgement=BACKFILL_ACKNOWLEDGEMENT, timeout_seconds=10))
        finally:
            for patcher in patches:
                patcher.stop()
        self.assertEqual(result["status"], "complete")
        self.assertTrue(observed); self.assertEqual(len(set(observed)), 1)

    def test_expired_absolute_deadline_stops_before_next_local_stage(self) -> None:
        preview = AssetIdentityBackfillExecutor().preview(self._request(timeout_seconds=1))
        self.assertEqual(preview["status"], "preview")
        now = [time.monotonic()]
        executor = AssetIdentityBackfillExecutor(clock=lambda: now[0])
        original_generate = executor._generate_pairs

        def expire_before_generation(*args: object, **kwargs: object):
            now[0] += 2.0
            return original_generate(*args, **kwargs)  # type: ignore[misc]

        with mock.patch.object(executor, "_generate_pairs", side_effect=expire_before_generation):
            result = executor.apply(self._request(
                apply=True,
                preview_digest=preview["preview_digest"],
                acknowledgement=BACKFILL_ACKNOWLEDGEMENT,
                timeout_seconds=1,
            ))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["failure_classification"], "deadline_exceeded")
        with closing(sqlite3.connect(self.path)) as conn:
            operation = conn.execute("SELECT lifecycle, head_checkpoint_type FROM guarded_operations").fetchone()
            self.assertEqual(tuple(operation), ("active", "initialized"))
