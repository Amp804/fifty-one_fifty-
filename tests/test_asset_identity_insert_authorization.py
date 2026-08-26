from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from library_manager.asset_identity import (
    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
    ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL,
    ASSET_IDENTITY_TABLE,
    _execute_authorized_asset_identity_insert,
    insert_asset_identity,
    inspect_asset_identity_schema_connection,
    install_asset_identity_schema,
)


ASSIGNED_AT = "2026-08-26T12:34:56.789Z"
ASSIGNMENT_SOURCE = "authorization.test"


class AssetIdentityInsertAuthorizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "identity.sqlite"
        self._create_base_database(self.path)

    @staticmethod
    def _create_base_database(path: Path) -> None:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "CREATE TABLE files(file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)"
            )
            conn.executemany(
                "INSERT INTO files(file_id, path) VALUES (?, ?)",
                ((1, "root/one.jpg"), (2, "root/two.jpg")),
            )
            conn.commit()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_raw_insert_syntaxes_cannot_create_a_mapping(self) -> None:
        statements = (
            "INSERT INTO",
            "INSERT OR IGNORE INTO",
            "INSERT OR REPLACE INTO",
            "REPLACE INTO",
        )
        with self._installed_connection() as conn:
            for index, prefix in enumerate(statements, start=1):
                with self.subTest(prefix=prefix):
                    with self.assertRaisesRegex(
                        sqlite3.DatabaseError,
                        "controlled helper authorization",
                    ):
                        conn.execute(
                            self._insert_sql(prefix),
                            self._mapping(index),
                        )
                    conn.rollback()
                    self.assertEqual(self._identity_count(conn), 0)

    def test_controlled_helper_inserts_only_its_exact_bound_mapping(self) -> None:
        with self._installed_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            assigned = insert_asset_identity(
                conn,
                1,
                asset_id_factory=lambda: self._uuid(1),
                assignment_source=ASSIGNMENT_SOURCE,
            )
            conn.commit()
            self.assertEqual(assigned, self._uuid(1))
            self.assertEqual(
                conn.execute(
                    f"SELECT file_id, asset_id, assignment_source "
                    f"FROM {ASSET_IDENTITY_TABLE}"
                ).fetchall(),
                [(1, self._uuid(1), ASSIGNMENT_SOURCE)],
            )

    def test_wrong_file_uuid_or_source_cannot_use_an_exact_grant(self) -> None:
        cases = (
            ("wrong_file", self._mapping(2), self._mapping(1)),
            (
                "wrong_uuid",
                self._mapping(1),
                (1, self._uuid(2), ASSIGNED_AT, ASSIGNMENT_SOURCE, 1),
            ),
            (
                "wrong_source",
                self._mapping(1),
                (1, self._uuid(1), ASSIGNED_AT, "other.source", 1),
            ),
        )
        with self._installed_connection() as conn:
            for label, expected, attempted in cases:
                with self.subTest(case=label):
                    conn.execute("BEGIN IMMEDIATE")
                    with self.assertRaisesRegex(
                        sqlite3.IntegrityError,
                        "controlled helper authorization",
                    ):
                        _execute_authorized_asset_identity_insert(
                            conn,
                            self._insert_sql("INSERT INTO"),
                            attempted,
                            expected,
                        )
                    conn.rollback()
                    self.assertEqual(self._identity_count(conn), 0)

    def test_failed_grant_and_replay_leave_no_usable_authorization(self) -> None:
        expected = (999, self._uuid(9), ASSIGNED_AT, ASSIGNMENT_SOURCE, 1)
        with self._installed_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(
                sqlite3.IntegrityError,
                "existing file parent",
            ):
                _execute_authorized_asset_identity_insert(
                    conn,
                    self._insert_sql("INSERT INTO"),
                    expected,
                    expected,
                )
            with self.assertRaisesRegex(
                sqlite3.IntegrityError,
                "controlled helper authorization",
            ):
                conn.execute(self._insert_sql("INSERT INTO"), self._mapping(1))
            conn.rollback()
            self.assertEqual(self._identity_count(conn), 0)

    def test_rollback_removes_authorized_insert_and_does_not_retain_grant(self) -> None:
        with self._installed_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(
                conn,
                1,
                asset_id_factory=lambda: self._uuid(1),
                assignment_source=ASSIGNMENT_SOURCE,
            )
            conn.rollback()
            self.assertEqual(self._identity_count(conn), 0)
            with self.assertRaisesRegex(
                sqlite3.IntegrityError,
                "controlled helper authorization",
            ):
                conn.execute(self._insert_sql("INSERT INTO"), self._mapping(1))
            conn.rollback()

    def test_helper_temporarily_enables_and_restores_trusted_schema(self) -> None:
        with self._installed_connection() as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            self.assertEqual(conn.execute("PRAGMA trusted_schema").fetchone()[0], 0)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(
                conn,
                1,
                asset_id_factory=lambda: self._uuid(1),
                assignment_source=ASSIGNMENT_SOURCE,
            )
            self.assertEqual(conn.execute("PRAGMA trusted_schema").fetchone()[0], 0)
            conn.commit()
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute(self._insert_sql("INSERT INTO"), self._mapping(2))
            conn.rollback()

    def test_schema_inspection_requires_exact_authorization_trigger_and_no_extra(self) -> None:
        with self._installed_connection() as conn:
            self.assertTrue(
                inspect_asset_identity_schema_connection(conn)[
                    "controlled_insert_authorization_ready"
                ]
            )
            conn.execute(f"DROP TRIGGER {ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER}")
            missing = inspect_asset_identity_schema_connection(conn)
            self.assertFalse(missing["schema_ready"])
            self.assertIn(
                ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER,
                missing["missing_objects"],
            )

        altered_path = Path(self.tmp.name) / "altered.sqlite"
        self._create_base_database(altered_path)
        with self._installed_connection(altered_path) as conn:
            conn.execute(f"DROP TRIGGER {ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER}")
            conn.execute(
                ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL.replace(
                    "<> 1",
                    "< 0",
                )
            )
            altered = inspect_asset_identity_schema_connection(conn)
            self.assertFalse(altered["schema_ready"])
            self.assertFalse(altered["controlled_insert_authorization_ready"])

        unexpected_path = Path(self.tmp.name) / "unexpected.sqlite"
        self._create_base_database(unexpected_path)
        with self._installed_connection(unexpected_path) as conn:
            conn.execute(
                f"CREATE TRIGGER unexpected_identity_insert "
                f"BEFORE INSERT ON {ASSET_IDENTITY_TABLE} BEGIN SELECT 1; END"
            )
            unexpected = inspect_asset_identity_schema_connection(conn)
            self.assertFalse(unexpected["schema_ready"])
            self.assertEqual(unexpected["unexpected_identity_trigger_count"], 1)

    def test_existing_immutability_and_unrelated_file_writes_remain_enforced(self) -> None:
        with self._installed_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(
                conn,
                1,
                asset_id_factory=lambda: self._uuid(1),
                assignment_source=ASSIGNMENT_SOURCE,
            )
            conn.execute("INSERT INTO files(file_id, path) VALUES (3, 'root/three.jpg')")
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    f"UPDATE {ASSET_IDENTITY_TABLE} SET asset_id=? WHERE file_id=1",
                    (self._uuid(2),),
                )
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(f"DELETE FROM {ASSET_IDENTITY_TABLE} WHERE file_id=1")
            conn.rollback()
            self.assertEqual(
                conn.execute("SELECT path FROM files WHERE file_id=3").fetchone(),
                ("root/three.jpg",),
            )

    def _installed_connection(self, path: Path | None = None):
        connection = sqlite3.connect(path or self.path)
        connection.execute("PRAGMA foreign_keys=ON")
        install_asset_identity_schema(connection)
        return closing(connection)

    @staticmethod
    def _insert_sql(prefix: str) -> str:
        return f"""
            {prefix} {ASSET_IDENTITY_TABLE}
                (file_id, asset_id, assigned_at, assignment_source, schema_version)
            VALUES (?, ?, ?, ?, ?)
        """

    @staticmethod
    def _identity_count(conn: sqlite3.Connection) -> int:
        return int(
            conn.execute(
                f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}"
            ).fetchone()[0]
        )

    @classmethod
    def _mapping(cls, file_id: int) -> tuple[int, str, str, str, int]:
        return (file_id, cls._uuid(file_id), ASSIGNED_AT, ASSIGNMENT_SOURCE, 1)

    @staticmethod
    def _uuid(value: int) -> str:
        return f"00000000-0000-4000-8000-{value:012x}"
