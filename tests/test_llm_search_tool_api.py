from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import library_manager.llm_tool_app as llm_tool_app
from library_manager.api.app import create_app as create_main_app
from library_manager.llm_tool_projection import (
    SAFE_METADATA_FIELDS,
    TOOL_CRITERIA_FIELDS,
    TOOL_RESULT_FIELDS,
    TOOL_RESULT_ROW_FIELDS,
    project_tool_response,
)


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class LLMSearchToolApiTests(unittest.TestCase):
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
                    "library_roots": [
                        {
                            "root_id": "ig",
                            "name": "Instagram",
                            "database_root_name": "ig",
                            "path": str(Path(self.tmp.name) / "roots" / "ig"),
                            "role": "library",
                            "enabled": True,
                            "order": 0,
                        },
                        {
                            "root_id": "decided",
                            "name": "Decided",
                            "database_root_name": "decided",
                            "path": str(Path(self.tmp.name) / "roots" / "decided"),
                            "role": "library",
                            "enabled": True,
                            "order": 1,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        for root in ("ig", "decided"):
            (Path(self.tmp.name) / "roots" / root).mkdir(parents=True, exist_ok=True)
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

    def _add_body_crop_fixture(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE pose_derived_regions (
                    derived_region_id INTEGER PRIMARY KEY,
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
            conn.execute(
                """
                INSERT INTO pose_derived_regions (
                    derived_region_id, file_id, person_instance_id, candidate_id, region_type,
                    x1, y1, x2, y2, crop_width, crop_height, source_width, source_height,
                    anchor_confidence, region_visible, region_truncated, region_usable, usable_for_embedding
                )
                VALUES (1, 101, 1, 1, 'upper_body', 10, 20, 90, 180, 80, 160, 100, 200, 1.0, 1, 0, 1, 1)
                """
            )
            conn.commit()

    def test_openapi_exposes_only_approved_tool_routes(self) -> None:
        app = llm_tool_app.create_app(profile="fixture")
        schema = app.openapi()
        self.assertEqual(
            set(schema["paths"]),
            {
                "/tools/library-search/context",
                "/tools/library-search/estimate",
                "/tools/library-search/execute-small",
            },
        )
        operation_ids = {
            schema["paths"]["/tools/library-search/context"]["get"]["operationId"],
            schema["paths"]["/tools/library-search/estimate"]["post"]["operationId"],
            schema["paths"]["/tools/library-search/execute-small"]["post"]["operationId"],
        }
        self.assertEqual(
            operation_ids,
            {
                "get_library_search_context",
                "estimate_library_search",
                "execute_small_library_search",
            },
        )
        self.assertEqual(len(operation_ids), 3)
        estimate_schema = schema["components"]["schemas"]["LibrarySearchEstimateBody"]
        execute_schema = schema["components"]["schemas"]["LibrarySearchExecuteSmallBody"]
        self.assertNotIn("profile", estimate_schema["properties"])
        self.assertNotIn("estimate_only", estimate_schema["properties"])
        self.assertNotIn("allow_large_search", estimate_schema["properties"])
        self.assertNotIn("export_manifest", estimate_schema["properties"])
        self.assertNotIn("profile", execute_schema["properties"])
        self.assertNotIn("estimate_only", execute_schema["properties"])
        self.assertNotIn("allow_large_search", execute_schema["properties"])
        self.assertNotIn("export_manifest", execute_schema["properties"])
        for path in schema["paths"]:
            self.assertFalse(path.startswith("/ingestion"))
            self.assertFalse(path.startswith("/relocation"))
            self.assertFalse(path.startswith("/search/execute"))
            self.assertFalse(path.startswith("/search/capabilities"))

    def test_context_exposes_only_callable_modes_and_redacts_paths(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        response = client.get("/tools/library-search/context")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        data = payload["data"]
        self.assertTrue(data["read_only"])
        self.assertFalse(data["database_written"])
        self.assertEqual(data["execution_mode_count"], 9)
        self.assertEqual(
            [item["id"] for item in data["execution_modes"]],
            [
                "global_image_similarity_search",
                "outfit_similarity_search",
                "setting_similarity_search",
                "body_framing_search",
                "person_bbox_search",
                "full_body_candidate_search",
                "body_crop_candidate_search",
                "watermark_filter",
                "label_propagation_queue",
            ],
        )
        self.assertEqual([item["id"] for item in data["deferred_modes"]], ["pose_similarity_search"])
        self.assertTrue(any(item["logical_root_id"] == "ig" for item in data["configured_roots"]))
        self.assertTrue(any(item["display_name"] == "Instagram" for item in data["configured_roots"]))
        for root in data["configured_roots"]:
            self.assertNotIn("path", root)
            self.assertNotIn("absolute_path", root)
            self.assertNotIn("database_root_name", root)
        self.assertNotIn("db_path", data)
        self.assertNotIn("production_database", data)
        self.assertTrue(data["tag_storage"]["available"])
        self.assertEqual(data["tag_storage"]["reason"], "Stored tag evidence is available for search criteria.")
        self.assertNotIn("not executable", data["tag_storage"]["reason"].lower())
        body_crop = next(item for item in data["execution_modes"] if item["id"] == "body_crop_candidate_search")
        self.assertEqual(body_crop["request_contract"]["body_crop_result_window"]["requested_window"], "offset + limit")
        self.assertIn("would_run=false", body_crop["request_contract"]["body_crop_result_window"]["estimate_only_behavior"])
        similarity = next(
            item for item in data["execution_modes"] if item["id"] == "global_image_similarity_search"
        )
        self.assertTrue(similarity["request_contract"]["supports_offset"])
        self.assertEqual(
            similarity["request_contract"]["bounded_result_window"]["requested_window"],
            "offset + limit",
        )
        self.assertEqual(
            similarity["request_contract"]["person_diversification"]["availability"],
            "available",
        )
        self.assertEqual(
            similarity["request_contract"]["person_diversification"]["authoritative_combinations"],
            [
                {"source": "manual", "link_type": "manual_confirmed"},
                {"source": "ig_parent_folder", "link_type": "home_folder_member"},
            ],
        )
        self.assertEqual(
            set(data),
            {
                "read_only",
                "database_written",
                "execution_mode_count",
                "execution_modes",
                "deferred_modes",
                "configured_roots",
                "tag_storage",
                "hard_caps",
                "criteria_policy",
                "read_only_rules",
            },
        )
        for mode in data["execution_modes"]:
            request_contract = mode["request_contract"]
            self.assertNotIn("anchor_path", request_contract["request_options"])
            self.assertNotIn("allow_large_search", request_contract["request_options"])
            self.assertNotIn("estimate_only", request_contract["request_options"])
            self.assertNotIn("export_manifest", request_contract["request_options"])
        self.assertEqual(
            data["deferred_modes"][0]["execution_reason"],
            "This mode is deferred and is not callable through the tool API.",
        )
        _assert_projected_safe(self, payload, physical_paths=_configured_physical_paths(self.tmp.name, self.db_path))

    def test_context_projection_replaces_hostile_capability_and_storage_details(self) -> None:
        hostile_context = {
            "profile": "production",
            "read_only": True,
            "database_written": False,
            "execution_modes": [
                {
                    "id": "global_image_similarity_search",
                    "name": "G:\\private\\name",
                    "description": "SELECT * FROM image_embeddings",
                    "execution_supported": True,
                    "execution_state": "available",
                    "execution_reason": "C:\\private\\library.sqlite",
                    "can_estimate_without_scoring": True,
                    "supports_large_search_preflight": True,
                    "request_contract": {
                        "request_options": ["anchor_file_id", "anchor_path", "allow_large_search", "estimate_only"],
                        "hard_caps": {"limit": 100, "candidate_limit": 10000},
                    },
                }
            ],
            "deferred_modes": [
                {
                    "id": "pose_similarity_search",
                    "name": "pose_derived_regions",
                    "description": "\\\\server\\share\\private",
                    "execution_state": "deferred",
                    "execution_reason": "missing object: pose_derived_regions",
                }
            ],
            "configured_roots": [
                {
                    "root_id": "ig",
                    "root_name": "Instagram",
                    "display_name": "Instagram",
                    "path": "G:\\photo_data\\working_sets\\ig",
                    "enabled": True,
                }
            ],
            "tag_storage": {
                "available": True,
                "reason": "image_tags table is present in C:\\private\\library.sqlite",
            },
            "hard_caps": {"limit": 100, "candidate_limit": 10000},
            "criteria_policy": ["PRAGMA table_info(image_tags)"],
            "read_only_rules": ["file:///G:/private"],
        }
        with mock.patch("library_manager.llm_tool_app._build_context", return_value=hostile_context):
            client = TestClient(llm_tool_app.create_app(profile="fixture"))
            response = client.get("/tools/library-search/context")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["execution_modes"][0]["name"], "Global Image Similarity Search")
        self.assertEqual(data["configured_roots"][0]["logical_root_id"], "ig")
        self.assertEqual(data["tag_storage"]["reason"], "Stored tag evidence is available for search criteria.")
        _assert_projected_safe(
            self,
            payload,
            physical_paths=("G:\\private", "C:\\private", "\\\\server\\share", "G:\\photo_data"),
        )

    def test_estimate_forces_estimate_only_and_never_scores(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        with mock.patch("library_manager.search_execution.cosine_similarity", side_effect=AssertionError("scoring should not run")):
            response = client.post(
                "/tools/library-search/estimate",
                json={
                    "search_mode": "global_image_similarity_search",
                    "anchor_file_id": 101,
                    "candidate_limit": 10,
                    "limit": 5,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["read_only"])
        self.assertFalse(data["database_written"])
        self.assertIn("candidate_count_estimate", data)
        self.assertTrue(data["would_run"])
        self.assertNotIn("profile", data.get("criteria", {}))
        self.assertEqual(set(data), set(TOOL_RESULT_FIELDS))
        self.assertEqual(set(data["criteria"]), set(TOOL_CRITERIA_FIELDS))
        _assert_projected_safe(self, payload, physical_paths=_configured_physical_paths(self.tmp.name, self.db_path))

    def test_estimate_projects_blocked_and_partially_available_results(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        for status in ("blocked", "partially_available"):
            with self.subTest(status=status):
                raw = _executor_result(status=status, returned=0, scanned=0, results=[])
                raw.update(
                    {
                        "method": "read_only_exact_cosine_global_image",
                        "parameters": {"anchor_path": "G:\\private\\anchor.jpg", "profile": "production"},
                        "capability": {"missing_requirements": ["image_embeddings"]},
                        "blocked_reasons": ["SELECT * FROM image_embeddings at G:\\private\\library.sqlite"],
                        "warnings": ["\\\\server\\share\\private"],
                    }
                )
                with mock.patch("library_manager.llm_tool_app.execute_search", return_value=raw):
                    response = client.post(
                        "/tools/library-search/estimate",
                        json={
                            "search_mode": "global_image_similarity_search",
                            "anchor_file_id": 101,
                            "candidate_limit": 10,
                            "limit": 5,
                        },
                    )
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["data"]["status"], status)
                self.assertEqual(payload["data"]["returned"], 0)
                self.assertEqual(payload["data"]["scanned"], 0)
                _assert_projected_safe(self, payload, physical_paths=("G:\\private", "\\\\server\\share"))

    def test_execute_small_estimates_before_execution_and_caps_limits(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        estimate_result = {
            "status": "ok",
            "read_only": True,
            "database_written": False,
            "returned": 0,
            "scanned": 0,
            "would_run": True,
            "would_exceed_threshold": False,
            "candidate_count_estimate": 1,
            "criteria": {},
            "results": [],
            "blocked_reasons": [],
            "warnings": [],
            "suggestions": [],
            "timing_ms": {"total": 0.0},
        }
        final_result = {
            "status": "ok",
            "read_only": True,
            "database_written": False,
            "returned": 1,
            "scanned": 1,
            "would_run": True,
            "would_exceed_threshold": False,
            "criteria": {},
            "results": [{"file_id": 101}],
            "blocked_reasons": [],
            "warnings": [],
            "suggestions": [],
            "timing_ms": {"total": 0.0},
        }
        with mock.patch("library_manager.llm_tool_app.execute_search", side_effect=[estimate_result, final_result]) as mocked_execute:
            response = client.post(
                "/tools/library-search/execute-small",
                json={
                    "search_mode": "body_crop_candidate_search",
                    "limit": 5,
                    "candidate_limit": 250,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["read_only"])
        self.assertFalse(data["database_written"])
        self.assertEqual(data["returned"], 1)
        self.assertEqual(data["preflight"]["candidate_count_estimate"], 1)
        self.assertEqual(mocked_execute.call_count, 2)
        first_overrides = mocked_execute.call_args_list[0].kwargs["option_overrides"]
        second_overrides = mocked_execute.call_args_list[1].kwargs["option_overrides"]
        request_body = mocked_execute.call_args_list[1].args[1]
        self.assertTrue(first_overrides["estimate_only"])
        self.assertFalse(first_overrides["allow_large_search"])
        self.assertEqual(first_overrides["large_search_threshold"], 50000)
        self.assertFalse(second_overrides["estimate_only"])
        self.assertFalse(second_overrides["allow_large_search"])
        self.assertEqual(request_body.limit, 5)
        self.assertEqual(request_body.candidate_limit, 250)

    def test_execute_small_projects_safe_rows_and_preserves_preflight_bounds(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        estimate_result = _executor_result(
            search_id="body_crop_candidate_search",
            status="ok",
            returned=0,
            scanned=0,
            results=[],
            candidate_count_estimate=2,
        )
        final_result = _executor_result(
            search_id="body_crop_candidate_search",
            status="ok",
            returned=2,
            scanned=2,
            results=[
                {
                    "file_id": 101,
                    "path": "G:\\private\\ig\\person\\safe.jpg",
                    "logical_root_id": "ig",
                    "root_name": "ig",
                    "database_root_name": "instagram_registered",
                    "relative_path": "person\\safe.jpg",
                    "parent_folder": "G:\\private\\ig\\person",
                    "display_path": "G:\\private\\ig\\person\\safe.jpg",
                    "filename": "safe.jpg",
                    "width": 1024,
                    "height": 1536,
                    "missing": 0,
                    "score": 0.91,
                    "similarity": 0.91,
                    "reason": "Safe public result reason.",
                    "metadata": {
                        "region_id": 7,
                        "region_type": "upper_body",
                        "bbox": {"x1": 1.0, "y1": 2.0, "x2": 30.0, "y2": 40.0},
                        "crop_width": 29,
                        "crop_height": 38,
                        "confidence": 0.88,
                        "region_truncated": False,
                        "usable_for_embedding": True,
                        "embedding_source": "image_embeddings",
                        "source_path": "G:\\private\\source.jpg",
                        "raw": {"sql": "SELECT * FROM pose_derived_regions"},
                    },
                },
                {
                    "file_id": 103,
                    "path": "\\\\server\\share\\private.jpg",
                    "root_name": "decided",
                    "relative_path": "..\\escape.jpg",
                    "parent_folder": "/private/folder",
                    "display_path": "file:///G:/private/escape.jpg",
                    "filename": "escape.jpg",
                    "width": 800,
                    "height": 1200,
                    "missing": False,
                    "score": 0.75,
                    "similarity": 0.75,
                    "reason": "SELECT * FROM image_embeddings at C:\\private\\library.sqlite",
                    "metadata": {"region_id": 8, "region_type": "torso"},
                },
            ],
            candidate_count=2,
        )
        final_result.update(
            {
                "method": "read_only_body_crop_candidates",
                "parameters": {"profile": "production", "allow_large_search": True},
                "writes_to": ["image_tags"],
                "capability": {"table": "pose_derived_regions"},
                "warnings": ["Skipped G:\\private\\bad.jpg after SELECT from image_embeddings"],
                "blocked_reasons": ["\\\\server\\share\\private"],
                "requested_window": 5,
                "effective_candidate_cap": 250,
                "result_window_within_cap": True,
            }
        )
        with mock.patch(
            "library_manager.llm_tool_app.execute_search",
            side_effect=[estimate_result, final_result],
        ):
            response = client.post(
                "/tools/library-search/execute-small",
                json={
                    "search_mode": "body_crop_candidate_search",
                    "root_id": "ig",
                    "path_filter": "person",
                    "limit": 5,
                    "candidate_limit": 250,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        data = payload["data"]
        self.assertEqual(set(data), set(TOOL_RESULT_FIELDS))
        self.assertEqual(data["returned"], 2)
        self.assertEqual(data["scanned"], 2)
        self.assertEqual(len(data["results"]), 2)
        safe_row, unsafe_relative_row = data["results"]
        self.assertEqual(set(safe_row), set(TOOL_RESULT_ROW_FIELDS))
        self.assertEqual(safe_row["file_id"], 101)
        self.assertEqual(safe_row["logical_root"], "ig")
        self.assertNotIn("instagram_registered", json.dumps(data))
        self.assertEqual(safe_row["relative_path"], "person/safe.jpg")
        self.assertEqual(safe_row["filename"], "safe.jpg")
        self.assertEqual((safe_row["width"], safe_row["height"]), (1024, 1536))
        self.assertEqual(safe_row["score"], 0.91)
        self.assertEqual(safe_row["reason"], "Safe public result reason.")
        self.assertEqual(safe_row["metadata"]["region_id"], 7)
        self.assertEqual(safe_row["metadata"]["crop_width"], 29)
        self.assertNotIn("embedding_source", safe_row["metadata"])
        self.assertNotIn("source_path", safe_row["metadata"])
        self.assertNotIn("raw", safe_row["metadata"])
        self.assertEqual(unsafe_relative_row["file_id"], 103)
        self.assertNotIn("relative_path", unsafe_relative_row)
        self.assertEqual(
            unsafe_relative_row["reason"],
            "An existing stored body crop candidate matched the request.",
        )
        self.assertEqual(data["requested_window"], 5)
        self.assertEqual(data["effective_candidate_cap"], 250)
        self.assertTrue(data["result_window_within_cap"])
        self.assertEqual(data["preflight"]["candidate_count_estimate"], 2)
        self.assertTrue(data["preflight"]["would_run"])
        self.assertTrue(any("relative path was omitted" in warning for warning in data["warnings"]))
        _assert_projected_safe(
            self,
            payload,
            physical_paths=("G:\\private", "C:\\private", "\\\\server\\share", "/private/folder"),
        )

    def test_projector_metadata_allowlist_covers_all_callable_modes(self) -> None:
        metadata_by_mode = {
            "global_image_similarity_search": ({"embedding_source": "image_embeddings"}, set()),
            "outfit_similarity_search": ({"region_id": 1, "region_type": "outfit", "embedding_model": "private"}, {"region_id", "region_type"}),
            "setting_similarity_search": ({"embedding_dim": 768}, set()),
            "body_framing_search": ({"person_instance_id": 2, "visible_body_coverage": 0.8, "pose_label": "standing"}, {"person_instance_id", "visible_body_coverage", "pose_label"}),
            "person_bbox_search": ({"region_id": 3, "confidence": 0.9, "bbox": {"x1": 1, "y1": 2, "x2": 3, "y2": 4}, "detector_model": "private"}, {"region_id", "confidence", "bbox"}),
            "full_body_candidate_search": ({"candidate_id": 4, "usable_for_full_person": True, "overall_confidence": 0.7}, {"candidate_id", "usable_for_full_person", "overall_confidence"}),
            "body_crop_candidate_search": ({"region_id": 5, "crop_width": 100, "crop_height": 200, "region_truncated": False, "usable_for_embedding": True, "body_crop_region_priority": 90}, {"region_id", "crop_width", "crop_height", "region_truncated", "usable_for_embedding"}),
            "watermark_filter": ({"tag": "watermark", "status": "reviewed", "confidence": 0.95, "threshold": {"min_score": 0.5, "max_score": None}, "source": "private"}, {"tag", "status", "confidence", "threshold"}),
            "label_propagation_queue": ({"seed_tag": "portrait", "seed_file_ids": [101, 103], "score_basis": "private", "embedding_source": "image_embeddings"}, {"seed_tag", "seed_file_ids"}),
        }
        for search_id, (metadata, expected_keys) in metadata_by_mode.items():
            with self.subTest(search_id=search_id):
                raw = _executor_result(
                    search_id=search_id,
                    results=[
                        {
                            "file_id": 101,
                            "root_name": "ig",
                            "relative_path": "person/safe.jpg",
                            "filename": "safe.jpg",
                            "reason": "Safe public reason.",
                            "metadata": metadata,
                        }
                    ],
                    returned=1,
                    scanned=1,
                )
                projection = project_tool_response("result", raw)
                projected_metadata = projection.data["results"][0]["metadata"]
                self.assertEqual(set(projected_metadata), expected_keys)
                self.assertTrue(set(projected_metadata).issubset(SAFE_METADATA_FIELDS))
                _assert_projected_safe(self, {"data": projection.data, "errors": projection.errors})

    def test_projector_explains_partial_unknown_person_diversification_safely(self) -> None:
        raw = _executor_result(
            status="partially_available",
            returned=1,
            scanned=2,
            results=[{"file_id": 104, "root_name": "ig", "relative_path": "person/unknown.jpg"}],
        )
        raw.update(
            {
                "would_run": True,
                "person_diversification_status": "partial_unknown",
                "person_diversification_unknown_count": 1,
                "person_diversification_known_identity_count": 0,
                "warnings": ["unsafe internal warning must not be echoed"],
            }
        )
        projection = project_tool_response("result", raw)
        self.assertEqual(projection.data["person_diversification_status"], "partial_unknown")
        self.assertEqual(projection.data["person_diversification_unknown_count"], 1)
        self.assertEqual(projection.data["person_diversification_known_identity_count"], 0)
        self.assertTrue(any("cannot be guaranteed" in warning for warning in projection.data["warnings"]))
        self.assertNotIn("unsafe internal warning", json.dumps(projection.data))

    def test_projector_reports_ambiguous_count_without_identity_details(self) -> None:
        raw = _executor_result(
            status="partially_available",
            returned=1,
            scanned=3,
            results=[
                {
                    "file_id": 102,
                    "root_name": "ig",
                    "relative_path": "person/ambiguous.jpg",
                    "metadata": {
                        "person_identity_status": "ambiguous",
                        "person_identity_ids": [1, 2],
                        "person_identity_labels": ["private-one", "private-two"],
                    },
                }
            ],
        )
        raw.update(
            {
                "would_run": True,
                "person_diversification_status": "partial_ambiguous",
                "person_diversification_unknown_count": 0,
                "person_diversification_ambiguous_count": 1,
                "person_diversification_known_identity_count": 0,
                "warnings": ["private ambiguous evidence"],
            }
        )
        projection = project_tool_response("result", raw)
        data = projection.data
        self.assertEqual(data["person_diversification_status"], "partial_ambiguous")
        self.assertEqual(data["person_diversification_ambiguous_count"], 1)
        self.assertEqual(data["person_diversification_unknown_count"], 0)
        self.assertTrue(any("cannot be guaranteed" in warning for warning in data["warnings"]))
        serialized = json.dumps(data)
        self.assertNotIn("person_identity_ids", serialized)
        self.assertNotIn("person_identity_labels", serialized)
        self.assertNotIn("private-one", serialized)
        self.assertNotIn("private-two", serialized)

    def test_execute_small_caps_limit_and_candidate_limit_and_rejects_allow_large_search(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        response = client.post(
            "/tools/library-search/execute-small",
            json={
                "search_mode": "body_crop_candidate_search",
                "limit": 26,
                "candidate_limit": 1001,
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")

        for hidden_field, hidden_value in (
            ("allow_large_search", True),
            ("estimate_only", True),
            ("export_manifest", True),
            ("anchor_path", "relative-anchor.jpg"),
        ):
            with self.subTest(hidden_field=hidden_field):
                response = client.post(
                    "/tools/library-search/execute-small",
                    json={
                        "search_mode": "body_crop_candidate_search",
                        hidden_field: hidden_value,
                        "limit": 5,
                    },
                )
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["data"]["status"], "blocked")
                self.assertTrue(any(error["code"] == "invalid_request" for error in payload["errors"]))

    def test_execute_small_cannot_bypass_body_crop_window_cap(self) -> None:
        self._add_body_crop_fixture()
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        execution_overrides = []
        real_execute_search = llm_tool_app.execute_search

        def tracked_execute_search(db, request, **kwargs):
            execution_overrides.append(kwargs["option_overrides"])
            return real_execute_search(db, request, **kwargs)

        with mock.patch("library_manager.llm_tool_app.execute_search", side_effect=tracked_execute_search):
            response = client.post(
                "/tools/library-search/execute-small",
                json={
                    "search_mode": "body_crop_candidate_search",
                    "limit": 1,
                    "offset": 2,
                    "candidate_limit": 2,
                    "distinct_files": True,
                },
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["status"], "blocked")
        self.assertEqual(data["requested_window"], 3)
        self.assertEqual(data["effective_candidate_cap"], 2)
        self.assertFalse(data["result_window_within_cap"])
        self.assertEqual(data["scanned"], 0)
        self.assertEqual(data["returned"], 0)
        self.assertFalse(data["database_written"])
        self.assertEqual(
            data["blocked_reasons"],
            ["Requested result window exceeds the effective candidate cap."],
        )
        self.assertEqual(len(execution_overrides), 1)
        self.assertTrue(execution_overrides[0]["estimate_only"])

    def test_execute_small_applies_similarity_offset_once_after_estimate(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        response = client.post(
            "/tools/library-search/execute-small",
            json={
                "search_id": "global_image_similarity_search",
                "anchor_file_id": 101,
                "candidate_limit": 2,
                "limit": 1,
                "offset": 1,
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["scanned"], 2)
        self.assertEqual(data["returned"], 1)
        self.assertEqual(data["results"][0]["file_id"], 104)
        self.assertEqual(data["offset"], 1)
        self.assertEqual(data["preflight"]["candidate_count_estimate"], 2)
        self.assertFalse(data["database_written"])

    def test_tool_person_diversification_unavailable_is_sanitized_and_does_not_score(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("DROP TABLE identities")
            conn.commit()
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        with mock.patch("library_manager.search_execution._execute_search_impl") as execute_impl:
            response = client.post(
                "/tools/library-search/estimate",
                json={
                    "search_id": "global_image_similarity_search",
                    "anchor_file_id": 101,
                    "candidate_limit": 2,
                    "limit": 1,
                    "diversify_by_person": True,
                },
            )
        execute_impl.assert_not_called()
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")
        self.assertEqual(payload["data"]["scanned"], 0)
        self.assertTrue(any(error["code"] == "person_diversification_unavailable" for error in payload["errors"]))
        self.assertNotIn(str(self.db_path), response.text)

    def test_tool_estimate_normalizes_blank_and_whitespace_ids(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        valid_result = {
            "search_id": "body_crop_candidate_search",
            "status": "ok",
            "read_only": True,
            "database_written": False,
            "returned": 0,
            "scanned": 0,
            "would_run": True,
            "would_exceed_threshold": False,
            "criteria": {},
            "results": [],
            "blocked_reasons": [],
            "warnings": [],
            "suggestions": [],
            "timing_ms": {"total": 0.0},
        }
        cases = (
            (
                {"search_id": "   ", "search_mode": "body_crop_candidate_search", "limit": 5},
                True,
            ),
            (
                {"search_id": "body_crop_candidate_search", "search_mode": "   ", "limit": 5},
                True,
            ),
            (
                {"search_id": " body_crop_candidate_search ", "search_mode": "body_crop_candidate_search", "limit": 5},
                True,
            ),
            (
                {"search_id": "body_crop_candidate_search", "search_mode": "global_image_similarity_search", "limit": 5},
                False,
            ),
            (
                {"search_id": "   ", "search_mode": "   ", "limit": 5},
                False,
            ),
        )
        for body, should_execute in cases:
            with self.subTest(body=body):
                with mock.patch("library_manager.search_execution._execute_search_impl", return_value=valid_result) as mocked_execute:
                    response = client.post("/tools/library-search/estimate", json=body)
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                if should_execute:
                    self.assertTrue(payload["ok"])
                    self.assertEqual(payload["data"]["status"], "ok")
                    self.assertEqual(mocked_execute.call_count, 1)
                else:
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["data"]["status"], "blocked")
                    self.assertEqual(mocked_execute.call_count, 0)
                    self.assertEqual(payload["data"]["returned"], 0)
                    self.assertEqual(payload["data"]["scanned"], 0)
                    self.assertTrue(payload["errors"])

    def test_tool_execute_small_normalizes_blank_and_whitespace_ids(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        estimate_result = {
            "status": "ok",
            "read_only": True,
            "database_written": False,
            "returned": 0,
            "scanned": 0,
            "would_run": True,
            "would_exceed_threshold": False,
            "candidate_count_estimate": 1,
            "criteria": {},
            "results": [],
            "blocked_reasons": [],
            "warnings": [],
            "suggestions": [],
            "timing_ms": {"total": 0.0},
        }
        final_result = {
            "status": "ok",
            "read_only": True,
            "database_written": False,
            "returned": 1,
            "scanned": 1,
            "would_run": True,
            "would_exceed_threshold": False,
            "criteria": {},
            "results": [{"file_id": 101}],
            "blocked_reasons": [],
            "warnings": [],
            "suggestions": [],
            "timing_ms": {"total": 0.0},
        }
        cases = (
            (
                {"search_id": "   ", "search_mode": "body_crop_candidate_search", "limit": 5, "candidate_limit": 250},
                True,
            ),
            (
                {"search_id": "body_crop_candidate_search", "search_mode": "   ", "limit": 5, "candidate_limit": 250},
                True,
            ),
            (
                {"search_id": " body_crop_candidate_search ", "search_mode": "body_crop_candidate_search", "limit": 5, "candidate_limit": 250},
                True,
            ),
            (
                {"search_id": "body_crop_candidate_search", "search_mode": "global_image_similarity_search", "limit": 5, "candidate_limit": 250},
                False,
            ),
            (
                {"search_id": "   ", "search_mode": "   ", "limit": 5, "candidate_limit": 250},
                False,
            ),
        )
        for body, should_execute in cases:
            with self.subTest(body=body):
                with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=[estimate_result, final_result]) as mocked_execute:
                    response = client.post("/tools/library-search/execute-small", json=body)
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                if should_execute:
                    self.assertTrue(payload["ok"])
                    self.assertEqual(payload["data"]["status"], "ok")
                    self.assertEqual(mocked_execute.call_count, 2)
                else:
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["data"]["status"], "blocked")
                    self.assertEqual(mocked_execute.call_count, 0)
                    self.assertEqual(payload["data"]["returned"], 0)
                    self.assertEqual(payload["data"]["scanned"], 0)
                    self.assertTrue(payload["errors"])

    def test_tool_schema_and_config_validation_reject_unsafe_profile_host_port_and_origin(self) -> None:
        with self.assertRaises(ValueError):
            llm_tool_app.create_app(profile="bad")
        with mock.patch.dict(os.environ, {"LIBRARY_MANAGER_LLM_TOOL_PROFILE": "bad"}, clear=False):
            with self.assertRaises(ValueError):
                llm_tool_app.create_app()
        with self.assertRaises(ValueError):
            llm_tool_app.main(["--host", "0.0.0.0", "--profile", "fixture"])
        with self.assertRaises(ValueError):
            llm_tool_app.main(["--host", "127.0.0.1", "--port", "70000", "--profile", "fixture"])
        with self.assertRaises(ValueError):
            llm_tool_app._validate_port("abc")
        with mock.patch.dict(os.environ, {"LIBRARY_MANAGER_LLM_TOOL_HOST": "0.0.0.0"}, clear=False):
            with self.assertRaises(ValueError):
                llm_tool_app._resolve_host()
        with mock.patch.dict(os.environ, {"LIBRARY_MANAGER_LLM_TOOL_PORT": "70000"}, clear=False):
            with self.assertRaises(ValueError):
                llm_tool_app._resolve_port()
        self.assertEqual(llm_tool_app._validate_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(llm_tool_app._validate_host("localhost"), "localhost")
        self.assertEqual(llm_tool_app._validate_host("::1"), "::1")
        for host in ("0.0.0.0", "192.168.0.2", "example.com"):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    llm_tool_app._validate_host(host)
        self.assertEqual(llm_tool_app._validate_origin("http://127.0.0.1:3000"), "http://127.0.0.1:3000")
        self.assertEqual(llm_tool_app._validate_origin("http://localhost:3000"), "http://localhost:3000")
        self.assertEqual(llm_tool_app._validate_origin("http://[::1]:3000"), "http://[::1]:3000")
        self.assertEqual(llm_tool_app._validate_origin("http://localhost:3000/"), "http://localhost:3000/")
        for origin in (
            "*",
            "http://user:pass@localhost:3000",
            "http://localhost:3000/path",
            "http://localhost:3000?x=1",
            "http://localhost:3000#frag",
            "http://0.0.0.0:3000",
            "http://evil.example.com",
        ):
            with self.subTest(origin=origin):
                with self.assertRaises(ValueError):
                    llm_tool_app._validate_origin(origin)
        self.assertEqual(
            llm_tool_app._resolve_allowed_origins(["http://localhost:3000"]),
            ["http://localhost:3000"],
        )
        self.assertEqual(
            llm_tool_app._normalize_origins(["http://127.0.0.1:3000"]),
            ["http://127.0.0.1:3000"],
        )
        with self.assertRaises(ValueError):
            llm_tool_app._resolve_allowed_origins(["*"])

    def test_execute_small_blocks_when_preflight_is_incomplete_or_contradictory(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        incomplete_estimate = {
            "status": "ok",
            "read_only": True,
            "database_written": False,
            "returned": 0,
            "scanned": 0,
            "would_run": False,
            "would_exceed_threshold": False,
            "criteria": {},
            "results": [],
            "blocked_reasons": [],
            "warnings": [],
            "suggestions": [],
            "timing_ms": {"total": 0.0},
        }
        with mock.patch("library_manager.llm_tool_app.execute_search", return_value=incomplete_estimate) as mocked_execute:
            response = client.post(
                "/tools/library-search/execute-small",
                json={
                    "search_mode": "body_crop_candidate_search",
                    "limit": 5,
                    "candidate_limit": 250,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")
        self.assertEqual(mocked_execute.call_count, 1)
        self.assertFalse(payload["data"]["would_run"])
        self.assertEqual(payload["data"]["preflight"]["would_run"], False)

        contradictory_estimate = {
            "status": "ok",
            "read_only": True,
            "database_written": False,
            "returned": 0,
            "scanned": 0,
            "would_run": True,
            "would_exceed_threshold": True,
            "candidate_count_estimate": 60001,
            "criteria": {},
            "results": [],
            "blocked_reasons": [],
            "warnings": [],
            "suggestions": [],
            "timing_ms": {"total": 0.0},
        }
        with mock.patch("library_manager.llm_tool_app.execute_search", return_value=contradictory_estimate) as mocked_execute:
            response = client.post(
                "/tools/library-search/execute-small",
                json={
                    "search_mode": "body_crop_candidate_search",
                    "limit": 5,
                    "candidate_limit": 250,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")
        self.assertTrue(payload["data"]["would_exceed_threshold"])
        self.assertEqual(mocked_execute.call_count, 1)
        self.assertFalse(payload["data"]["would_run"])
        _assert_projected_safe(self, payload)

    def test_execute_small_projects_execution_time_block_and_partial(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        estimate_result = _executor_result(
            status="ok",
            returned=0,
            scanned=0,
            results=[],
            candidate_count_estimate=1,
        )
        for status in ("blocked", "partially_available"):
            with self.subTest(status=status):
                partial_rows = (
                    [{"file_id": 101, "root_name": "ig", "relative_path": "safe/partial.jpg"}]
                    if status == "partially_available"
                    else []
                )
                final_result = _executor_result(
                    status=status,
                    returned=len(partial_rows),
                    scanned=len(partial_rows),
                    results=partial_rows,
                )
                final_result.update(
                    {
                        "blocked_reasons": ["missing object: pose_derived_regions at G:\\private\\library.sqlite"],
                        "warnings": ["SELECT * FROM pose_derived_regions"],
                        "method": "read_only_body_crop_candidates",
                        "parameters": {"profile": "production"},
                    }
                )
                with mock.patch(
                    "library_manager.llm_tool_app.execute_search",
                    side_effect=[estimate_result, final_result],
                ) as mocked_execute:
                    response = client.post(
                        "/tools/library-search/execute-small",
                        json={
                            "search_mode": "body_crop_candidate_search",
                            "limit": 5,
                            "candidate_limit": 250,
                        },
                    )
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["data"]["status"], status)
                self.assertEqual(payload["data"]["returned"], len(partial_rows))
                self.assertEqual(payload["data"]["scanned"], len(partial_rows))
                self.assertEqual(len(payload["data"]["results"]), len(partial_rows))
                self.assertEqual(payload["data"]["preflight"]["candidate_count_estimate"], 1)
                self.assertEqual(mocked_execute.call_count, 2)
                _assert_projected_safe(self, payload, physical_paths=("G:\\private",))

    def test_executor_safety_invariant_fails_closed(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        unsafe_variants = (
            {"read_only": False, "database_written": False},
            {"read_only": True, "database_written": True},
            {},
        )
        for safety_fields in unsafe_variants:
            with self.subTest(safety_fields=safety_fields):
                raw = _executor_result(
                    results=[
                        {
                            "file_id": 101,
                            "path": "G:\\private\\unsafe.jpg",
                            "relative_path": "unsafe.jpg",
                            "root_name": "ig",
                        }
                    ],
                    returned=1,
                    scanned=1,
                )
                raw.pop("read_only", None)
                raw.pop("database_written", None)
                raw.update(safety_fields)
                with mock.patch("library_manager.llm_tool_app.execute_search", return_value=raw):
                    response = client.post(
                        "/tools/library-search/estimate",
                        json={
                            "search_mode": "global_image_similarity_search",
                            "anchor_file_id": 101,
                            "candidate_limit": 10,
                            "limit": 5,
                        },
                    )
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertFalse(payload["ok"])
                data = payload["data"]
                self.assertEqual(data["status"], "blocked")
                self.assertEqual(data["returned"], 0)
                self.assertEqual(data["scanned"], 0)
                self.assertFalse(data["would_run"])
                self.assertEqual(data["results"], [])
                self.assertEqual(payload["errors"][0]["code"], "unsafe_executor_result")
                self.assertEqual(
                    data["blocked_reasons"],
                    ["Search result safety could not be verified; no results were returned."],
                )
                _assert_projected_safe(self, payload, physical_paths=("G:\\private",))

    def test_tool_estimate_rejects_non_executable_and_unsupported_requests(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=AssertionError("mode execution should not run")):
            response = client.post(
                "/tools/library-search/estimate",
                json={
                    "search_mode": "pose_similarity_search",
                    "limit": 5,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")
        self.assertTrue(any(error["code"] == "search_mode_not_executable" for error in payload["errors"]))
        self.assertEqual(payload["data"]["warnings"], [])
        self.assertTrue(payload["data"]["suggestions"])
        _assert_projected_safe(self, payload)

        with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=AssertionError("mode execution should not run")):
            response = client.post(
                "/tools/library-search/estimate",
                json={
                    "search_mode": "person_bbox_search",
                    "distinct_files": True,
                    "limit": 5,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")
        self.assertTrue(any(error["code"] == "unsupported_request_option" for error in payload["errors"]))
        _assert_projected_safe(self, payload)

        with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=AssertionError("mode execution should not run")):
            response = client.post(
                "/tools/library-search/estimate",
                json={
                    "search_mode": "not_a_real_mode",
                    "limit": 5,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")
        self.assertTrue(any(error["code"] == "unknown_search_mode" for error in payload["errors"]))
        _assert_projected_safe(self, payload)

    def test_tool_search_calls_do_not_write_to_database(self) -> None:
        before = _count(self.db_path, "image_tags")
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        with mock.patch("library_manager.search_execution.cosine_similarity", side_effect=AssertionError("scoring should not run")):
            response = client.post(
                "/tools/library-search/estimate",
                json={
                    "search_mode": "global_image_similarity_search",
                    "anchor_file_id": 101,
                    "candidate_limit": 10,
                    "limit": 5,
                },
            )
        after = _count(self.db_path, "image_tags")
        self.assertEqual(before, after)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["data"]["read_only"])
        self.assertFalse(payload["data"]["database_written"])

    def test_tool_validation_handler_returns_safe_envelope_for_malformed_requests(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        response = client.post(
            "/tools/library-search/estimate",
            json={"search_mode": 123},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")
        self.assertTrue(payload["data"]["read_only"])
        self.assertFalse(payload["data"]["database_written"])
        self.assertEqual(payload["data"]["returned"], 0)
        self.assertEqual(payload["data"]["scanned"], 0)
        self.assertTrue(payload["errors"])
        _assert_projected_safe(self, payload)

    def test_tag_storage_unavailable_remains_clear(self) -> None:
        missing_tags_db = Path(self.tmp.name) / "missing_tags.sqlite"
        shutil.copy2(self.db_path, missing_tags_db)
        with closing(sqlite3.connect(missing_tags_db)) as conn:
            conn.execute("DROP TABLE image_tags")
            conn.commit()
        missing_config = Path(self.tmp.name) / "missing_tags_config.json"
        missing_config.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(missing_tags_db),
                        "fixture_path": str(missing_tags_db),
                    },
                    "paths": {"reports_dir": str(Path(self.tmp.name) / "reports_missing")},
                }
            ),
            encoding="utf-8",
        )
        previous = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(missing_config)
        try:
            client = TestClient(llm_tool_app.create_app(profile="fixture"))
            context_response = client.get("/tools/library-search/context")
            response = client.post(
                "/tools/library-search/estimate",
                json={
                    "search_mode": "global_image_similarity_search",
                    "anchor_file_id": 101,
                    "limit": 10,
                    "candidate_limit": 10,
                    "include_any_tags": ["portrait"],
                },
            )
        finally:
            if previous is None:
                os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
            else:
                os.environ["LIBRARY_MANAGER_CONFIG"] = previous
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(
            payload["data"]["blocked_reasons"],
            ["Search is blocked by the bounded read-only tool contract."],
        )
        self.assertNotIn("not executable", " ".join(payload["data"]["blocked_reasons"]).lower())
        self.assertEqual(context_response.status_code, 200)
        context_payload = context_response.json()
        self.assertFalse(context_payload["data"]["tag_storage"]["available"])
        self.assertEqual(
            context_payload["data"]["tag_storage"]["reason"],
            "Stored tag evidence is unavailable for search criteria.",
        )
        _assert_projected_safe(self, payload, physical_paths=(str(missing_tags_db),))
        _assert_projected_safe(self, context_payload, physical_paths=(str(missing_tags_db),))

    def test_main_operator_api_retains_detailed_search_response(self) -> None:
        client = TestClient(create_main_app())
        response = client.post(
            "/search/execute",
            json={
                "profile": "fixture",
                "search_mode": "global_image_similarity_search",
                "anchor_file_id": 101,
                "candidate_limit": 10,
                "limit": 1,
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertIn("method", data)
        self.assertIn("parameters", data)
        self.assertIn("capability_status", data)
        self.assertTrue(data["results"])
        self.assertIn("path", data["results"][0])
        self.assertIn("display_path", data["results"][0])


def _blob(values: list[float]) -> bytes:
    import struct

    return struct.pack("<" + "f" * len(values), *values)


def _count(path: Path, table: str) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _executor_result(
    *,
    search_id: str = "global_image_similarity_search",
    status: str = "ok",
    returned: int = 0,
    scanned: int = 0,
    results: list[dict[str, object]] | None = None,
    candidate_count: int | None = None,
    candidate_count_estimate: int | None = None,
) -> dict[str, object]:
    return {
        "search_id": search_id,
        "status": status,
        "read_only": True,
        "database_written": False,
        "returned": returned,
        "scanned": scanned,
        "would_run": status == "ok",
        "would_exceed_threshold": False,
        "candidate_count": candidate_count,
        "candidate_count_estimate": candidate_count_estimate,
        "limit": 5,
        "offset": 0,
        "candidate_limit": 250,
        "criteria": {
            "root_ids": ["ig"],
            "path_filter": "120901_",
            "folder_filter": None,
            "include_tags": [],
            "include_all_tags": [],
            "include_any_tags": [],
            "exclude_tags": [],
        },
        "results": results or [],
        "blocked_reasons": [],
        "warnings": [],
        "suggestions": [],
        "timing_ms": {"total": 1.0},
    }


def _configured_physical_paths(tmp_name: str, db_path: Path) -> tuple[str, ...]:
    return (
        tmp_name,
        str(db_path),
        str(Path(tmp_name) / "roots" / "ig"),
        str(Path(tmp_name) / "roots" / "decided"),
    )


def _assert_projected_safe(
    test: unittest.TestCase,
    value: object,
    *,
    physical_paths: tuple[str, ...] = (),
) -> None:
    forbidden_keys = {
        "parameters",
        "writes_to",
        "capability",
        "capability_status",
        "method",
        "internal_method",
        "profile",
        "allow_large_search",
        "estimate_only",
        "export_manifest",
        "anchor_path",
        "path",
        "parent_folder",
        "display_path",
        "source_path",
        "database_path",
        "database_uri",
        "sql",
    }
    internal_markers = (
        "pose_derived_regions",
        "pose_derived_person_metrics",
        "image_regions",
        "region_embeddings",
        "image_embeddings",
        "file_visual_embeddings",
        "image_tags",
        "watermark_annotations",
        "sqlite_schema",
    )
    windows_path = re.compile(r"(?i)(?:^|[\s\"'(])[a-z]:[\\/]")
    unc_path = re.compile(r"(?:^|[\s\"'(])(?:\\\\|//)[^\s]")
    posix_path = re.compile(r"(?:^|[\s\"'(])/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+")
    sql_fragment = re.compile(r"(?i)(?:^|\s)(select|pragma|insert|update|delete|drop|alter|vacuum)(?:\s|$)")
    normalized_paths = tuple(path.replace("\\", "/").lower() for path in physical_paths)

    def inspect(item: object) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                test.assertNotIn(str(key), forbidden_keys)
                inspect(child)
        elif isinstance(item, list):
            for child in item:
                inspect(child)
        elif isinstance(item, str):
            normalized = item.replace("\\", "/").lower()
            test.assertIsNone(windows_path.search(item), item)
            test.assertIsNone(unc_path.search(item), item)
            test.assertIsNone(posix_path.search(item), item)
            test.assertNotIn("file://", item.lower())
            test.assertIsNone(sql_fragment.search(item), item)
            for marker in internal_markers:
                test.assertNotIn(marker, item.lower())
            for path in normalized_paths:
                test.assertNotIn(path, normalized)

    inspect(value)


if __name__ == "__main__":
    unittest.main()
