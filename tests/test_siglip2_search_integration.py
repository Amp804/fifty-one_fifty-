from __future__ import annotations

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest

from library_manager.config import AppConfig, DatabaseConfig, PathsConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.search_execution import SearchExecutionOptions, execute_search
from library_manager.siglip2_current_location import (
    SIGLIP2_CONFIGURED_PREPROCESSING_PREFIX,
    SIGLIP2_L2_NORMALIZATION_POLICY,
    SIGLIP2_NO_NORMALIZATION_POLICY,
    SIGLIP2_OUTPUT_ENCODING,
    SIGLIP2_PREPROCESSING_POLICY,
    SIGLIP2_WHOLE_IMAGE_DIMENSION,
    SIGLIP2_WHOLE_IMAGE_MODEL,
)
from library_manager.siglip2_result_persistence import install_siglip2_current_receipt_schema


class SigLIP2SearchIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.db_path = self.base / "search.sqlite"
        self.config = AppConfig(
            database=DatabaseConfig(production_path=self.base / "production.sqlite", fixture_path=self.db_path),
            paths=PathsConfig(reports_dir=self.base / "reports"),
            library_roots=[],
        )
        self.revision = "a" * 40
        self.processor = "sha256:" + "b" * 64
        self.vector = struct.pack(f"<{SIGLIP2_WHOLE_IMAGE_DIMENSION}f", 1.0, *([0.0] * (SIGLIP2_WHOLE_IMAGE_DIMENSION - 1)))
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE,
                    root_name TEXT NOT NULL, relative_path TEXT NOT NULL,
                    parent_folder TEXT, filename TEXT, width INTEGER, height INTEGER,
                    missing INTEGER DEFAULT 0
                );
                CREATE TABLE image_embeddings (
                    file_id INTEGER, model TEXT, model_kind TEXT, embedding BLOB,
                    embedding_dim INTEGER, status TEXT
                );
                """
            )
            for file_id in (1, 2, 3, 4, 5):
                conn.execute(
                    "INSERT INTO files(file_id,path,root_name,relative_path,parent_folder,filename,width,height,missing) VALUES (?,?,?,?,?,?,?,?,0)",
                    (file_id, f"G:/root/{file_id}.jpg", "ig", f"{file_id}.jpg", "", f"{file_id}.jpg", 3, 2),
                )
            install_siglip2_current_receipt_schema(conn, target_path=self.db_path, config=self.config)
            self._insert_receipt(conn, 1, self.vector)
            self._insert_receipt(conn, 2, self.vector)
            self._insert_receipt(conn, 5, self.vector)
            self._insert_receipt(conn, 4, b"bad", embedding_dim=1, output_encoding="wrong_v1")
            conn.execute(
                "INSERT INTO image_embeddings(file_id,model,model_kind,embedding,embedding_dim,status) VALUES (1,?,?,?,?,?)",
                (SIGLIP2_WHOLE_IMAGE_MODEL, "full_image", self.vector, SIGLIP2_WHOLE_IMAGE_DIMENSION, "embedded"),
            )
            conn.execute(
                "INSERT INTO image_embeddings(file_id,model,model_kind,embedding,embedding_dim,status) VALUES (3,?,?,?,?,?)",
                (SIGLIP2_WHOLE_IMAGE_MODEL, "full_image", self.vector, SIGLIP2_WHOLE_IMAGE_DIMENSION, "embedded"),
            )
            conn.commit()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _insert_receipt(self, conn: sqlite3.Connection, file_id: int, embedding: bytes, *, embedding_dim: int = SIGLIP2_WHOLE_IMAGE_DIMENSION, output_encoding: str = SIGLIP2_OUTPUT_ENCODING,
                        normalization: str = SIGLIP2_NO_NORMALIZATION_POLICY, preprocessing: str = SIGLIP2_PREPROCESSING_POLICY) -> None:
        conn.execute(
            """INSERT INTO siglip2_current_embedding_receipts
               (file_id,asset_id,content_sha256,byte_count,model_identity,model_revision,
                preprocessing_identity,processor_config_identity,output_encoding,normalization_policy,
                embedding_dim,embedding,embedding_sha256,job_id,processed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                file_id,
                f"123e4567-e89b-42d3-a456-4266141740{file_id}",
                hashlib.sha256(f"content-{file_id}".encode()).hexdigest(),
                10,
                SIGLIP2_WHOLE_IMAGE_MODEL,
                self.revision,
                preprocessing,
                self.processor,
                output_encoding,
                normalization,
                embedding_dim,
                embedding,
                hashlib.sha256(embedding).hexdigest(),
                f"job-{file_id}",
                "2026-09-02T00:00:00+00:00",
            ),
        )

    def _options(self, **overrides: object) -> SearchExecutionOptions:
        values: dict[str, object] = {
            "search_id": "global_image_similarity_search",
            "anchor_file_id": 1,
            "candidate_limit": 10,
            "limit": 10,
            "embedding_model_identity": SIGLIP2_WHOLE_IMAGE_MODEL,
            "embedding_model_revision": self.revision,
            "embedding_preprocessing_identity": SIGLIP2_PREPROCESSING_POLICY,
            "embedding_processor_config_identity": self.processor,
            "embedding_normalization_policy": SIGLIP2_NO_NORMALIZATION_POLICY,
        }
        values.update(overrides)
        return SearchExecutionOptions(**values)  # type: ignore[arg-type]

    def test_real_search_consumes_trusted_receipt_and_precedes_legacy(self) -> None:
        result = execute_search(ReadOnlySQLite(self.db_path), self._options())
        self.assertEqual(result["status"], "ok")
        self.assertEqual([row["file_id"] for row in result["results"]], [2, 5])
        self.assertEqual(result["results"][0]["metadata"]["embedding_source"], "siglip2_current_embedding_receipts")
        self.assertEqual(result["results"][0]["metadata"]["embedding_processor_config_identity"], self.processor)

    def test_legacy_behavior_remains_without_explicit_trusted_policy(self) -> None:
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(search_id="global_image_similarity_search", anchor_file_id=1, candidate_limit=10, limit=10),
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual([row["file_id"] for row in result["results"]], [3])
        self.assertEqual(result["results"][0]["metadata"]["embedding_source"], "image_embeddings")

    def test_wrong_revision_or_processor_is_not_substituted(self) -> None:
        for field, value in (("embedding_model_revision", "c" * 40), ("embedding_processor_config_identity", "sha256:" + "d" * 64)):
            with self.subTest(field=field):
                result = execute_search(ReadOnlySQLite(self.db_path), self._options(**{field: value}))
                self.assertEqual(result["status"], "blocked")
                self.assertIn("Anchor embedding was not found", " ".join(result["blocked_reasons"]))

    def test_invalid_dimension_and_encoding_are_not_trusted(self) -> None:
        result = execute_search(ReadOnlySQLite(self.db_path), self._options(anchor_file_id=4))
        self.assertEqual(result["status"], "blocked")
        self.assertIn("Anchor embedding was not found", " ".join(result["blocked_reasons"]))

    def test_path_move_does_not_invalidate_file_id_vector_and_legacy_rows_unchanged(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            before = conn.execute("SELECT embedding FROM image_embeddings ORDER BY file_id").fetchall()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE files SET path=?, relative_path=? WHERE file_id=2", ("G:/root/moved.jpg", "moved.jpg"))
            conn.commit()
        result = execute_search(ReadOnlySQLite(self.db_path), self._options())
        self.assertEqual([row["file_id"] for row in result["results"]], [2, 5])
        with closing(sqlite3.connect(self.db_path)) as conn:
            after = conn.execute("SELECT embedding FROM image_embeddings ORDER BY file_id").fetchall()
        self.assertEqual(before, after)

    def test_equal_vectors_for_distinct_file_ids_remain_distinct_candidates(self) -> None:
        result = execute_search(ReadOnlySQLite(self.db_path), self._options())
        self.assertEqual([row["file_id"] for row in result["results"]], [2, 5])
        self.assertEqual(len({row["file_id"] for row in result["results"]}), 2)

    def test_l2_and_explicit_historical_search_preserve_cosine_without_pool_mixing(self) -> None:
        policy_key = SIGLIP2_CONFIGURED_PREPROCESSING_PREFIX + "d" * 64
        unit = struct.pack("<1152f", 0.6, 0.8, *([0.0] * 1150))
        raw = struct.pack("<1152f", 3.0, 4.0, *([0.0] * 1150))
        with closing(sqlite3.connect(self.db_path)) as conn:
            for fid in (1, 2, 4):
                self._insert_receipt(conn, fid, raw if fid == 4 else unit,
                                     normalization=SIGLIP2_L2_NORMALIZATION_POLICY, preprocessing=policy_key)
            conn.execute("UPDATE image_embeddings SET embedding=?, model_kind='siglip' WHERE file_id=3", (raw,))
            conn.execute("CREATE TABLE file_visual_embeddings(file_id INTEGER,embedding BLOB,status TEXT)")
            conn.execute("INSERT INTO file_visual_embeddings VALUES (1,?,'embedded')", (unit,))
            conn.commit()
        before = self.db_path.read_bytes()
        db = ReadOnlySQLite(self.db_path)
        current = execute_search(db, self._options(embedding_preprocessing_identity=policy_key,
                         embedding_normalization_policy=SIGLIP2_L2_NORMALIZATION_POLICY))
        self.assertEqual([row["file_id"] for row in current["results"]], [2])
        self.assertIn("finite unit vector", str(current["warnings"]))
        reference_raw = execute_search(db, self._options())
        self.assertEqual([row["file_id"] for row in reference_raw["results"]], [2, 5])
        legacy = execute_search(db, SearchExecutionOptions(search_id="global_image_similarity_search",
                                anchor_file_id=1, candidate_limit=10, limit=10, legacy_siglip2=True))
        self.assertEqual([row["file_id"] for row in legacy["results"]], [3])
        self.assertAlmostEqual(legacy["results"][0]["score"], .6, places=6)
        self.assertEqual(legacy["results"][0]["metadata"]["embedding_provenance"], "legacy_unverified")
        self.assertIsNone(legacy["results"][0]["metadata"].get("embedding_model_version"))
        self.assertEqual(self.db_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
