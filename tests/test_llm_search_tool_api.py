from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import library_manager.llm_tool_app as llm_tool_app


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
                            "path": str(Path(self.tmp.name) / "roots" / "ig"),
                            "role": "library",
                            "enabled": True,
                            "order": 0,
                        },
                        {
                            "root_id": "decided",
                            "name": "Decided",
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
        self.assertTrue(any(item["root_id"] == "ig" for item in data["configured_roots"]))
        self.assertTrue(any(item["root_name"] == "Instagram" for item in data["configured_roots"]))
        for root in data["configured_roots"]:
            self.assertNotIn("path", root)
            self.assertNotIn("absolute_path", root)
        self.assertNotIn("db_path", data)
        self.assertNotIn("production_database", data)
        self.assertTrue(data["tag_storage"]["available"])
        self.assertIn("image_tags", data["tag_storage"]["reason"])
        self.assertNotIn("not executable", data["tag_storage"]["reason"].lower())
        body_crop = next(item for item in data["execution_modes"] if item["id"] == "body_crop_candidate_search")
        self.assertEqual(body_crop["request_contract"]["body_crop_result_window"]["requested_window"], "offset + limit")
        self.assertIn("would_run=false", body_crop["request_contract"]["body_crop_result_window"]["estimate_only_behavior"])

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
        first_opts = mocked_execute.call_args_list[0].args[1]
        second_opts = mocked_execute.call_args_list[1].args[1]
        self.assertTrue(first_opts.estimate_only)
        self.assertFalse(first_opts.allow_large_search)
        self.assertEqual(first_opts.large_search_threshold, 50000)
        self.assertFalse(second_opts.estimate_only)
        self.assertFalse(second_opts.allow_large_search)
        self.assertEqual(second_opts.limit, 5)
        self.assertEqual(second_opts.candidate_limit, 250)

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

        response = client.post(
            "/tools/library-search/execute-small",
            json={
                "search_mode": "body_crop_candidate_search",
                "allow_large_search": True,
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
        executed_options = []
        real_execute_search = llm_tool_app.execute_search

        def tracked_execute_search(db, options):
            executed_options.append(options)
            return real_execute_search(db, options)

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
        self.assertTrue(any("offset cannot enlarge" in reason for reason in data["blocked_reasons"]))
        self.assertEqual(len(executed_options), 1)
        self.assertTrue(executed_options[0].estimate_only)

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
                with mock.patch("library_manager.llm_tool_app.execute_search", return_value=valid_result) as mocked_execute:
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
                with mock.patch("library_manager.llm_tool_app.execute_search", side_effect=[estimate_result, final_result]) as mocked_execute:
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

    def test_tool_estimate_rejects_non_executable_and_unsupported_requests(self) -> None:
        client = TestClient(llm_tool_app.create_app(profile="fixture"))
        with mock.patch("library_manager.llm_tool_app.execute_search", side_effect=AssertionError("execute_search should not run")):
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
        self.assertEqual(payload["data"]["execution_state"], "deferred")
        self.assertTrue(any(error["code"] == "search_mode_not_executable" for error in payload["errors"]))
        self.assertEqual(payload["data"]["warnings"], [])
        self.assertTrue(payload["data"]["suggestions"])

        with mock.patch("library_manager.llm_tool_app.execute_search", side_effect=AssertionError("execute_search should not run")):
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
            response = client.post(
                "/tools/library-search/estimate",
                json={
                    "search_mode": "global_image_similarity_search",
                    "anchor_file_id": 101,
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
        self.assertTrue(any("image_tags" in reason for reason in payload["data"]["blocked_reasons"]))
        self.assertNotIn("not executable", " ".join(payload["data"]["blocked_reasons"]).lower())


def _blob(values: list[float]) -> bytes:
    import struct

    return struct.pack("<" + "f" * len(values), *values)


def _count(path: Path, table: str) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
