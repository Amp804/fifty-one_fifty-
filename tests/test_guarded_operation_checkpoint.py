from __future__ import annotations

from contextlib import closing
import hashlib
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock

import library_manager.guarded_operation_checkpoint as checkpoint
from library_manager.guarded_operation_checkpoint import (
    CHECKPOINTS_TABLE,
    INSTALLATION_TABLE,
    OPERATIONS_TABLE,
    GuardedOperationCheckpointError,
    GuardedOperationSchemaError,
    GuardedOperationTempTriggerError,
    abandon_guarded_operation,
    append_committed_checkpoint,
    append_mapping_applied_checkpoint,
    append_prepared_checkpoint,
    complete_guarded_operation,
    database_identity_sha256,
    initialize_guarded_operation,
    inspect_guarded_operation,
    inspect_guarded_operation_checkpoint_schema_connection,
    install_guarded_operation_checkpoint_schema,
    retrieve_prepared_payload,
    verify_guarded_operation_chain,
)


class GuardedOperationCheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "checkpoint.sqlite"
        self.digest = hashlib.sha256(b"test effect").hexdigest()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _connection(self, path: Path | None = None) -> sqlite3.Connection:
        return sqlite3.connect(path or self.path)

    @staticmethod
    def _operation_id(value: int) -> str:
        return f"00000000-0000-4000-8000-{value:012x}"

    def _install(self, conn: sqlite3.Connection) -> None:
        self.assertTrue(install_guarded_operation_checkpoint_schema(conn)["schema_ready"])
        conn.execute(
            "CREATE TABLE synthetic_mapping_effects("
            "operation_id TEXT NOT NULL, batch_number INTEGER NOT NULL, "
            "effect_value TEXT NOT NULL, "
            "PRIMARY KEY(operation_id, batch_number))"
        )
        conn.commit()

    def _initialize(self, conn: sqlite3.Connection, value: int = 1, *, scope: str = "asset_identity:all", batches: int = 1) -> str:
        operation_id = self._operation_id(value)
        initialize_guarded_operation(
            conn,
            operation_id=operation_id,
            operation_kind="uuid_backfill",
            protected_scope=scope,
            descriptor_sha256=self.digest,
            expected_batch_count=batches,
            provenance="test.operator",
            created_at="2026-08-26T12:00:00.000Z",
        )
        return operation_id

    def _prepared(self, conn: sqlite3.Connection, operation_id: str, batch: int = 1) -> bytes:
        payload = f"guarded-operation-mapping-effect.v1\n{batch}\tuuid\n".encode()
        append_prepared_checkpoint(
            conn, operation_id=operation_id, batch_number=batch, payload=payload,
            pair_count=1, range_start_file_id=batch, range_end_file_id=batch,
            effect_sha256=hashlib.sha256(payload).hexdigest(),
            recorded_at=f"2026-08-26T12:00:0{batch}.000Z",
        )
        return payload

    def _commit_batch(self, conn: sqlite3.Connection, operation_id: str, batch: int = 1) -> None:
        payload = self._prepared(conn, operation_id, batch)
        self._mapping_applied(conn, operation_id, batch, payload)
        append_committed_checkpoint(conn, operation_id=operation_id, batch_number=batch, effect_sha256=self.digest)

    def _mapping_applied(
        self,
        conn: sqlite3.Connection,
        operation_id: str,
        batch: int,
        payload: bytes,
    ) -> dict[str, object]:
        def effect(effect_conn):
            effect_conn.execute(
                "INSERT INTO synthetic_mapping_effects "
                "(operation_id, batch_number, effect_value) VALUES (?, ?, ?)",
                (operation_id, batch, f"effect-{batch}"),
            )
            return f"effect-{batch}"

        def verify(effect_conn, result):
            return (
                result == f"effect-{batch}"
                and effect_conn.execute(
                    "SELECT effect_value FROM synthetic_mapping_effects "
                    "WHERE operation_id=? AND batch_number=?",
                    (operation_id, batch),
                ).fetchone()
                == (f"effect-{batch}",)
            )

        return append_mapping_applied_checkpoint(
            conn,
            operation_id=operation_id,
            batch_number=batch,
            prepared_payload_sha256=hashlib.sha256(payload).hexdigest(),
            effect_sha256=self.digest,
            effect=effect,
            verify_effect=verify,
        )

    def _committed_operation(
        self,
        path: Path,
        value: int,
    ) -> tuple[sqlite3.Connection, str]:
        conn = self._connection(path)
        self._install(conn)
        operation_id = self._initialize(conn, value)
        self._commit_batch(conn, operation_id)
        return conn, operation_id

    @staticmethod
    def _rewrite_checkpoint(
        conn: sqlite3.Connection,
        operation_id: str,
        sequence: int,
        **changes: object,
    ) -> None:
        row = conn.execute(
            f"SELECT sequence_number, checkpoint_type, batch_number, "
            f"previous_checkpoint_sha256, descriptor_sha256, "
            f"database_identity_sha256, pair_count, range_start_file_id, "
            f"range_end_file_id, prepared_payload_sha256, prepared_payload, "
            f"prepared_payload_length, effect_sha256, "
            f"confirmation_evidence_sha256, recovery_material, "
            f"recovery_material_sha256, recovery_material_length, "
            f"administrative_provenance, administrative_reason, recorded_at "
            f"FROM {CHECKPOINTS_TABLE} WHERE operation_id=? "
            f"AND sequence_number=?",
            (operation_id, sequence),
        ).fetchone()
        assert row is not None
        names = (
            "sequence_number", "checkpoint_type", "batch_number",
            "previous_checkpoint_sha256", "descriptor_sha256",
            "database_identity_sha256", "pair_count", "range_start_file_id",
            "range_end_file_id", "prepared_payload_sha256",
            "prepared_payload", "prepared_payload_length", "effect_sha256",
            "confirmation_evidence_sha256", "recovery_material",
            "recovery_material_sha256", "recovery_material_length",
            "administrative_provenance", "administrative_reason", "recorded_at",
        )
        values = dict(zip(names, row))
        values.update(changes)
        body_values = {name: values[name] for name in names if name != "prepared_payload" and name != "recovery_material"}
        body_values["operation_id"] = operation_id
        body = checkpoint._checkpoint_body(body_values)
        checkpoint_hash = hashlib.sha256(body).hexdigest()
        conn.execute(f"DROP TRIGGER {checkpoint.CHECKPOINT_UPDATE_TRIGGER}")
        conn.execute(f"DROP TRIGGER {checkpoint.OPERATION_UPDATE_TRIGGER}")
        assignments = ", ".join(f"{name}=?" for name in changes)
        parameters = [changes[name] for name in changes]
        parameters.extend((body, checkpoint_hash, operation_id, sequence))
        conn.execute(
            f"UPDATE {CHECKPOINTS_TABLE} SET {assignments}, "
            "canonical_body=?, checkpoint_sha256=? "
            "WHERE operation_id=? AND sequence_number=?",
            parameters,
        )
        head = conn.execute(
            f"SELECT head_sequence FROM {OPERATIONS_TABLE} WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        if head == (sequence,):
            conn.execute(
                f"UPDATE {OPERATIONS_TABLE} SET head_checkpoint_type=?, "
                "head_batch_number=?, head_checkpoint_sha256=? "
                "WHERE operation_id=?",
                (
                    values["checkpoint_type"], values["batch_number"],
                    checkpoint_hash, operation_id,
                ),
            )
        conn.execute(checkpoint.CHECKPOINT_UPDATE_TRIGGER_SQL)
        conn.execute(checkpoint.OPERATION_UPDATE_TRIGGER_SQL)
        conn.commit()

    def test_installation_identity_is_immutable_and_copy_stable(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            facts = inspect_guarded_operation_checkpoint_schema_connection(conn)
            instance_id = facts["database_instance_id"]
            self.assertEqual(facts["database_identity_sha256"], database_identity_sha256(instance_id))
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(f"UPDATE {INSTALLATION_TABLE} SET installed_at='2026-08-26T00:00:00.000Z'")
            conn.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(f"DELETE FROM {INSTALLATION_TABLE}")
            conn.rollback()
        copied = Path(self.tmp.name) / "copy.sqlite"
        shutil.copy2(self.path, copied)
        with closing(self._connection(copied)) as conn:
            self.assertEqual(inspect_guarded_operation_checkpoint_schema_connection(conn)["database_instance_id"], instance_id)
        fresh = Path(self.tmp.name) / "fresh.sqlite"
        with closing(self._connection(fresh)) as conn:
            self._install(conn)
            self.assertNotEqual(inspect_guarded_operation_checkpoint_schema_connection(conn)["database_instance_id"], instance_id)

    def test_schema_inspector_rejects_altered_trigger_and_raw_dml(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            conn.execute("DROP TRIGGER trg_guarded_operations_authorize_insert")
            conn.execute("CREATE TRIGGER trg_guarded_operations_authorize_insert BEFORE INSERT ON guarded_operations BEGIN SELECT 1; END")
            self.assertFalse(inspect_guarded_operation_checkpoint_schema_connection(conn)["schema_ready"])
        altered = Path(self.tmp.name) / "raw.sqlite"
        with closing(self._connection(altered)) as conn:
            self._install(conn)
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(f"INSERT INTO {OPERATIONS_TABLE}(operation_id) VALUES (?)", (self._operation_id(1),))
            conn.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(f"INSERT INTO {CHECKPOINTS_TABLE}(operation_id, sequence_number, checkpoint_type, batch_number, previous_checkpoint_sha256, descriptor_sha256, database_identity_sha256, effect_sha256, recorded_at, canonical_body, checkpoint_sha256, schema_version) VALUES (?, 1, 'complete', 0, ?, ?, ?, ?, '2026-08-26T00:00:00.000Z', x'5b5d', ?, 1)", (self._operation_id(2), self.digest, self.digest, self.digest, self.digest, self.digest))
            conn.rollback()

    def test_initialization_scope_exclusivity_and_terminal_release(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn)
            with self.assertRaises(sqlite3.IntegrityError):
                self._initialize(conn, 2)
            self.assertEqual(self._initialize(conn, 3, scope="asset_identity:other"), self._operation_id(3))
            abandon_guarded_operation(conn, operation_id=operation_id, administrative_provenance="test.admin", administrative_reason="release clean scope")
            self.assertEqual(self._initialize(conn, 4), self._operation_id(4))

    def test_prepared_payload_is_exact_recoverable_after_reopen(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn)
            payload = self._prepared(conn, operation_id)
            self.assertEqual(retrieve_prepared_payload(conn, operation_id=operation_id, batch_number=1), payload)
        with closing(self._connection()) as reopened:
            self.assertEqual(retrieve_prepared_payload(reopened, operation_id=operation_id, batch_number=1), payload)
            self.assertTrue(verify_guarded_operation_chain(reopened, operation_id))

    def test_trusted_schema_is_restored_and_raw_append_only_dml_is_denied(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            conn.execute("PRAGMA trusted_schema=OFF")
            operation_id = self._initialize(conn)
            self.assertEqual(conn.execute("PRAGMA trusted_schema").fetchone()[0], 0)
            self._prepared(conn, operation_id)
            self.assertEqual(conn.execute("PRAGMA trusted_schema").fetchone()[0], 0)
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(f"UPDATE {OPERATIONS_TABLE} SET head_sequence=99 WHERE operation_id=?", (operation_id,))
            conn.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(f"UPDATE {CHECKPOINTS_TABLE} SET batch_number=99 WHERE operation_id=?", (operation_id,))
            conn.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(f"DELETE FROM {CHECKPOINTS_TABLE} WHERE operation_id=?", (operation_id,))
            conn.rollback()

    def test_second_batch_and_committed_boundary_abandonment(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn, batches=2)
            self._commit_batch(conn, operation_id, 1)
            self._commit_batch(conn, operation_id, 2)
            abandoned = abandon_guarded_operation(
                conn, operation_id=operation_id,
                administrative_provenance="test.admin",
                administrative_reason="operator deliberately superseded clean operation",
            )
            self.assertEqual(abandoned["lifecycle"], "abandoned")
            self.assertTrue(abandoned["chain_valid"])

    def test_transition_validation_and_atomic_head(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn)
            with self.assertRaises(GuardedOperationCheckpointError):
                append_committed_checkpoint(conn, operation_id=operation_id, batch_number=1, effect_sha256=self.digest)
            self.assertEqual(inspect_guarded_operation(conn, operation_id)["head_sequence"], 0)
            payload = self._prepared(conn, operation_id)
            with self.assertRaises(GuardedOperationCheckpointError):
                self._mapping_applied(conn, operation_id, 2, payload)
            self._mapping_applied(conn, operation_id, 1, payload)
            append_committed_checkpoint(conn, operation_id=operation_id, batch_number=1, effect_sha256=self.digest)
            complete_guarded_operation(conn, operation_id=operation_id, effect_sha256=self.digest)
            self.assertEqual(inspect_guarded_operation(conn, operation_id)["lifecycle"], "complete")
            with self.assertRaises(GuardedOperationCheckpointError):
                self._prepared(conn, operation_id)
            self.assertTrue(verify_guarded_operation_chain(conn, operation_id))

    def test_abandonment_rejects_dirty_recovery_boundaries(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn)
            self._prepared(conn, operation_id)
            with self.assertRaises(GuardedOperationCheckpointError):
                abandon_guarded_operation(conn, operation_id=operation_id, administrative_provenance="test.admin", administrative_reason="dirty boundary must remain active")
            self.assertEqual(inspect_guarded_operation(conn, operation_id)["lifecycle"], "active")

    def test_temp_trigger_interference_is_rejected_before_write(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn)
            conn.execute(f"CREATE TEMP TRIGGER temp_ignore BEFORE INSERT ON main.{CHECKPOINTS_TABLE} BEGIN SELECT RAISE(IGNORE); END")
            with self.assertRaises(GuardedOperationTempTriggerError):
                self._prepared(conn, operation_id)
            self.assertEqual(inspect_guarded_operation(conn, operation_id)["head_sequence"], 0)

    def test_chain_mismatch_is_detected_without_repair(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn)
            self._prepared(conn, operation_id)
            conn.execute("DROP TRIGGER trg_guarded_operations_authorize_update")
            conn.execute(f"UPDATE {OPERATIONS_TABLE} SET head_checkpoint_sha256=? WHERE operation_id=?", (self.digest, operation_id))
            conn.commit()
            with self.assertRaises(GuardedOperationSchemaError):
                verify_guarded_operation_chain(conn, operation_id)

    def test_prepared_requires_exact_predecessor_and_complete_coverage(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn, batches=2)
            payload1 = self._prepared(conn, operation_id, 1)
            for duplicate_batch in (1, 2):
                with self.subTest(after_prepared=duplicate_batch):
                    with self.assertRaises(GuardedOperationCheckpointError):
                        self._prepared(conn, operation_id, duplicate_batch)
            with self.assertRaises(GuardedOperationCheckpointError):
                complete_guarded_operation(
                    conn, operation_id=operation_id, effect_sha256=self.digest
                )
            self._mapping_applied(conn, operation_id, 1, payload1)
            append_committed_checkpoint(
                conn, operation_id=operation_id, batch_number=1,
                effect_sha256=self.digest,
            )
            with self.assertRaises(GuardedOperationCheckpointError):
                self._prepared(conn, operation_id, 3)
            payload2 = self._prepared(conn, operation_id, 2)
            self._mapping_applied(conn, operation_id, 2, payload2)
            append_committed_checkpoint(
                conn, operation_id=operation_id, batch_number=2,
                effect_sha256=self.digest,
            )
            completed = complete_guarded_operation(
                conn, operation_id=operation_id, effect_sha256=self.digest
            )
            self.assertEqual(completed["lifecycle"], "complete")
            self.assertTrue(completed["chain_valid"])

    def test_prepared_batch_uniqueness_and_retrieval_cardinality(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn)
            self._prepared(conn, operation_id)
            conn.execute(
                f"DROP TRIGGER {checkpoint.CHECKPOINT_INSERT_TRIGGER}"
            )
            columns = [
                str(row[1])
                for row in conn.execute(
                    f"PRAGMA main.table_info({CHECKPOINTS_TABLE})"
                ).fetchall()
            ]
            selected = ["99" if name == "sequence_number" else name for name in columns]
            duplicate_sql = (
                f"INSERT INTO {CHECKPOINTS_TABLE} ({', '.join(columns)}) "
                f"SELECT {', '.join(selected)} FROM {CHECKPOINTS_TABLE} "
                "WHERE operation_id=? AND sequence_number=1"
            )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "UNIQUE"):
                conn.execute(duplicate_sql, (operation_id,))
            conn.rollback()

            conn.execute("DROP INDEX ux_guarded_checkpoints_prepared_batch")
            conn.execute(duplicate_sql, (operation_id,))
            conn.commit()
            with mock.patch.object(
                checkpoint,
                "require_guarded_operation_checkpoint_schema",
                return_value={},
            ):
                with self.assertRaisesRegex(
                    GuardedOperationCheckpointError, "cardinality is corrupt"
                ):
                    retrieve_prepared_payload(
                        conn, operation_id=operation_id, batch_number=1
                    )

    def test_mapping_effect_and_checkpoint_commit_atomically(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn)
            payload = self._prepared(conn, operation_id)
            result = self._mapping_applied(conn, operation_id, 1, payload)
            self.assertEqual(result["head_checkpoint_type"], "mapping_applied")
        with closing(self._connection()) as reopened:
            self.assertEqual(
                reopened.execute(
                    "SELECT effect_value FROM synthetic_mapping_effects "
                    "WHERE operation_id=? AND batch_number=1",
                    (operation_id,),
                ).fetchone(),
                ("effect-1",),
            )
            self.assertEqual(
                inspect_guarded_operation(reopened, operation_id)[
                    "head_checkpoint_type"
                ],
                "mapping_applied",
            )

    def test_mapping_effect_classifier_rejects_leading_transaction_comments(self) -> None:
        rejected = (
            "COMMIT",
            " \tCOMMIT",
            "-- one comment\nCOMMIT",
            "-- first\n-- second\nCOMMIT",
            "/* one comment */ COMMIT",
            "/* first */ -- second\nROLLBACK",
            "-- comment\nBEGIN",
            "/* comment */ SAVEPOINT guarded_effect",
            "; /* comment */ RELEASE guarded_effect",
        )
        for sql in rejected:
            with self.subTest(sql=sql):
                with self.assertRaises(GuardedOperationCheckpointError):
                    checkpoint.GuardedEffectConnection._require_effect_sql(sql)
        for sql in (
            "/* leading comment */ INSERT INTO synthetic_mapping_effects(effect_value) VALUES('allowed')",
            "INSERT INTO synthetic_mapping_effects(effect_value) VALUES('-- not a comment')",
            "INSERT INTO synthetic_mapping_effects(effect_value) VALUES('/* not a comment */')",
        ):
            with self.subTest(sql=sql):
                checkpoint.GuardedEffectConnection._require_effect_sql(sql)

    def test_mapping_effect_failures_roll_back_every_transition_part(self) -> None:
        cases = (
            "effect", "checkpoint", "head", "postcondition", "commit_sql",
            "comment_commit",
        )
        for case_index, case in enumerate(cases, start=1):
            with self.subTest(case=case):
                path = Path(self.tmp.name) / f"mapping-{case}.sqlite"
                with closing(self._connection(path)) as conn:
                    self._install(conn)
                    operation_id = self._operation_id(case_index)
                    initialize_guarded_operation(
                        conn,
                        operation_id=operation_id,
                        operation_kind="uuid_backfill",
                        protected_scope=f"scope:{case}",
                        descriptor_sha256=self.digest,
                        expected_batch_count=1,
                        provenance="test.operator",
                    )
                    payload = self._prepared(conn, operation_id)

                    def effect(effect_conn):
                        effect_conn.execute(
                            "INSERT INTO synthetic_mapping_effects VALUES (?, 1, ?)",
                            (operation_id, case),
                        )
                        if case == "effect":
                            raise RuntimeError("synthetic effect failure")
                        if case == "commit_sql":
                            effect_conn.execute("COMMIT")
                        if case == "comment_commit":
                            effect_conn.execute("-- comment-prefixed transaction control\nCOMMIT")
                        return case

                    def verify(_effect_conn, _result):
                        return case != "postcondition"

                    original = checkpoint._execute_exact

                    def execute_exact(*args, **kwargs):
                        function = args[1]
                        if case == "checkpoint" and function == checkpoint._CHECKPOINT_FUNCTION:
                            raise RuntimeError("synthetic checkpoint failure")
                        if case == "head" and function == checkpoint._HEAD_FUNCTION:
                            raise RuntimeError("synthetic head failure")
                        return original(*args, **kwargs)

                    with mock.patch.object(
                        checkpoint, "_execute_exact", side_effect=execute_exact
                    ):
                        with self.assertRaises(Exception):
                            append_mapping_applied_checkpoint(
                                conn,
                                operation_id=operation_id,
                                batch_number=1,
                                prepared_payload_sha256=hashlib.sha256(payload).hexdigest(),
                                effect_sha256=self.digest,
                                effect=effect,
                                verify_effect=verify,
                            )
                with closing(self._connection(path)) as reopened:
                    self.assertEqual(
                        reopened.execute(
                            "SELECT COUNT(*) FROM synthetic_mapping_effects"
                        ).fetchone()[0],
                        0,
                    )
                    state = inspect_guarded_operation(reopened, operation_id)
                    self.assertEqual(state["head_checkpoint_type"], "prepared")
                    self.assertEqual(state["head_sequence"], 1)
                    self.assertEqual(
                        reopened.execute(
                            f"SELECT COUNT(*) FROM {CHECKPOINTS_TABLE} "
                            "WHERE operation_id=?",
                            (operation_id,),
                        ).fetchone()[0],
                        1,
                    )

    def test_writer_held_initialization_precondition_contract(self) -> None:
        cases = ("true", "false", "raises", "transaction_control", "mutation")
        for index, case in enumerate(cases, start=40):
            with self.subTest(case=case):
                path = Path(self.tmp.name) / f"initialize-precondition-{case}.sqlite"
                with closing(self._connection(path)) as conn:
                    self._install(conn)
                    conn.execute("PRAGMA busy_timeout=3210")

                    def predicate(read_conn):
                        self.assertTrue(read_conn.in_transaction)
                        self.assertEqual(read_conn.execute("SELECT 1").fetchone(), (1,))
                        if case == "false":
                            return False
                        if case == "raises":
                            raise RuntimeError("synthetic predicate failure")
                        if case == "transaction_control":
                            read_conn.execute("/* guarded */ COMMIT")
                        if case == "mutation":
                            read_conn.execute("INSERT INTO synthetic_mapping_effects VALUES ('x', 1, 'x')")
                        return True

                    arguments = dict(
                        operation_id=self._operation_id(index),
                        operation_kind="uuid_backfill",
                        protected_scope=f"precondition:{case}",
                        descriptor_sha256=self.digest,
                        expected_batch_count=1,
                        provenance="test.operator",
                        precondition=predicate,
                    )
                    if case == "true":
                        result = initialize_guarded_operation(conn, **arguments)
                        self.assertEqual(result["head_checkpoint_type"], "initialized")
                    else:
                        with self.assertRaises(Exception):
                            initialize_guarded_operation(conn, **arguments)
                    expected = 1 if case == "true" else 0
                    self.assertEqual(
                        conn.execute(f"SELECT COUNT(*) FROM {OPERATIONS_TABLE}").fetchone()[0],
                        expected,
                    )
                    self.assertEqual(
                        conn.execute("PRAGMA busy_timeout").fetchone(), (3210,)
                    )

    def test_initialization_precondition_holds_writer_exclusion(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
        predicate_entered = threading.Event()
        writer_attempting = threading.Event()
        writer_committed = threading.Event()
        writer_observed_operation: list[int] = []

        def second_writer() -> None:
            self.assertTrue(predicate_entered.wait(2))
            with closing(self._connection()) as other:
                writer_attempting.set()
                other.execute(
                    "INSERT INTO synthetic_mapping_effects VALUES ('other', 1, 'after')"
                )
                writer_observed_operation.append(
                    int(
                        other.execute(
                            f"SELECT COUNT(*) FROM {OPERATIONS_TABLE}"
                        ).fetchone()[0]
                    )
                )
                other.commit()
                writer_committed.set()

        worker = threading.Thread(target=second_writer)
        worker.start()
        with closing(self._connection()) as conn:
            def predicate(read_conn):
                self.assertTrue(read_conn.in_transaction)
                predicate_entered.set()
                self.assertTrue(writer_attempting.wait(2))
                self.assertFalse(writer_committed.wait(0.2))
                return True

            result = initialize_guarded_operation(
                conn,
                operation_id=self._operation_id(46),
                operation_kind="uuid_backfill",
                protected_scope="precondition:concurrent",
                descriptor_sha256=self.digest,
                expected_batch_count=1,
                provenance="test.operator",
                precondition=predicate,
            )
            self.assertEqual(result["head_checkpoint_type"], "initialized")
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(writer_committed.is_set())
        self.assertEqual(writer_observed_operation, [1])

    def test_initialization_precondition_can_use_external_observer(self) -> None:
        with closing(self._connection()) as setup:
            self._install(setup)
            setup.execute(
                "CREATE TABLE external_observation(singleton INTEGER PRIMARY KEY, value INTEGER)"
            )
            setup.execute("INSERT INTO external_observation VALUES (1, 0)")
            setup.commit()
        with closing(self._connection()) as observer:
            before = int(
                observer.execute(
                    "SELECT value FROM external_observation WHERE singleton=1"
                ).fetchone()[0]
            )
            with closing(self._connection()) as other:
                other.execute("UPDATE external_observation SET value=1 WHERE singleton=1")
                other.commit()
            with closing(self._connection()) as conn:
                with self.assertRaises(checkpoint.GuardedOperationPreconditionError):
                    initialize_guarded_operation(
                        conn,
                        operation_id=self._operation_id(47),
                        operation_kind="uuid_backfill",
                        protected_scope="precondition:external-observer",
                        descriptor_sha256=self.digest,
                        expected_batch_count=1,
                        provenance="test.operator",
                        precondition=lambda _read_conn: int(
                            observer.execute(
                                "SELECT value FROM external_observation WHERE singleton=1"
                            ).fetchone()[0]
                        ) == before,
                    )
                self.assertEqual(
                    conn.execute(f"SELECT COUNT(*) FROM {OPERATIONS_TABLE}").fetchone()[0],
                    0,
                )

    def test_writer_held_completion_predicate_contract_and_rollback(self) -> None:
        cases = ("true", "false", "raises", "transaction_control", "mutation", "checkpoint")
        for index, case in enumerate(cases, start=50):
            with self.subTest(case=case):
                path = Path(self.tmp.name) / f"complete-predicate-{case}.sqlite"
                conn, operation_id = self._committed_operation(path, index)
                with closing(conn):
                    conn.execute("PRAGMA busy_timeout=3211")
                    predicate_called = {"value": False}

                    def predicate(read_conn):
                        predicate_called["value"] = True
                        self.assertTrue(read_conn.in_transaction)
                        self.assertEqual(
                            read_conn.execute(
                                f"SELECT head_checkpoint_type FROM {OPERATIONS_TABLE} WHERE operation_id=?",
                                (operation_id,),
                            ).fetchone(),
                            ("committed",),
                        )
                        if case == "false":
                            return False
                        if case == "raises":
                            raise RuntimeError("synthetic terminal predicate failure")
                        if case == "transaction_control":
                            read_conn.execute("-- guarded\nROLLBACK")
                        if case == "mutation":
                            read_conn.execute("DELETE FROM synthetic_mapping_effects")
                        return True

                    original = checkpoint._execute_exact

                    def execute_exact(*args, **kwargs):
                        if case == "checkpoint" and args[1] == checkpoint._CHECKPOINT_FUNCTION:
                            raise RuntimeError("synthetic complete checkpoint failure")
                        return original(*args, **kwargs)

                    with mock.patch.object(
                        checkpoint, "_execute_exact", side_effect=execute_exact
                    ):
                        if case == "true":
                            result = complete_guarded_operation(
                                conn,
                                operation_id=operation_id,
                                effect_sha256=self.digest,
                                terminal_predicate=predicate,
                            )
                            self.assertEqual(result["lifecycle"], "complete")
                        else:
                            with self.assertRaises(Exception):
                                complete_guarded_operation(
                                    conn,
                                    operation_id=operation_id,
                                    effect_sha256=self.digest,
                                    terminal_predicate=predicate,
                                )
                    self.assertTrue(predicate_called["value"])
                    state = inspect_guarded_operation(conn, operation_id)
                    self.assertEqual(
                        state["lifecycle"], "complete" if case == "true" else "active"
                    )
                    self.assertEqual(
                        state["head_checkpoint_type"],
                        "complete" if case == "true" else "committed",
                    )
                    self.assertEqual(
                        conn.execute("PRAGMA busy_timeout").fetchone(), (3211,)
                    )

    def test_completion_predicate_holds_writer_exclusion(self) -> None:
        conn, operation_id = self._committed_operation(self.path, 60)
        predicate_entered = threading.Event()
        writer_attempting = threading.Event()
        writer_committed = threading.Event()
        writer_observed_lifecycle: list[str] = []

        def second_writer() -> None:
            self.assertTrue(predicate_entered.wait(2))
            with closing(self._connection()) as other:
                writer_attempting.set()
                other.execute(
                    "INSERT INTO synthetic_mapping_effects VALUES ('other', 2, 'after')"
                )
                writer_observed_lifecycle.append(
                    str(
                        other.execute(
                            f"SELECT lifecycle FROM {OPERATIONS_TABLE} WHERE operation_id=?",
                            (operation_id,),
                        ).fetchone()[0]
                    )
                )
                other.commit()
                writer_committed.set()

        worker = threading.Thread(target=second_writer)
        worker.start()
        with closing(conn):
            def predicate(read_conn):
                self.assertTrue(read_conn.in_transaction)
                predicate_entered.set()
                self.assertTrue(writer_attempting.wait(2))
                self.assertFalse(writer_committed.wait(0.2))
                return True

            result = complete_guarded_operation(
                conn,
                operation_id=operation_id,
                effect_sha256=self.digest,
                terminal_predicate=predicate,
            )
            self.assertEqual(result["lifecycle"], "complete")
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(writer_committed.is_set())
        self.assertEqual(writer_observed_lifecycle, ["complete"])

    def test_deadline_bounds_lock_wait_and_restores_busy_timeout(self) -> None:
        with closing(self._connection()) as setup:
            self._install(setup)
        blocker = self._connection()
        blocker.execute("BEGIN IMMEDIATE")
        try:
            with closing(self._connection()) as conn:
                conn.execute("PRAGMA busy_timeout=4321")
                started = time.monotonic()
                with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                    initialize_guarded_operation(
                        conn,
                        operation_id=self._operation_id(61),
                        operation_kind="uuid_backfill",
                        protected_scope="deadline:busy",
                        descriptor_sha256=self.digest,
                        expected_batch_count=1,
                        provenance="test.operator",
                        deadline=time.monotonic() + 0.15,
                    )
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 1.0)
                self.assertGreater(elapsed, 0.05)
                self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone(), (4321,))
        finally:
            blocker.rollback()
            blocker.close()
        with closing(self._connection()) as conn:
            self.assertEqual(
                conn.execute(f"SELECT COUNT(*) FROM {OPERATIONS_TABLE}").fetchone()[0],
                0,
            )

    def test_deadline_refreshes_busy_cap_before_commit(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            conn.execute("PRAGMA busy_timeout=5000")
            clock = {"now": 0.0}
            observed_commit_timeouts: list[int] = []
            real_commit = checkpoint._commit_with_recovery

            def observe_commit(inner, *args, **kwargs):
                observed_commit_timeouts.append(
                    int(inner.execute("PRAGMA busy_timeout").fetchone()[0])
                )
                return real_commit(inner, *args, **kwargs)

            def consume_budget(_read):
                clock["now"] = 9.0
                return True

            with mock.patch.object(
                checkpoint.time, "monotonic", side_effect=lambda: clock["now"]
            ), mock.patch.object(
                checkpoint,
                "_commit_with_recovery",
                side_effect=observe_commit,
            ):
                result = initialize_guarded_operation(
                    conn,
                    operation_id=self._operation_id(68),
                    operation_kind="uuid_backfill",
                    protected_scope="deadline:commit-refresh",
                    descriptor_sha256=self.digest,
                    expected_batch_count=1,
                    provenance="test.operator",
                    precondition=consume_budget,
                    deadline=10.0,
                )
            self.assertEqual(result["head_checkpoint_type"], "initialized")
            self.assertEqual(observed_commit_timeouts, [1000])
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone(), (5000,))

    def test_deadline_stages_block_before_transition_and_restore_timeout(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            conn.execute("PRAGMA busy_timeout=3456")
            expired = time.monotonic() - 1
            with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                initialize_guarded_operation(
                    conn,
                    operation_id=self._operation_id(62),
                    operation_kind="uuid_backfill",
                    protected_scope="deadline:expired",
                    descriptor_sha256=self.digest,
                    expected_batch_count=1,
                    provenance="test.operator",
                    deadline=expired,
                )
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone(), (3456,))

            clock = {"now": 0.0}
            predicate_called = {"value": False}
            real_require = checkpoint.require_guarded_operation_checkpoint_schema

            def expire_after_lock(inner):
                facts = real_require(inner)
                clock["now"] = 2.0
                return facts

            with mock.patch.object(
                checkpoint.time, "monotonic", side_effect=lambda: clock["now"]
            ), mock.patch.object(
                checkpoint,
                "require_guarded_operation_checkpoint_schema",
                side_effect=expire_after_lock,
            ):
                with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                    initialize_guarded_operation(
                        conn,
                        operation_id=self._operation_id(63),
                        operation_kind="uuid_backfill",
                        protected_scope="deadline:after-lock",
                        descriptor_sha256=self.digest,
                        expected_batch_count=1,
                        provenance="test.operator",
                        precondition=lambda _read: predicate_called.update(value=True) or True,
                        deadline=1.0,
                    )
            self.assertFalse(predicate_called["value"])
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone(), (3456,))

            clock["now"] = 0.0

            def expires_in_callback(_read):
                clock["now"] = 2.0
                return True

            with mock.patch.object(
                checkpoint.time, "monotonic", side_effect=lambda: clock["now"]
            ):
                with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                    initialize_guarded_operation(
                        conn,
                        operation_id=self._operation_id(64),
                        operation_kind="uuid_backfill",
                        protected_scope="deadline:after-predicate",
                        descriptor_sha256=self.digest,
                        expected_batch_count=1,
                        provenance="test.operator",
                        precondition=expires_in_callback,
                        deadline=1.0,
                    )
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone(), (3456,))
            self.assertEqual(
                conn.execute(f"SELECT COUNT(*) FROM {OPERATIONS_TABLE}").fetchone()[0],
                0,
            )

    def test_deadline_covers_completion_and_batch_transitions(self) -> None:
        conn, operation_id = self._committed_operation(self.path, 65)
        with closing(conn):
            conn.execute("PRAGMA busy_timeout=2345")
            clock = {"now": 0.0}

            def expire_terminal(_read):
                clock["now"] = 2.0
                return True

            with mock.patch.object(
                checkpoint.time, "monotonic", side_effect=lambda: clock["now"]
            ):
                with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                    complete_guarded_operation(
                        conn,
                        operation_id=operation_id,
                        effect_sha256=self.digest,
                        terminal_predicate=expire_terminal,
                        deadline=1.0,
                    )
            self.assertEqual(
                inspect_guarded_operation(conn, operation_id)["head_checkpoint_type"],
                "committed",
            )
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone(), (2345,))
            with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                abandon_guarded_operation(
                    conn,
                    operation_id=operation_id,
                    administrative_provenance="test.admin",
                    administrative_reason="expired abandonment must not proceed",
                    deadline=time.monotonic() - 1,
                )
            self.assertEqual(
                inspect_guarded_operation(conn, operation_id)["head_checkpoint_type"],
                "committed",
            )

        path = Path(self.tmp.name) / "deadline-transitions.sqlite"
        with closing(self._connection(path)) as conn:
            self._install(conn)
            operation_id = self._initialize(conn, 66)
            expired = time.monotonic() - 1
            with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                inspect_guarded_operation(conn, operation_id, deadline=expired)
            with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                append_prepared_checkpoint(
                    conn,
                    operation_id=operation_id,
                    batch_number=1,
                    payload=b"payload",
                    pair_count=1,
                    range_start_file_id=1,
                    range_end_file_id=1,
                    effect_sha256=self.digest,
                    deadline=expired,
                )
            self.assertEqual(inspect_guarded_operation(conn, operation_id)["head_checkpoint_type"], "initialized")
            payload = self._prepared(conn, operation_id)
            with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                retrieve_prepared_payload(
                    conn,
                    operation_id=operation_id,
                    batch_number=1,
                    deadline=expired,
                )
            with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                verify_guarded_operation_chain(
                    conn, operation_id, deadline=expired
                )
            with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                append_mapping_applied_checkpoint(
                    conn,
                    operation_id=operation_id,
                    batch_number=1,
                    prepared_payload_sha256=hashlib.sha256(payload).hexdigest(),
                    effect_sha256=self.digest,
                    effect=lambda _effect_conn: 1,
                    verify_effect=lambda _effect_conn, _result: True,
                    deadline=expired,
                )
            self.assertEqual(inspect_guarded_operation(conn, operation_id)["head_checkpoint_type"], "prepared")
            self._mapping_applied(conn, operation_id, 1, payload)
            with self.assertRaises(checkpoint.GuardedOperationDeadlineError):
                append_committed_checkpoint(
                    conn,
                    operation_id=operation_id,
                    batch_number=1,
                    effect_sha256=self.digest,
                    deadline=expired,
                )
            self.assertEqual(inspect_guarded_operation(conn, operation_id)["head_checkpoint_type"], "mapping_applied")

    def test_sufficient_deadline_preserves_full_operation(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            deadline = time.monotonic() + 10
            operation_id = initialize_guarded_operation(
                conn,
                operation_id=self._operation_id(67),
                operation_kind="uuid_backfill",
                protected_scope="deadline:sufficient",
                descriptor_sha256=self.digest,
                expected_batch_count=1,
                provenance="test.operator",
                precondition=lambda read_conn: read_conn.execute("SELECT 1").fetchone() == (1,),
                deadline=deadline,
            )["operation_id"]
            payload = b"deadline-payload"
            append_prepared_checkpoint(
                conn,
                operation_id=operation_id,
                batch_number=1,
                payload=payload,
                pair_count=1,
                range_start_file_id=1,
                range_end_file_id=1,
                effect_sha256=self.digest,
                deadline=deadline,
            )
            append_mapping_applied_checkpoint(
                conn,
                operation_id=operation_id,
                batch_number=1,
                prepared_payload_sha256=hashlib.sha256(payload).hexdigest(),
                effect_sha256=self.digest,
                effect=lambda effect_conn: effect_conn.execute(
                    "INSERT INTO synthetic_mapping_effects VALUES (?, 1, 'done')",
                    (operation_id,),
                ).rowcount,
                verify_effect=lambda effect_conn, result: result == 1 and effect_conn.execute(
                    "SELECT COUNT(*) FROM synthetic_mapping_effects WHERE operation_id=?",
                    (operation_id,),
                ).fetchone() == (1,),
                deadline=deadline,
            )
            append_committed_checkpoint(
                conn,
                operation_id=operation_id,
                batch_number=1,
                effect_sha256=self.digest,
                deadline=deadline,
            )
            result = complete_guarded_operation(
                conn,
                operation_id=operation_id,
                effect_sha256=self.digest,
                terminal_predicate=lambda read_conn: read_conn.execute(
                    "SELECT COUNT(*) FROM synthetic_mapping_effects WHERE operation_id=?",
                    (operation_id,),
                ).fetchone() == (1,),
                deadline=deadline,
            )
            self.assertEqual(result["lifecycle"], "complete")
            self.assertTrue(result["chain_valid"])

    def test_verifier_reconstructs_operation_bound_state(self) -> None:
        cases = ("descriptor", "database_identity", "batch", "genesis", "lifecycle")
        for case_index, case in enumerate(cases, start=20):
            with self.subTest(case=case):
                path = Path(self.tmp.name) / f"verify-{case}.sqlite"
                with closing(self._connection(path)) as conn:
                    self._install(conn)
                    operation_id = self._operation_id(case_index)
                    initialize_guarded_operation(
                        conn,
                        operation_id=operation_id,
                        operation_kind="uuid_backfill",
                        protected_scope=f"verify:{case}",
                        descriptor_sha256=self.digest,
                        expected_batch_count=2,
                        provenance="test.operator",
                    )
                    self._prepared(conn, operation_id)
                    if case == "descriptor":
                        self._rewrite_checkpoint(
                            conn, operation_id, 1,
                            descriptor_sha256=hashlib.sha256(b"wrong").hexdigest(),
                        )
                    elif case == "database_identity":
                        self._rewrite_checkpoint(
                            conn, operation_id, 1,
                            database_identity_sha256=hashlib.sha256(b"wrong-db").hexdigest(),
                        )
                    elif case == "batch":
                        self._rewrite_checkpoint(
                            conn, operation_id, 1, batch_number=2
                        )
                    elif case == "genesis":
                        conn.execute(
                            f"DROP TRIGGER {checkpoint.OPERATION_UPDATE_TRIGGER}"
                        )
                        conn.execute(
                            f"UPDATE {OPERATIONS_TABLE} SET "
                            "operation_genesis_sha256=? WHERE operation_id=?",
                            (hashlib.sha256(b"wrong-genesis").hexdigest(), operation_id),
                        )
                        conn.execute(checkpoint.OPERATION_UPDATE_TRIGGER_SQL)
                        conn.commit()
                    else:
                        conn.execute(
                            f"DROP TRIGGER {checkpoint.OPERATION_UPDATE_TRIGGER}"
                        )
                        conn.execute(
                            f"UPDATE {OPERATIONS_TABLE} SET lifecycle='abandoned', "
                            "terminal_at='2026-08-26T12:00:00.000Z' "
                            "WHERE operation_id=?",
                            (operation_id,),
                        )
                        conn.execute(checkpoint.OPERATION_UPDATE_TRIGGER_SQL)
                        conn.commit()
                    self.assertTrue(
                        inspect_guarded_operation_checkpoint_schema_connection(conn)[
                            "schema_ready"
                        ]
                    )
                    self.assertFalse(verify_guarded_operation_chain(conn, operation_id))

    def test_verifier_checks_recovery_material_and_missing_sequence(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn, batches=2)
            payload = self._prepared(conn, operation_id)

            def effect(effect_conn):
                effect_conn.execute(
                    "INSERT INTO synthetic_mapping_effects VALUES (?, 1, 'one')",
                    (operation_id,),
                )
                return 1

            append_mapping_applied_checkpoint(
                conn,
                operation_id=operation_id,
                batch_number=1,
                prepared_payload_sha256=hashlib.sha256(payload).hexdigest(),
                effect_sha256=self.digest,
                effect=effect,
                verify_effect=lambda effect_conn, result: result == 1,
                recovery_material=b"recovery-material",
            )
            self.assertTrue(verify_guarded_operation_chain(conn, operation_id))
            conn.execute(f"DROP TRIGGER {checkpoint.CHECKPOINT_UPDATE_TRIGGER}")
            conn.execute(
                f"UPDATE {CHECKPOINTS_TABLE} SET recovery_material=?, "
                "recovery_material_length=? "
                "WHERE operation_id=? AND sequence_number=2",
                (b"corrupted-material", len(b"corrupted-material"), operation_id),
            )
            conn.execute(checkpoint.CHECKPOINT_UPDATE_TRIGGER_SQL)
            conn.commit()
            self.assertFalse(verify_guarded_operation_chain(conn, operation_id))

        missing_path = Path(self.tmp.name) / "missing-sequence.sqlite"
        with closing(self._connection(missing_path)) as conn:
            self._install(conn)
            operation_id = self._initialize(conn, 31)
            self._commit_batch(conn, operation_id, 1)
            conn.execute(f"DROP TRIGGER {checkpoint.CHECKPOINT_DELETE_TRIGGER}")
            conn.execute(
                f"DELETE FROM {CHECKPOINTS_TABLE} WHERE operation_id=? "
                "AND sequence_number=1",
                (operation_id,),
            )
            conn.execute(checkpoint.CHECKPOINT_DELETE_TRIGGER_SQL)
            conn.commit()
            self.assertFalse(verify_guarded_operation_chain(conn, operation_id))

    def test_commit_recovery_uses_tri_state_durable_observation(self) -> None:
        with closing(self._connection()) as conn:
            self._install(conn)
            operation_id = self._initialize(conn)
            state = inspect_guarded_operation(conn, operation_id)
            current = (
                state["lifecycle"], state["head_sequence"],
                state["head_checkpoint_type"], state["head_batch_number"],
                state["head_checkpoint_sha256"], state["terminal_at"],
            )
            proposed = (
                "active", 1, "prepared", 1,
                hashlib.sha256(b"proposed").hexdigest(), None,
            )
            self.assertEqual(
                checkpoint._fresh_head_observation(
                    conn, operation_id,
                    expected_head=current, previous_head=None,
                ),
                "matched",
            )
            self.assertEqual(
                checkpoint._fresh_head_observation(
                    conn, operation_id,
                    expected_head=proposed, previous_head=current,
                ),
                "proven_not_applied",
            )
            self.assertEqual(
                checkpoint._fresh_head_observation(
                    conn, operation_id,
                    expected_head=proposed, previous_head=None,
                ),
                "contradictory",
            )

            class DatabaseListFails:
                def __init__(self, inner):
                    self.inner = inner

                def commit(self):
                    raise sqlite3.OperationalError("ambiguous commit")

                def rollback(self):
                    return None

                def execute(self, sql, *args, **kwargs):
                    if sql == "PRAGMA database_list":
                        raise sqlite3.OperationalError("database list unavailable")
                    return self.inner.execute(sql, *args, **kwargs)

            for expected_head, previous_head in (
                (current, None),
                (proposed, current),
            ):
                with self.subTest(expected_head=expected_head):
                    self.assertEqual(
                        checkpoint._fresh_head_observation(
                            DatabaseListFails(conn), operation_id,
                            expected_head=expected_head,
                            previous_head=previous_head,
                        ),
                        "inspection_failed",
                    )
            with self.assertRaises(
                checkpoint.GuardedOperationCommitOutcomeError
            ) as unavailable:
                checkpoint._commit_with_recovery(
                    DatabaseListFails(conn), operation_id,
                    expected_head=current, previous_head=None,
                )
            self.assertEqual(
                unavailable.exception.classification,
                "commit_outcome_indeterminate",
            )

            class DurableHeadQueryFails:
                def execute(self, sql, *args, **kwargs):
                    if sql == "PRAGMA query_only=ON":
                        return None
                    raise sqlite3.OperationalError("durable head query unavailable")

                def close(self):
                    return None

            with mock.patch.object(
                checkpoint, "require_guarded_operation_checkpoint_schema",
                return_value={},
            ), mock.patch.object(
                checkpoint.sqlite3, "connect", return_value=DurableHeadQueryFails()
            ):
                self.assertEqual(
                    checkpoint._fresh_head_observation(
                        conn, operation_id,
                        expected_head=current, previous_head=None,
                    ),
                    "inspection_failed",
                )
            with mock.patch.object(
                checkpoint.sqlite3, "connect",
                side_effect=sqlite3.OperationalError("inspection unavailable"),
            ):
                self.assertEqual(
                    checkpoint._fresh_head_observation(
                        conn, operation_id,
                        expected_head=current, previous_head=None,
                    ),
                    "inspection_failed",
                )

            class CommitRaises:
                def __init__(self, inner):
                    self.inner = inner
                def commit(self):
                    raise sqlite3.OperationalError("ambiguous commit")
                def rollback(self):
                    return None
                def execute(self, *args, **kwargs):
                    return self.inner.execute(*args, **kwargs)

            with self.assertRaises(checkpoint.GuardedOperationCommitOutcomeError) as confirmed:
                checkpoint._commit_with_recovery(
                    CommitRaises(conn), operation_id,
                    expected_head=current, previous_head=None,
                )
            self.assertEqual(
                confirmed.exception.classification, "commit_confirmed_after_error"
            )
            with self.assertRaises(checkpoint.GuardedOperationCommitOutcomeError) as absent:
                checkpoint._commit_with_recovery(
                    CommitRaises(conn), operation_id,
                    expected_head=proposed, previous_head=current,
                )
            self.assertEqual(absent.exception.classification, "commit_not_applied")
            with mock.patch.object(
                checkpoint.sqlite3, "connect",
                side_effect=sqlite3.OperationalError("inspection unavailable"),
            ):
                with self.assertRaises(
                    checkpoint.GuardedOperationCommitOutcomeError
                ) as unknown:
                    checkpoint._commit_with_recovery(
                        CommitRaises(conn), operation_id,
                        expected_head=current, previous_head=None,
                    )
            self.assertEqual(
                unknown.exception.classification, "commit_outcome_indeterminate"
            )

    def test_schema_comparison_preserves_quoted_sql_content(self) -> None:
        cases = (
            "whitespace",
            "authorization_literal",
            "trigger_message_literal",
            "trigger_function",
            "check_literal",
            "index_literal",
        )
        for case in cases:
            with self.subTest(case=case):
                path = Path(self.tmp.name) / f"schema-{case}.sqlite"
                with closing(self._connection(path)) as conn:
                    self._install(conn)
                    if case == "check_literal":
                        conn.execute("PRAGMA writable_schema=ON")
                        conn.execute(
                            "UPDATE sqlite_schema SET sql=replace(sql, ?, ?) "
                            "WHERE type='table' AND name=?",
                            (
                                "checkpoint_type = 'prepared'",
                                "checkpoint_type = 'PREPARED'",
                                CHECKPOINTS_TABLE,
                            ),
                        )
                        conn.execute("PRAGMA writable_schema=OFF")
                    elif case == "index_literal":
                        conn.execute(
                            "DROP INDEX ux_guarded_checkpoints_prepared_batch"
                        )
                        conn.execute(
                            checkpoint.PREPARED_BATCH_INDEX_SQL.replace(
                                "'prepared'", "'PREPARED'"
                            )
                        )
                    else:
                        conn.execute(
                            f"DROP TRIGGER {checkpoint.CHECKPOINT_INSERT_TRIGGER}"
                        )
                        sql = checkpoint.CHECKPOINT_INSERT_TRIGGER_SQL
                        if case == "whitespace":
                            sql = sql.replace("CREATE TRIGGER", "CREATE   TRIGGER")
                        elif case == "authorization_literal":
                            sql = sql.replace(
                                "NEW.checkpoint_type = 'abandoned'",
                                "NEW.checkpoint_type = 'ABANDONED'",
                            )
                        elif case == "trigger_message_literal":
                            sql = sql.replace(
                                "checkpoint requires controlled authorization",
                                "checkpoint requires  controlled authorization",
                            )
                        else:
                            sql = sql.replace(
                                checkpoint._ADMIN_FUNCTION,
                                checkpoint._ADMIN_FUNCTION + "_changed",
                            )
                        conn.execute(sql)
                    conn.commit()
                    ready = inspect_guarded_operation_checkpoint_schema_connection(
                        conn
                    )["schema_ready"]
                    self.assertEqual(ready, case == "whitespace")


if __name__ == "__main__":
    unittest.main()
