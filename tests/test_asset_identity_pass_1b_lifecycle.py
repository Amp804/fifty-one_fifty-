from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from library_manager.asset_identity import (
    ASSET_IDENTITY_RETIREMENT_ACTIONS,
    ASSET_IDENTITY_RETIREMENT_TABLE,
    ASSET_IDENTITY_SCHEMA_VERSION,
    ASSET_IDENTITY_TABLE,
    FILES_ASSET_IDENTITY_DELETE_TRIGGER,
    FILES_ASSET_IDENTITY_DELETE_TRIGGER_SQL,
    insert_asset_identity,
    install_asset_identity_schema,
    retire_asset_identity,
    validate_assignment_timestamp,
)
from library_manager.db.controlled_writer import ControlledSQLiteWriter


CANONICAL_RETIREMENT_TIMESTAMP = "2026-07-26T12:34:56.789Z"
SQLITE_MAX_INTEGER = 9_223_372_036_854_775_807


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


class AssetIdentityPass1BLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._path_counter = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_retired_file_id_reuse_is_blocked_for_all_dml_and_fk_modes(self) -> None:
        for foreign_keys in (0, 1):
            for operation in ("automatic", "explicit", "update", "replace"):
                with self.subTest(
                    foreign_keys=foreign_keys,
                    operation=operation,
                ):
                    db_path = self._new_database(
                        f"reuse-{foreign_keys}-{operation}",
                        file_ids=(1,),
                        evidence_file_ids=(1,),
                    )
                    self._retire(
                        db_path,
                        1,
                        action="file_retirement",
                    )
                    with closing(sqlite3.connect(db_path)) as conn:
                        conn.execute(f"PRAGMA foreign_keys={foreign_keys}")
                        conn.execute("PRAGMA recursive_triggers=OFF")
                        if operation in {"update", "replace"}:
                            self._insert_parent(
                                conn,
                                2,
                                path="root/candidate.jpg",
                            )
                            conn.commit()

                        if operation == "automatic":
                            statement = """
                                INSERT INTO files (
                                    path, root_name, relative_path, filename
                                ) VALUES (
                                    'root/automatic.jpg',
                                    'writer_root',
                                    'automatic.jpg',
                                    'automatic.jpg'
                                )
                            """
                        elif operation == "explicit":
                            statement = """
                                INSERT INTO files (
                                    file_id, path, root_name,
                                    relative_path, filename
                                ) VALUES (
                                    1, 'root/explicit.jpg', 'writer_root',
                                    'explicit.jpg', 'explicit.jpg'
                                )
                            """
                        elif operation == "update":
                            statement = "UPDATE files SET file_id=1 WHERE file_id=2"
                        else:
                            statement = """
                                INSERT OR REPLACE INTO files (
                                    file_id, path, root_name,
                                    relative_path, filename
                                ) VALUES (
                                    1, 'root/candidate.jpg', 'writer_root',
                                    'replacement.jpg', 'replacement.jpg'
                                )
                            """

                        with self.assertRaises(sqlite3.IntegrityError):
                            conn.execute(statement)
                        conn.rollback()

                        self.assertEqual(
                            conn.execute(
                                f"""
                                SELECT retired_file_id, asset_id
                                FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
                                """
                            ).fetchall(),
                            [(1, self._uuid(1))],
                        )
                        self.assertEqual(
                            conn.execute(
                                "SELECT file_id, payload FROM conventional_evidence"
                            ).fetchall(),
                            [(1, "evidence-for-1")],
                        )
                        self.assertEqual(
                            conn.execute(
                                f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}"
                            ).fetchone()[0],
                            0,
                        )
                        expected_files = (
                            [(2, "root/candidate.jpg")]
                            if operation in {"update", "replace"}
                            else []
                        )
                        self.assertEqual(
                            conn.execute(
                                "SELECT file_id, path FROM files ORDER BY file_id"
                            ).fetchall(),
                            expected_files,
                        )

    def test_conventional_evidence_with_and_without_fk_never_rebinds(self) -> None:
        for evidence_fk in (None, "CASCADE"):
            with self.subTest(evidence_fk=evidence_fk or "unenforced"):
                db_path = self._new_database(
                    f"evidence-{evidence_fk or 'none'}",
                    file_ids=(1,),
                    evidence_file_ids=(1,),
                    evidence_fk=evidence_fk,
                )
                self._retire(db_path, 1, action="file_retirement")

                replacement = self._temporary_image(
                    f"replacement-{evidence_fk or 'none'}.jpg"
                )
                result = ControlledSQLiteWriter(db_path).apply_new_files(
                    "writer_root",
                    [self._registration_row(replacement)],
                )
                self.assertEqual(result.inserted_file_ids, [2])

                with closing(sqlite3.connect(db_path)) as conn:
                    evidence_rows = conn.execute(
                        """
                        SELECT file_id, payload
                        FROM conventional_evidence
                        ORDER BY file_id
                        """
                    ).fetchall()
                    self.assertEqual(
                        evidence_rows,
                        [] if evidence_fk == "CASCADE" else [(1, "evidence-for-1")],
                    )
                    self.assertEqual(
                        conn.execute(
                            f"""
                            SELECT COUNT(*)
                            FROM conventional_evidence AS evidence
                            JOIN {ASSET_IDENTITY_TABLE} AS identity
                              ON identity.file_id = evidence.file_id
                            """
                        ).fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        conn.execute(
                            f"""
                            SELECT retired_file_id, original_path
                            FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
                            """
                        ).fetchone(),
                        (1, "root/1.jpg"),
                    )

    def test_direct_retirement_ledger_insert_rejects_fk_off_atomically(self) -> None:
        db_path = self._new_database(
            "direct-ledger-fk-off",
            file_ids=(1,),
            evidence_file_ids=(1,),
            evidence_fk="RESTRICT",
        )
        with closing(sqlite3.connect(db_path)) as conn:
            active = conn.execute(
                f"""
                SELECT asset_id, assigned_at, assignment_source, schema_version
                FROM {ASSET_IDENTITY_TABLE}
                WHERE file_id=1
                """
            ).fetchone()
            conn.execute("PRAGMA foreign_keys=OFF")
            # A fresh connection intentionally has no helper authorization
            # function.  SQLite may reject at function resolution before the
            # trigger's explicit foreign-key diagnostic, but the statement
            # must remain atomic in either case.
            with self.assertRaises(sqlite3.DatabaseError):
                self._direct_retirement_insert(
                    conn,
                    file_id=1,
                    active=active,
                    action="file_retirement",
                    original_path="root/1.jpg",
                )
            conn.rollback()

            self.assertEqual(
                conn.execute("SELECT file_id, path FROM files").fetchall(),
                [(1, "root/1.jpg")],
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT file_id, asset_id FROM {ASSET_IDENTITY_TABLE}"
                ).fetchall(),
                [(1, self._uuid(1))],
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT file_id, payload FROM conventional_evidence"
                ).fetchall(),
                [(1, "evidence-for-1")],
            )
            conn.execute("PRAGMA foreign_keys=ON")
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_unproven_rollbacks_are_not_supported_transitions(self) -> None:
        for action in ("assignment_rollback", "registration_rollback"):
            self.assertNotIn(action, ASSET_IDENTITY_RETIREMENT_ACTIONS)
        db_path = self._new_database(
            "unsupported-rollbacks",
            file_ids=(1,),
            evidence_file_ids=(1,),
        )
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            for action in ("assignment_rollback", "registration_rollback"):
                with self.subTest(action=action):
                    conn.execute("BEGIN IMMEDIATE")
                    with self.assertRaisesRegex(ValueError, "must be one of"):
                        retire_asset_identity(
                            conn,
                            1,
                            expected_asset_id=self._uuid(1),
                            retirement_action=action,
                            retirement_source="casual.caller",
                            retirement_reason="caller text is not authorization",
                        )
                    conn.rollback()

                    active = conn.execute(
                        f"""
                        SELECT asset_id, assigned_at, assignment_source, schema_version
                        FROM {ASSET_IDENTITY_TABLE}
                        WHERE file_id=1
                        """
                    ).fetchone()
                    with self.assertRaises(sqlite3.IntegrityError):
                        self._direct_retirement_insert(
                            conn,
                            file_id=1,
                            active=active,
                            action=action,
                            original_path="root/1.jpg",
                        )
                    conn.rollback()

                    self.assertEqual(
                        conn.execute(
                            f"SELECT file_id, asset_id FROM {ASSET_IDENTITY_TABLE}"
                        ).fetchall(),
                        [(1, self._uuid(1))],
                    )
                    self.assertEqual(
                        conn.execute(
                            f"SELECT COUNT(*) FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
                        ).fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        conn.execute("SELECT file_id FROM files").fetchall(),
                        [(1,)],
                    )

    def test_file_retirement_preserves_path_and_provenance(self) -> None:
        action = "file_retirement"
        db_path = self._new_database(
            f"state-{action}",
            file_ids=(1,),
        )
        with closing(sqlite3.connect(db_path)) as conn:
            original = conn.execute(
                f"""
                SELECT asset_id, assigned_at,
                       assignment_source, schema_version
                FROM {ASSET_IDENTITY_TABLE}
                WHERE file_id=1
                """
            ).fetchone()

        self._retire(db_path, 1, action=action)
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}"
                ).fetchone()[0],
                0,
            )
            ledger = conn.execute(
                f"""
                SELECT
                    asset_id,
                    original_assigned_at,
                    original_assignment_source,
                    original_schema_version,
                    original_path,
                    retired_at,
                    retirement_source,
                    retirement_action,
                    retirement_reason
                FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
                """
            ).fetchone()
            self.assertEqual(ledger[:4], original)
            self.assertEqual(ledger[4], "root/1.jpg")
            validate_assignment_timestamp(ledger[5])
            self.assertEqual(ledger[6], "pass1b.test")
            self.assertEqual(ledger[7], action)
            self.assertEqual(ledger[8], f"exercise {action}")

    def test_orphan_repair_enforces_parent_state_and_preserves_provenance(self) -> None:
        parent_path = self._new_database(
            "orphan-parent-present",
            file_ids=(1,),
        )
        with closing(sqlite3.connect(parent_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "missing file parent"):
                retire_asset_identity(
                    conn,
                    1,
                    expected_asset_id=self._uuid(1),
                    retirement_action="orphan_repair",
                    retirement_source="pass1b.test",
                    retirement_reason="parent still exists",
                )
            conn.rollback()
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
                ).fetchone()[0],
                0,
            )

        orphan_path = self._new_database(
            "orphan-parent-missing",
            file_ids=(1,),
        )
        with closing(sqlite3.connect(orphan_path)) as conn:
            original = conn.execute(
                f"""
                SELECT asset_id, assigned_at,
                       assignment_source, schema_version
                FROM {ASSET_IDENTITY_TABLE}
                WHERE file_id=1
                """
            ).fetchone()
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(f"DROP TRIGGER {FILES_ASSET_IDENTITY_DELETE_TRIGGER}")
            conn.execute("DELETE FROM files WHERE file_id=1")
            conn.execute(FILES_ASSET_IDENTITY_DELETE_TRIGGER_SQL)
            conn.commit()

            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "existing file parent"):
                retire_asset_identity(
                    conn,
                    1,
                    expected_asset_id=self._uuid(1),
                    retirement_action="file_retirement",
                    retirement_source="pass1b.test",
                    retirement_reason="missing parent cannot be file retirement",
                )
            conn.rollback()

            conn.execute("BEGIN IMMEDIATE")
            retire_asset_identity(
                conn,
                1,
                expected_asset_id=self._uuid(1),
                retirement_action="orphan_repair",
                retirement_source="pass1b.test",
                retirement_reason="repair canonical historical orphan",
            )
            conn.commit()

            ledger = conn.execute(
                f"""
                SELECT
                    asset_id,
                    original_assigned_at,
                    original_assignment_source,
                    original_schema_version,
                    original_path,
                    retirement_action
                FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
                """
            ).fetchone()
            self.assertEqual(ledger[:4], original)
            self.assertIsNone(ledger[4])
            self.assertEqual(ledger[5], "orphan_repair")
            self.assertEqual(
                conn.execute(
                    f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}"
                ).fetchone()[0],
                0,
            )

    def test_immediate_and_deferred_fk_failures_are_atomic(self) -> None:
        cases = (
            ("RESTRICT", True),
            ("DEFERRED", False),
        )
        for evidence_fk, fails_in_statement in cases:
            with self.subTest(evidence_fk=evidence_fk):
                db_path = self._new_database(
                    f"fk-atomic-{evidence_fk}",
                    file_ids=(1,),
                    evidence_file_ids=(1,),
                    evidence_fk=evidence_fk,
                )
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.execute("PRAGMA foreign_keys=ON")
                    conn.execute("BEGIN IMMEDIATE")
                    if fails_in_statement:
                        with self.assertRaises(sqlite3.IntegrityError):
                            retire_asset_identity(
                                conn,
                                1,
                                expected_asset_id=self._uuid(1),
                                retirement_action="file_retirement",
                                retirement_source="pass1b.test",
                                retirement_reason="immediate restriction",
                            )
                    else:
                        retire_asset_identity(
                            conn,
                            1,
                            expected_asset_id=self._uuid(1),
                            retirement_action="file_retirement",
                            retirement_source="pass1b.test",
                            retirement_reason="deferred restriction",
                        )
                        with self.assertRaises(sqlite3.IntegrityError):
                            conn.commit()
                    self.assertTrue(conn.in_transaction)
                    conn.rollback()
                    self.assertEqual(conn.execute("SELECT 42").fetchone()[0], 42)
                    self.assertEqual(
                        conn.execute("SELECT file_id FROM files").fetchall(),
                        [(1,)],
                    )
                    self.assertEqual(
                        conn.execute(
                            f"SELECT file_id FROM {ASSET_IDENTITY_TABLE}"
                        ).fetchall(),
                        [(1,)],
                    )
                    self.assertEqual(
                        conn.execute(
                            f"SELECT COUNT(*) FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
                        ).fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT file_id FROM conventional_evidence"
                        ).fetchall(),
                        [(1,)],
                    )

    def test_duplicate_retirement_attempt_is_rejected_without_history_change(self) -> None:
        db_path = self._new_database(
            "duplicate-retirement",
            file_ids=(1,),
        )
        self._retire(db_path, 1, action="file_retirement")
        with closing(sqlite3.connect(db_path)) as conn:
            original = conn.execute(
                f"SELECT * FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
            ).fetchone()
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "no active"):
                retire_asset_identity(
                    conn,
                    1,
                    expected_asset_id=self._uuid(1),
                    retirement_action="file_retirement",
                    retirement_source="pass1b.test",
                    retirement_reason="duplicate helper attempt",
                )
            conn.rollback()

            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    f"""
                    INSERT INTO {ASSET_IDENTITY_RETIREMENT_TABLE}
                    SELECT * FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
                    WHERE retirement_id=?
                    """,
                    (original[0],),
                )
            conn.rollback()
            self.assertEqual(
                conn.execute(
                    f"SELECT * FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
                ).fetchall(),
                [original],
            )

    def test_controlled_writer_allocates_above_active_and_retired_maxima(self) -> None:
        cases = (
            ("retired-max", (1, 7), 7, (8, 9)),
            ("active-max", (7, 10), 7, (11, 12)),
        )
        for label, file_ids, retired_id, expected in cases:
            with self.subTest(label=label):
                db_path = self._new_database(
                    f"allocator-{label}",
                    file_ids=file_ids,
                )
                self._retire(
                    db_path,
                    retired_id,
                    action="file_retirement",
                )
                rows = [
                    self._registration_row(
                        self._temporary_image(f"{label}-{index}.jpg")
                    )
                    for index in range(2)
                ]
                result = ControlledSQLiteWriter(db_path).apply_new_files(
                    "writer_root",
                    rows,
                )
                self.assertEqual(tuple(result.inserted_file_ids), expected)
                self.assertEqual(result.inserted_count, 2)
                with closing(sqlite3.connect(db_path)) as conn:
                    self.assertEqual(
                        conn.execute(
                            f"""
                            SELECT file_id
                            FROM {ASSET_IDENTITY_TABLE}
                            WHERE file_id IN (?, ?)
                            ORDER BY file_id
                            """,
                            expected,
                        ).fetchall(),
                        [(expected[0],), (expected[1],)],
                    )
                    self.assertEqual(
                        conn.execute(
                            f"""
                            SELECT COUNT(*)
                            FROM {ASSET_IDENTITY_TABLE} AS identity
                            JOIN {ASSET_IDENTITY_RETIREMENT_TABLE} AS retirement
                              ON retirement.retired_file_id = identity.file_id
                            """
                        ).fetchone()[0],
                        0,
                    )

    def test_controlled_writer_exhaustion_is_atomic(self) -> None:
        cases = (
            ("active-max", (SQLITE_MAX_INTEGER,), None, 1),
            ("retired-max", (SQLITE_MAX_INTEGER,), SQLITE_MAX_INTEGER, 0),
            ("batch-overflow", (SQLITE_MAX_INTEGER - 1,), None, 2),
        )
        for label, file_ids, retired_id, batch_size in cases:
            with self.subTest(label=label):
                db_path = self._new_database(
                    f"exhaustion-{label}",
                    file_ids=file_ids,
                )
                if retired_id is not None:
                    self._retire(
                        db_path,
                        retired_id,
                        action="file_retirement",
                    )
                rows = [
                    self._registration_row(
                        self._temporary_image(f"{label}-{index}.jpg")
                    )
                    for index in range(batch_size or 1)
                ]
                before = self._database_counts(db_path)
                with self.assertRaisesRegex(OverflowError, "no permanent"):
                    ControlledSQLiteWriter(db_path).apply_new_files(
                        "writer_root",
                        rows,
                    )
                self.assertEqual(self._database_counts(db_path), before)

    def test_exhausted_allocator_still_allows_an_existing_registration_noop(self) -> None:
        db_path = self._new_database(
            "exhaustion-noop",
            file_ids=(SQLITE_MAX_INTEGER,),
        )
        existing = self._registration_row(
            self._temporary_image("existing-max.jpg"),
            path_override=f"root/{SQLITE_MAX_INTEGER}.jpg",
            relative_override=f"{SQLITE_MAX_INTEGER}.jpg",
        )
        result = ControlledSQLiteWriter(db_path).apply_new_files(
            "writer_root",
            [existing],
        )
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.skipped_existing_count, 1)
        self.assertEqual(
            result.skipped_existing_rows[0]["file_id"],
            SQLITE_MAX_INTEGER,
        )

    def test_concurrent_registration_after_retirement_in_delete_and_wal(self) -> None:
        for journal_mode in ("DELETE", "WAL"):
            with self.subTest(journal_mode=journal_mode):
                db_path = self._new_database(
                    f"concurrent-{journal_mode}",
                    file_ids=(1,),
                    evidence_file_ids=(1,),
                    journal_mode=journal_mode,
                )
                self._retire(db_path, 1, action="file_retirement")
                paths = (
                    self._temporary_image(f"{journal_mode}-a.jpg"),
                    self._temporary_image(f"{journal_mode}-b.jpg"),
                )
                barrier = threading.Barrier(2)

                def register(path: Path) -> int:
                    barrier.wait(timeout=10.0)
                    result = ControlledSQLiteWriter(db_path).apply_new_files(
                        "writer_root",
                        [self._registration_row(path)],
                    )
                    self.assertEqual(result.inserted_count, 1)
                    return result.inserted_file_ids[0]

                with ThreadPoolExecutor(max_workers=2) as executor:
                    allocated = list(executor.map(register, paths))
                self.assertEqual(set(allocated), {2, 3})

                with closing(sqlite3.connect(db_path)) as conn:
                    self.assertEqual(
                        conn.execute("PRAGMA journal_mode").fetchone()[0].upper(),
                        journal_mode,
                    )
                    self.assertEqual(
                        conn.execute(
                            f"""
                            SELECT file_id
                            FROM {ASSET_IDENTITY_TABLE}
                            ORDER BY file_id
                            """
                        ).fetchall(),
                        [(2,), (3,)],
                    )
                    self.assertEqual(
                        conn.execute(
                            f"""
                            SELECT COUNT(*)
                            FROM conventional_evidence AS evidence
                            JOIN {ASSET_IDENTITY_TABLE} AS identity
                              ON identity.file_id = evidence.file_id
                            """
                        ).fetchone()[0],
                        0,
                    )

    def _new_database(
        self,
        label: str,
        *,
        file_ids: tuple[int, ...],
        evidence_file_ids: tuple[int, ...] = (),
        evidence_fk: str | None = None,
        journal_mode: str = "DELETE",
    ) -> Path:
        db_path = self._new_path(label)
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            actual_mode = str(
                conn.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0]
            ).upper()
            self.assertEqual(actual_mode, journal_mode)
            conn.execute(FILES_DDL)
            fk_clause = ""
            if evidence_fk == "CASCADE":
                fk_clause = (
                    ", FOREIGN KEY (file_id) REFERENCES files(file_id) "
                    "ON DELETE CASCADE"
                )
            elif evidence_fk == "RESTRICT":
                fk_clause = (
                    ", FOREIGN KEY (file_id) REFERENCES files(file_id) "
                    "ON DELETE RESTRICT"
                )
            elif evidence_fk == "DEFERRED":
                fk_clause = (
                    ", FOREIGN KEY (file_id) REFERENCES files(file_id) "
                    "ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED"
                )
            conn.execute(
                f"""
                CREATE TABLE conventional_evidence (
                    evidence_id INTEGER PRIMARY KEY,
                    file_id INTEGER NOT NULL,
                    payload TEXT NOT NULL
                    {fk_clause}
                )
                """
            )
            for file_id in file_ids:
                self._insert_parent(
                    conn,
                    file_id,
                    path=f"root/{file_id}.jpg",
                )
            for index, file_id in enumerate(evidence_file_ids, start=1):
                conn.execute(
                    """
                    INSERT INTO conventional_evidence (
                        evidence_id, file_id, payload
                    ) VALUES (?, ?, ?)
                    """,
                    (index, file_id, f"evidence-for-{file_id}"),
                )
            conn.commit()
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            for file_id in file_ids:
                insert_asset_identity(
                    conn,
                    file_id,
                    asset_id_factory=lambda file_id=file_id: self._uuid(file_id),
                    assignment_source="pass1b.seed",
                )
            conn.commit()
        return db_path

    def _retire(self, db_path: Path, file_id: int, *, action: str) -> int:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            asset_id = str(
                conn.execute(
                    f"""
                    SELECT asset_id
                    FROM {ASSET_IDENTITY_TABLE}
                    WHERE file_id=?
                    """,
                    (file_id,),
                ).fetchone()[0]
            )
            conn.execute("BEGIN IMMEDIATE")
            retirement_id = retire_asset_identity(
                conn,
                file_id,
                expected_asset_id=asset_id,
                retirement_action=action,
                retirement_source="pass1b.test",
                retirement_reason=f"exercise {action}",
            )
            conn.commit()
            return retirement_id

    @staticmethod
    def _direct_retirement_insert(
        conn: sqlite3.Connection,
        *,
        file_id: int,
        active: tuple[object, ...],
        action: str,
        original_path: str | None,
    ) -> None:
        conn.execute(
            f"""
            INSERT INTO {ASSET_IDENTITY_RETIREMENT_TABLE} (
                retired_file_id,
                asset_id,
                original_assigned_at,
                original_assignment_source,
                original_schema_version,
                original_path,
                retired_at,
                retirement_source,
                retirement_action,
                retirement_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_id,
                active[0],
                active[1],
                active[2],
                active[3],
                original_path,
                CANONICAL_RETIREMENT_TIMESTAMP,
                "pass1b.direct",
                action,
                "direct retirement protocol test",
            ),
        )

    @staticmethod
    def _insert_parent(
        conn: sqlite3.Connection,
        file_id: int,
        *,
        path: str,
    ) -> None:
        filename = path.rsplit("/", 1)[-1]
        conn.execute(
            """
            INSERT INTO files (
                file_id,
                path,
                root_name,
                relative_path,
                filename
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                file_id,
                path,
                "writer_root",
                filename,
                filename,
            ),
        )

    def _registration_row(
        self,
        path: Path,
        *,
        path_override: str | None = None,
        relative_override: str | None = None,
    ) -> dict[str, object]:
        stat = path.stat()
        relative_path = relative_override or path.name
        return {
            "path": path_override or str(path),
            "root_name": "writer_root",
            "role": "library",
            "priority": 0,
            "phase": "unknown",
            "relative_path": relative_path,
            "parent_folder": "writer_root",
            "top_folder": "_root",
            "filename": path.name,
            "stem": path.stem,
            "extension": path.suffix.lower(),
            "size_bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "width": None,
            "height": None,
            "image_pixels": None,
            "ig_timestamp_ms": None,
            "first_seen": "2026-07-26T00:00:00Z",
            "last_seen": "2026-07-26T00:00:00Z",
            "last_changed": "2026-07-26T00:00:00Z",
            "missing": 0,
            "needs_metadata": 1,
            "needs_face_embedding": 0,
            "needs_image_embedding": 0,
            "needs_tag_normalization": 1,
            "read_error": None,
            "face_status": None,
            "face_count": None,
            "primary_face_score": None,
            "primary_face_area_ratio": None,
            "primary_face_center_score": None,
            "extra_face_count": None,
            "face_processed_at": None,
        }

    def _temporary_image(self, name: str) -> Path:
        path = self.tmp_path / name
        path.write_bytes(f"synthetic-{name}".encode("ascii"))
        return path

    def _new_path(self, label: str) -> Path:
        self._path_counter += 1
        return self.tmp_path / f"{self._path_counter:03d}-{label}.sqlite"

    @staticmethod
    def _database_counts(db_path: Path) -> tuple[int, int, int]:
        with closing(sqlite3.connect(db_path)) as conn:
            return (
                int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]),
                int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}"
                    ).fetchone()[0]
                ),
                int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM {ASSET_IDENTITY_RETIREMENT_TABLE}"
                    ).fetchone()[0]
                ),
            )

    @staticmethod
    def _uuid(value: int) -> str:
        return f"00000000-0000-4000-8000-{value & 0xFFFFFFFFFFFF:012x}"


if __name__ == "__main__":
    unittest.main()
