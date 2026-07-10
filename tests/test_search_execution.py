from __future__ import annotations

from contextlib import closing
import json
import os
import shutil
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from library_manager.api.app import create_app
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.search_execution import BODY_CROP_REGION_TYPES, SearchExecutionOptions, execute_search


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class SearchExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self.config_path = Path(self.tmp.name) / "config.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(self.db_path),
                        "fixture_path": str(self.db_path),
                    },
                    "paths": {"reports_dir": str(Path(self.tmp.name) / "reports")},
                }
            ),
            encoding="utf-8",
        )
        self.previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(self.config_path)
        self._add_synthetic_image_embeddings()

    def tearDown(self) -> None:
        if self.previous_config is None:
            os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
        else:
            os.environ["LIBRARY_MANAGER_CONFIG"] = self.previous_config
        self.tmp.cleanup()

    def _add_synthetic_image_embeddings(self) -> None:
        rows = [
            (101, _blob([1.0, 0.0, 0.0, 0.0])),
            (103, _blob([0.8, 0.6, 0.0, 0.0])),
            (104, _blob([0.0, 1.0, 0.0, 0.0])),
        ]
        with closing(sqlite3.connect(self.db_path)) as conn:
            for file_id, blob in rows:
                conn.execute(
                    """
                    INSERT INTO image_embeddings (
                        file_id, model, model_kind, embedding, embedding_dim, status, error,
                        root_name, path, width, height, image_pixels, processed_at
                    )
                    SELECT file_id, 'fixture-global', 'full_image', ?, 4, 'ready', NULL,
                           root_name, path, width, height, image_pixels, '2026-07-09T00:00:00Z'
                    FROM files
                    WHERE file_id = ?
                    """,
                    (blob, file_id),
                )
            conn.commit()

    def test_api_executes_fixture_backed_global_similarity(self) -> None:
        client = TestClient(create_app())
        response = client.get(
            "/search/execute/global_image_similarity_search?profile=fixture&anchor_file_id=101&candidate_limit=10&limit=2"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertFalse(data["database_written"])
        self.assertEqual(data["method"], "read_only_exact_cosine_global_image")
        self.assertEqual(data["results"][0]["file_id"], 103)
        self.assertGreater(data["results"][0]["similarity"], data["results"][1]["similarity"])

    def test_blocked_response_when_schema_or_runtime_data_is_missing(self) -> None:
        stock = execute_search(
            ReadOnlySQLite(FIXTURE),
            SearchExecutionOptions(
                search_id="global_image_similarity_search",
                anchor_file_id=101,
                candidate_limit=5,
            ),
        )
        self.assertEqual(stock["status"], "blocked")
        self.assertIn("No populated global image embedding table is available", stock["blocked_reasons"])

        watermark = execute_search(ReadOnlySQLite(FIXTURE), SearchExecutionOptions(search_id="watermark_filter", limit=5))
        self.assertEqual(watermark["status"], "blocked")
        self.assertTrue(any("watermark_annotations" in reason for reason in watermark["blocked_reasons"]))

    def test_body_modes_return_blocked_or_partial_cleanly_on_fixture(self) -> None:
        db = ReadOnlySQLite(FIXTURE)
        for search_id in ("body_framing_search", "person_bbox_search", "full_body_candidate_search", "body_crop_candidate_search"):
            result = execute_search(db, SearchExecutionOptions(search_id=search_id, limit=5))
            self.assertEqual(result["status"], "blocked")
            self.assertTrue(result["blocked_reasons"])
            self.assertFalse(result["database_written"])

    def test_body_crop_candidate_search_excludes_face_and_head_regions(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "face", 1.0, 10, 20, 30, 40, 20, 20, 100, 200),
                (2, 101, "head", 0.95, 11, 21, 31, 41, 20, 20, 100, 200),
                (3, 103, "upper_body", 0.80, 12, 22, 52, 82, 40, 60, 100, 200),
                (4, 104, "full_person", 0.70, 13, 23, 63, 123, 50, 100, 100, 200),
            ]
        )
        before = _count(self.db_path, "pose_derived_regions")
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10))
        after = _count(self.db_path, "pose_derived_regions")
        self.assertEqual(before, after)
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["database_written"])
        region_types = [item["metadata"]["region_type"] for item in result["results"]]
        self.assertEqual(region_types, ["upper_body", "full_person"])
        for region_type in region_types:
            self.assertIn(region_type, BODY_CROP_REGION_TYPES)
        self.assertNotIn("face", region_types)
        self.assertNotIn("head", region_types)
        metadata = result["results"][0]["metadata"]
        self.assertEqual(metadata["region_id"], 3)
        self.assertEqual(metadata["bbox"], {"x1": 12.0, "y1": 22.0, "x2": 52.0, "y2": 82.0})
        self.assertEqual(metadata["crop_width"], 40)
        self.assertEqual(metadata["crop_height"], 60)
        self.assertEqual(metadata["source_width"], 100)
        self.assertEqual(metadata["source_height"], 200)
        self.assertIn("upper_body crop is marked usable", result["results"][0]["reason"])

    def test_body_crop_candidate_search_is_partial_when_only_face_head_regions_exist(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "face", 1.0, 10, 20, 30, 40, 20, 20, 100, 200),
                (2, 103, "head", 0.95, 11, 21, 31, 41, 20, 20, 100, 200),
            ]
        )
        before = _count(self.db_path, "pose_derived_regions")
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10))
        after = _count(self.db_path, "pose_derived_regions")
        self.assertEqual(before, after)
        self.assertEqual(result["status"], "partially_available")
        self.assertFalse(result["database_written"])
        self.assertEqual(result["returned"], 0)
        self.assertTrue(any("Face and head regions are intentionally excluded" in reason for reason in result["blocked_reasons"]))

    def test_person_bbox_search_still_returns_person_records(self) -> None:
        self._create_image_regions()
        before = _count(self.db_path, "image_regions")
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="person_bbox_search", limit=10))
        after = _count(self.db_path, "image_regions")
        self.assertEqual(before, after)
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["database_written"])
        region_types = [item["metadata"]["region_type"] for item in result["results"]]
        self.assertEqual(region_types, ["person"])
        self.assertNotIn("face_primary", region_types)
        self.assertEqual(result["results"][0]["metadata"]["region_id"], 2)

    def test_pose_similarity_does_not_synthesize_scores_from_labels(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE pose_derived_labels (
                    file_id INTEGER,
                    person_instance_id INTEGER,
                    posture_label TEXT,
                    orientation_label TEXT,
                    crop_label TEXT
                )
                """
            )
            conn.executemany(
                """
                INSERT INTO pose_derived_labels (
                    file_id, person_instance_id, posture_label, orientation_label, crop_label
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (101, 1, "standing", "frontal", "full_body"),
                    (103, 1, "standing", "frontal", "full_body"),
                ],
            )
            conn.commit()
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(search_id="pose_similarity_search", anchor_file_id=101, candidate_limit=5),
        )
        self.assertEqual(result["capability_status"], "available")
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(any("does not synthesize similarity" in reason for reason in result["blocked_reasons"]))
        self.assertFalse(result["database_written"])

    def test_label_propagation_queue_is_read_only(self) -> None:
        before = _count(self.db_path, "image_tags")
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="label_propagation_queue",
                seed_tag="portrait",
                candidate_limit=10,
                limit=2,
                min_similarity=0.0,
            ),
        )
        after = _count(self.db_path, "image_tags")
        self.assertEqual(before, after)
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["database_written"])
        self.assertTrue(result["results"])
        self.assertIn("no label is written", result["results"][0]["reason"])

    def test_conservative_limits_are_enforced(self) -> None:
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="global_image_similarity_search",
                anchor_file_id=101,
                candidate_limit=50_000,
                limit=500,
            ),
        )
        self.assertEqual(result["limit"], 100)
        self.assertEqual(result["candidate_limit"], 10_000)

    def test_review_html_is_metadata_only(self) -> None:
        client = TestClient(create_app())
        response = client.get(
            "/search/review/global_image_similarity_search.html?profile=fixture&anchor_file_id=101&candidate_limit=10&limit=2"
        )
        self.assertEqual(response.status_code, 200)
        html = response.text.lower()
        self.assertIn("read-only review output", html)
        self.assertNotIn("<img", html)

    def _create_pose_derived_regions(self, rows: list[tuple[int, int, str, float, float, float, float, float, int, int, int, int]]) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE pose_derived_regions (
                    derived_region_id INTEGER,
                    file_id INTEGER,
                    person_instance_id INTEGER,
                    candidate_id INTEGER,
                    region_type TEXT,
                    x1 REAL,
                    y1 REAL,
                    x2 REAL,
                    y2 REAL,
                    crop_width INTEGER,
                    crop_height INTEGER,
                    source_width INTEGER,
                    source_height INTEGER,
                    anchor_confidence REAL,
                    region_visible INTEGER,
                    region_truncated INTEGER,
                    region_usable INTEGER,
                    usable_for_embedding INTEGER
                )
                """
            )
            for derived_region_id, file_id, region_type, confidence, x1, y1, x2, y2, crop_width, crop_height, source_width, source_height in rows:
                conn.execute(
                    """
                    INSERT INTO pose_derived_regions (
                        derived_region_id, file_id, person_instance_id, candidate_id, region_type,
                        x1, y1, x2, y2, crop_width, crop_height, source_width, source_height,
                        anchor_confidence, region_visible, region_truncated, region_usable, usable_for_embedding
                    )
                    VALUES (?, ?, 1, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 1, 1)
                    """,
                    (derived_region_id, file_id, region_type, x1, y1, x2, y2, crop_width, crop_height, source_width, source_height, confidence),
                )
            conn.commit()

    def _create_image_regions(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE image_regions (
                    region_id INTEGER,
                    file_id INTEGER,
                    region_type TEXT,
                    region_index INTEGER,
                    detector_model TEXT,
                    detector_version TEXT,
                    confidence REAL,
                    bbox_x1 REAL,
                    bbox_y1 REAL,
                    bbox_x2 REAL,
                    bbox_y2 REAL,
                    bbox_coordinate_type TEXT,
                    source_width INTEGER,
                    source_height INTEGER,
                    crop_width INTEGER,
                    crop_height INTEGER
                )
                """
            )
            conn.executemany(
                """
                INSERT INTO image_regions (
                    region_id, file_id, region_type, region_index, detector_model, detector_version,
                    confidence, bbox_x1, bbox_y1, bbox_x2, bbox_y2, bbox_coordinate_type,
                    source_width, source_height, crop_width, crop_height
                )
                VALUES (?, ?, ?, 0, 'fixture-detector', '1', ?, ?, ?, ?, ?, 'xyxy', 100, 200, 50, 100)
                """,
                [
                    (1, 101, "face_primary", 0.99, 10, 20, 30, 40),
                    (2, 103, "person", 0.90, 12, 22, 62, 122),
                ],
            )
            conn.commit()


def _blob(values: list[float]) -> bytes:
    return struct.pack("<" + "f" * len(values), *values)


def _count(path: Path, table: str) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
