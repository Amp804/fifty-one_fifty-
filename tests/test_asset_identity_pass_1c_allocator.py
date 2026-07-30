from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from library_manager.asset_identity import (
    ASSET_IDENTITY_RETIREMENT_TABLE,
    ASSET_IDENTITY_TABLE,
    install_asset_identity_schema,
    insert_asset_identity,
    retire_asset_identity,
)
from library_manager.db.controlled_writer import (
    SQLITE_MAX_INTEGER,
    ControlledSQLiteWriter,
)


FILES_DDL_AUTOINCREMENT = """
CREATE TABLE files (
    file_id INTEGER PRIMARY KEY AUTOINCREMENT,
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


class AssetIdentityPass1CAllocatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_writer_allocates_above_deleted_autoincrement_high_water(self) -> None:
        db_path = self.tmp_path / "autoincrement-high-water.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(FILES_DDL_AUTOINCREMENT)
            conn.execute(
                """
                CREATE TABLE conventional_evidence (
                    evidence_id INTEGER PRIMARY KEY,
                    file_id INTEGER NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            for value in (1, 2, 3):
                conn.execute(
                    """
                    INSERT INTO files (
                        path, root_name, relative_path, filename
                    ) VALUES (?, 'writer_root', ?, ?)
                    """,
                    (f"root/{value}.jpg", f"{value}.jpg", f"{value}.jpg"),
                )
            conn.execute(
                """
                INSERT INTO conventional_evidence (
                    evidence_id, file_id, payload
                ) VALUES (1, 3, 'historical evidence for deleted file 3')
                """
            )
            conn.execute("DELETE FROM files WHERE file_id = 3")
            conn.commit()
            self.assertEqual(self._files_sequence(conn), 3)

            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            for file_id in (1, 2):
                insert_asset_identity(
                    conn,
                    file_id,
                    asset_id_factory=lambda file_id=file_id: self._uuid(file_id),
                    assignment_source="pass1c.seed",
                )
            conn.commit()

        result = ControlledSQLiteWriter(
            db_path,
            asset_id_factory=lambda: self._uuid(4),
        ).apply_new_files(
            "writer_root",
            [
                {
                    "path": "root/new.jpg",
                    "root_name": "writer_root",
                    "relative_path": "new.jpg",
                    "filename": "new.jpg",
                }
            ],
        )

        self.assertEqual(result.inserted_file_ids, [4])
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(self._files_sequence(conn), 4)
            self.assertEqual(
                conn.execute(
                    "SELECT file_id, path FROM files ORDER BY file_id"
                ).fetchall(),
                [
                    (1, "root/1.jpg"),
                    (2, "root/2.jpg"),
                    (4, "root/new.jpg"),
                ],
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

    def test_controlled_registration_uses_binary_path_comparisons(self) -> None:
        db_path = self.tmp_path / "custom-path-collation.sqlite"
        custom_ddl = FILES_DDL_AUTOINCREMENT.replace(
            "path TEXT NOT NULL UNIQUE",
            "path TEXT COLLATE PASS1C_CUSTOM NOT NULL",
        )
        with closing(sqlite3.connect(db_path)) as conn:
            conn.create_collation(
                "PASS1C_CUSTOM",
                lambda left, right: (left > right) - (left < right),
            )
            conn.execute(custom_ddl)
            conn.execute(
                """
                CREATE UNIQUE INDEX files_path_binary_unique
                ON files(path COLLATE BINARY)
                """
            )
            install_asset_identity_schema(conn)

        row = {
            "path": "Root/Custom.jpg",
            "root_name": "writer_root",
            "relative_path": "Custom.jpg",
            "filename": "Custom.jpg",
        }
        writer = ControlledSQLiteWriter(db_path)
        inserted = writer.apply_new_files("writer_root", [row])
        repeated = writer.apply_new_files("writer_root", [row])

        self.assertEqual(inserted.inserted_file_ids, [1])
        self.assertEqual(repeated.inserted_count, 0)
        self.assertEqual(repeated.skipped_existing_count, 1)
        self.assertEqual(repeated.skipped_existing_rows[0]["file_id"], 1)

    def test_allocator_matches_case_variant_files_sequence_name(self) -> None:
        db_path = self.tmp_path / "case-variant.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE FiLeS (
                    file_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE asset_identity_retirements (
                    retired_file_id INTEGER NOT NULL
                )
                """
            )
            for value in (1, 2, 3):
                conn.execute(
                    "INSERT INTO FiLeS (path) VALUES (?)",
                    (f"root/{value}.jpg",),
                )
            conn.execute("DELETE FROM FiLeS WHERE file_id = 3")
            conn.commit()
            self.assertEqual(
                conn.execute(
                    """
                    SELECT name, seq
                    FROM main.sqlite_sequence
                    WHERE name = 'files' COLLATE NOCASE
                    """
                ).fetchone(),
                ("FiLeS", 3),
            )

            conn.execute("BEGIN IMMEDIATE")
            next_file_id = ControlledSQLiteWriter(db_path)._next_file_id(
                conn,
                requested_count=1,
            )
            self.assertEqual(next_file_id, 4)
            self.assertEqual(self._files_sequence(conn), 3)
            conn.rollback()

    def test_allocator_handles_absent_main_sequence_table(self) -> None:
        db_path = self.tmp_path / "no-sequence-table.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            self._create_minimal_allocator_tables(conn)
            conn.execute("INSERT INTO files VALUES (4, 'root/4.jpg')")
            conn.execute("INSERT INTO asset_identity_retirements VALUES (7)")
            conn.commit()
            self.assertIsNone(
                conn.execute(
                    """
                    SELECT 1
                    FROM main.sqlite_schema
                    WHERE name = 'sqlite_sequence'
                    """
                ).fetchone()
            )

            conn.execute("BEGIN IMMEDIATE")
            self.assertEqual(
                ControlledSQLiteWriter(db_path)._next_file_id(
                    conn,
                    requested_count=1,
                ),
                8,
            )
            conn.rollback()

    def test_allocator_handles_main_sequence_table_without_files_row(self) -> None:
        db_path = self.tmp_path / "no-files-sequence-row.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            self._create_minimal_allocator_tables(conn)
            conn.execute(
                "CREATE TABLE other (other_id INTEGER PRIMARY KEY AUTOINCREMENT)"
            )
            conn.execute("INSERT INTO other DEFAULT VALUES")
            conn.execute("INSERT INTO files VALUES (4, 'root/4.jpg')")
            conn.execute("INSERT INTO asset_identity_retirements VALUES (7)")
            conn.commit()
            self.assertIsNone(
                conn.execute(
                    """
                    SELECT seq
                    FROM main.sqlite_sequence
                    WHERE name = 'files' COLLATE NOCASE
                    """
                ).fetchone()
            )

            conn.execute("BEGIN IMMEDIATE")
            self.assertEqual(
                ControlledSQLiteWriter(db_path)._next_file_id(
                    conn,
                    requested_count=1,
                ),
                8,
            )
            conn.rollback()

    def test_allocator_ignores_temp_and_attached_sequence_decoys(self) -> None:
        db_path = self.tmp_path / "catalog-decoys.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            self._create_minimal_allocator_tables(conn)
            conn.execute("INSERT INTO files VALUES (4, 'root/4.jpg')")
            conn.execute("INSERT INTO asset_identity_retirements VALUES (7)")
            conn.execute(
                """
                CREATE TEMP TABLE files (
                    file_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO temp.files (file_id, path) VALUES (500, 'temp/500.jpg')"
            )
            conn.execute("ATTACH DATABASE ':memory:' AS auxiliary")
            conn.execute(
                """
                CREATE TABLE auxiliary.files (
                    file_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO auxiliary.files (
                    file_id, path
                ) VALUES (900, 'auxiliary/900.jpg')
                """
            )
            conn.commit()
            self.assertEqual(
                conn.execute(
                    """
                    SELECT seq
                    FROM temp.sqlite_sequence
                    WHERE name = 'files' COLLATE NOCASE
                    """
                ).fetchone()[0],
                500,
            )
            self.assertEqual(
                conn.execute(
                    """
                    SELECT seq
                    FROM auxiliary.sqlite_sequence
                    WHERE name = 'files' COLLATE NOCASE
                    """
                ).fetchone()[0],
                900,
            )

            conn.execute("BEGIN IMMEDIATE")
            self.assertEqual(
                ControlledSQLiteWriter(db_path)._next_file_id(
                    conn,
                    requested_count=1,
                ),
                8,
            )
            conn.rollback()

    def test_sequence_high_water_preserves_overflow_safety(self) -> None:
        db_path = self.tmp_path / "sequence-overflow.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE asset_identity_retirements (
                    retired_file_id INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO files (file_id, path) VALUES (?, 'root/max.jpg')",
                (SQLITE_MAX_INTEGER,),
            )
            conn.execute("DELETE FROM files WHERE file_id = ?", (SQLITE_MAX_INTEGER,))
            conn.commit()
            self.assertEqual(self._files_sequence(conn), SQLITE_MAX_INTEGER)

            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(
                OverflowError,
                "no permanent SQLite file_id values remain",
            ):
                ControlledSQLiteWriter(db_path)._next_file_id(
                    conn,
                    requested_count=1,
                )
            self.assertEqual(self._files_sequence(conn), SQLITE_MAX_INTEGER)
            conn.rollback()

    def test_two_three_and_five_writers_serialize_in_delete_and_wal(self) -> None:
        for journal_mode in ("DELETE", "WAL"):
            for writer_count in (2, 3, 5):
                with self.subTest(
                    journal_mode=journal_mode,
                    writer_count=writer_count,
                ):
                    db_path = self.tmp_path / (
                        f"writers-{journal_mode}-{writer_count}.sqlite"
                    )
                    with closing(sqlite3.connect(db_path)) as conn:
                        conn.execute(
                            f"PRAGMA journal_mode={journal_mode}"
                        )
                        conn.execute(FILES_DDL_AUTOINCREMENT)
                        install_asset_identity_schema(conn)

                    barrier = threading.Barrier(writer_count)

                    def register(index: int) -> int:
                        barrier.wait(timeout=10.0)
                        result = ControlledSQLiteWriter(db_path).apply_new_files(
                            "writer_root",
                            [
                                {
                                    "path": f"root/concurrent-{index}.jpg",
                                    "root_name": "writer_root",
                                    "relative_path": (
                                        f"concurrent-{index}.jpg"
                                    ),
                                    "filename": f"concurrent-{index}.jpg",
                                }
                            ],
                        )
                        self.assertEqual(result.inserted_count, 1)
                        return result.inserted_file_ids[0]

                    with ThreadPoolExecutor(
                        max_workers=writer_count
                    ) as executor:
                        allocated = list(
                            executor.map(register, range(writer_count))
                        )

                    self.assertEqual(
                        sorted(allocated),
                        list(range(1, writer_count + 1)),
                    )
                    with closing(sqlite3.connect(db_path)) as conn:
                        self.assertEqual(
                            conn.execute(
                                "PRAGMA journal_mode"
                            ).fetchone()[0].upper(),
                            journal_mode,
                        )
                        self.assertEqual(
                            conn.execute(
                                f"SELECT COUNT(*) FROM {ASSET_IDENTITY_TABLE}"
                            ).fetchone()[0],
                            writer_count,
                        )
                        self.assertEqual(
                            self._files_sequence(conn),
                            writer_count,
                        )

    def test_registration_racing_retirement_never_reuses_id(self) -> None:
        for journal_mode in ("DELETE", "WAL"):
            with self.subTest(journal_mode=journal_mode):
                db_path = self.tmp_path / (
                    f"registration-retirement-race-{journal_mode}.sqlite"
                )
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.execute(f"PRAGMA journal_mode={journal_mode}")
                    conn.execute("PRAGMA foreign_keys=ON")
                    conn.execute(FILES_DDL_AUTOINCREMENT)
                    install_asset_identity_schema(conn)
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        INSERT INTO files (
                            file_id, path, root_name, relative_path, filename
                        ) VALUES (1, 'root/old.jpg', 'writer_root',
                                  'old.jpg', 'old.jpg')
                        """
                    )
                    asset_id = insert_asset_identity(
                        conn,
                        1,
                        asset_id_factory=lambda: self._uuid(1),
                        assignment_source="pass1c.seed",
                    )
                    conn.commit()

                barrier = threading.Barrier(2)

                def retire() -> None:
                    with closing(sqlite3.connect(db_path)) as conn:
                        conn.execute("PRAGMA foreign_keys=ON")
                        barrier.wait(timeout=10.0)
                        conn.execute("BEGIN IMMEDIATE")
                        retire_asset_identity(
                            conn,
                            1,
                            expected_asset_id=asset_id,
                            retirement_action="file_retirement",
                            retirement_source="pass1c.race",
                            retirement_reason="concurrency regression",
                        )
                        conn.commit()

                def register() -> int:
                    barrier.wait(timeout=10.0)
                    result = ControlledSQLiteWriter(db_path).apply_new_files(
                        "writer_root",
                        [
                            {
                                "path": "root/new.jpg",
                                "root_name": "writer_root",
                                "relative_path": "new.jpg",
                                "filename": "new.jpg",
                            }
                        ],
                    )
                    self.assertEqual(result.inserted_count, 1)
                    return result.inserted_file_ids[0]

                with ThreadPoolExecutor(max_workers=2) as executor:
                    retirement_future = executor.submit(retire)
                    registration_future = executor.submit(register)
                    retirement_future.result(timeout=10.0)
                    allocated = registration_future.result(timeout=10.0)

                self.assertEqual(allocated, 2)
                with closing(sqlite3.connect(db_path)) as conn:
                    self.assertEqual(
                        conn.execute(
                            "SELECT file_id FROM files ORDER BY file_id"
                        ).fetchall(),
                        [(2,)],
                    )
                    self.assertEqual(
                        conn.execute(
                            f"""
                            SELECT file_id
                            FROM {ASSET_IDENTITY_TABLE}
                            ORDER BY file_id
                            """
                        ).fetchall(),
                        [(2,)],
                    )
                    self.assertEqual(
                        conn.execute(
                            f"""
                            SELECT retired_file_id
                            FROM {ASSET_IDENTITY_RETIREMENT_TABLE}
                            """
                        ).fetchall(),
                        [(1,)],
                    )

    @staticmethod
    def _create_minimal_allocator_tables(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE files (
                file_id INTEGER PRIMARY KEY,
                path TEXT NOT NULL UNIQUE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE asset_identity_retirements (
                retired_file_id INTEGER NOT NULL
            )
            """
        )

    @staticmethod
    def _files_sequence(conn: sqlite3.Connection) -> int:
        row = conn.execute(
            """
            SELECT MAX(seq)
            FROM main.sqlite_sequence
            WHERE name = 'files' COLLATE NOCASE
            """
        ).fetchone()
        if row is None or type(row[0]) is not int:
            raise AssertionError("expected an integer files sequence")
        return row[0]

    @staticmethod
    def _uuid(value: int) -> str:
        return f"00000000-0000-4000-8000-{value & 0xFFFFFFFFFFFF:012x}"


if __name__ == "__main__":
    unittest.main()
