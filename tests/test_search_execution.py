from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import csv
from html.parser import HTMLParser
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from library_manager.api.app import create_app
from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import CurrentFileLocationResolver
from library_manager.person_identity_evidence import PersonEvidenceAvailability, is_authoritative_person_link
from library_manager.search_export import (
    ANNOTATION_FIELDS,
    ANNOTATION_REVIEW_EXPORT_COLUMNS,
    CSV_COLUMNS,
    REVIEW_DECISION_FIELDS,
    REVIEW_EXPORT_COLUMNS,
    SearchThumbnailOptions,
    write_search_export,
)
from library_manager.search_execution import (
    BODY_CROP_REGION_TYPES,
    MAX_CANDIDATE_LIMIT,
    SearchExecutionOptions,
    _body_crop_pool_limit,
    execute_search,
)
from library_manager.search_request import SearchRequestCommon, validate_search_request
from tools.run_search_capability import _result_exit_code, _summary, main as run_search_cli


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class SearchExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.temp_root = Path(self.tmp.name).resolve()
        self.db_path = self.temp_root / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self.configured_roots = {
            root_id: self.temp_root / "configured_roots" / root_id
            for root_id in ("ig", "decided", "erome2", "erome_new", "big_dataset_good_Copy")
        }
        for root_path in self.configured_roots.values():
            root_path.mkdir(parents=True)
        self.config_path = self.temp_root / "config.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(self.db_path),
                        "fixture_path": str(self.db_path),
                    },
                    "paths": {"reports_dir": str(self.temp_root / "reports")},
                    "library_roots": [
                        {
                            "root_id": root_id,
                            "name": root_id,
                            "database_root_name": root_id,
                            "path": str(self.configured_roots[root_id]),
                            "enabled": True,
                            "order": index,
                        }
                        for index, root_id in enumerate(
                            ("ig", "decided", "erome2", "erome_new", "big_dataset_good_Copy")
                        )
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(self.config_path)
        self._add_synthetic_image_embeddings()
        self.location_resolver = CurrentFileLocationResolver(
            ReadOnlySQLite(self.db_path),
            load_config(),
        )

    def tearDown(self) -> None:
        if self.previous_config is None:
            os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
        else:
            os.environ["LIBRARY_MANAGER_CONFIG"] = self.previous_config
        self.tmp.cleanup()

    def _add_synthetic_image_embeddings(self) -> None:
        self._add_image_embeddings(
            [
                (101, _blob([1.0, 0.0, 0.0, 0.0])),
                (103, _blob([0.8, 0.6, 0.0, 0.0])),
                (104, _blob([0.0, 1.0, 0.0, 0.0])),
            ]
        )

    def _add_image_embeddings(self, rows: list[tuple[int, bytes]]) -> None:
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

    def _add_person_diversification_fixture(self) -> None:
        self._add_image_embeddings(
            [
                (102, _blob([0.995, 0.1, 0.0, 0.0])),
                (109, _blob([0.95, 0.312, 0.0, 0.0])),
            ]
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            next_link_id = int(conn.execute("SELECT COALESCE(MAX(link_id), 0) + 1 FROM file_identity_links").fetchone()[0])
            conn.execute(
                """
                INSERT INTO file_identity_links (
                    link_id, file_id, identity_id, link_type, source, confidence,
                    face_similarity, notes, created_at, updated_at
                ) VALUES (?, 102, 1, 'manual_confirmed', 'manual', 1.0, 0.99,
                          'M2 fixture confirmed', '2026-07-20T00:00:00Z', '2026-07-20T00:00:00Z')
                """,
                (next_link_id,),
            )
            conn.execute(
                """
                INSERT INTO file_identity_links (
                    link_id, file_id, identity_id, link_type, source, confidence,
                    face_similarity, notes, created_at, updated_at
                ) VALUES (?, 103, 2, 'home_folder_member', 'ig_parent_folder', 1.0, NULL,
                          'M2 fixture authoritative folder link', '2026-07-20T00:00:00Z', '2026-07-20T00:00:00Z')
                """,
                (next_link_id + 1,),
            )
            conn.commit()

    def _add_identity_link(
        self,
        *,
        file_id: int,
        identity_id: int,
        source: str,
        link_type: str,
    ) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            next_link_id = int(conn.execute("SELECT COALESCE(MAX(link_id), 0) + 1 FROM file_identity_links").fetchone()[0])
            conn.execute(
                """
                INSERT INTO file_identity_links (
                    link_id, file_id, identity_id, link_type, source, confidence,
                    face_similarity, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1.0, NULL,
                          'M2 exact policy fixture', '2026-07-20T00:00:00Z', '2026-07-20T00:00:00Z')
                """,
                (next_link_id, file_id, identity_id, link_type, source),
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
        self.assertEqual(data["warnings"], [])
        self.assertEqual(data["suggestions"], [])
        self.assertEqual(data["results"][0]["file_id"], 103)
        self.assertGreater(data["results"][0]["similarity"], data["results"][1]["similarity"])

    def test_similarity_offset_zero_preserves_existing_window_and_nonzero_offset_advances_once(self) -> None:
        db = ReadOnlySQLite(self.db_path)
        base = execute_search(
            db,
            SearchExecutionOptions(
                search_id="global_image_similarity_search",
                anchor_file_id=101,
                candidate_limit=2,
                limit=1,
                offset=0,
            ),
        )
        advanced = execute_search(
            db,
            SearchExecutionOptions(
                search_id="global_image_similarity_search",
                anchor_file_id=101,
                candidate_limit=2,
                limit=1,
                offset=1,
            ),
        )
        self.assertEqual([row["file_id"] for row in base["results"]], [103])
        self.assertEqual([row["file_id"] for row in advanced["results"]], [104])
        self.assertEqual(advanced["returned"], 1)
        self.assertEqual(advanced["scanned"], 2)
        self.assertEqual(advanced["requested_window"], 2)
        self.assertTrue(advanced["result_window_within_cap"])

    def test_similarity_score_ties_break_by_file_id(self) -> None:
        self._add_image_embeddings(
            [
                (105, _blob([0.5, 0.5, 0.0, 0.0])),
                (107, _blob([0.5, 0.5, 0.0, 0.0])),
            ]
        )
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="global_image_similarity_search",
                anchor_file_id=101,
                candidate_limit=10,
                limit=10,
            ),
        )
        file_ids = [row["file_id"] for row in result["results"]]
        self.assertLess(file_ids.index(105), file_ids.index(107))
        self.assertEqual(result["results"][file_ids.index(105)]["score"], result["results"][file_ids.index(107)]["score"])

    def test_similarity_offset_agrees_across_get_post_cli_and_review(self) -> None:
        client = TestClient(create_app())
        query = "profile=fixture&anchor_file_id=101&candidate_limit=2&limit=1&offset=1"
        get_data = client.get(f"/search/execute/global_image_similarity_search?{query}").json()["data"]
        post_data = client.post(
            "/search/execute",
            json={
                "profile": "fixture",
                "search_id": "global_image_similarity_search",
                "anchor_file_id": 101,
                "candidate_limit": 2,
                "limit": 1,
                "offset": 1,
            },
        ).json()["data"]
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = run_search_cli(
                [
                    "global_image_similarity_search",
                    "--profile",
                    "fixture",
                    "--anchor-file-id",
                    "101",
                    "--candidate-limit",
                    "2",
                    "--limit",
                    "1",
                    "--offset",
                    "1",
                    "--summary",
                ]
            )
        review = client.get(f"/search/review/global_image_similarity_search.html?{query}")
        self.assertEqual(code, 0)
        self.assertEqual(get_data["results"][0]["file_id"], 104)
        self.assertEqual(post_data["results"][0]["file_id"], 104)
        self.assertEqual(json.loads(stdout.getvalue())["top_results"][0]["file_id"], 104)
        self.assertIn("candidate.jpg", review.text)
        self.assertNotIn("portrait.jpg", review.text)

    def test_similarity_impossible_window_blocks_before_executor_and_estimate_never_scores(self) -> None:
        request = SearchExecutionOptions(
            search_id="global_image_similarity_search",
            anchor_file_id=101,
            candidate_limit=2,
            limit=2,
            offset=1,
        )
        with mock.patch("library_manager.search_execution._execute_search_impl") as execute_impl:
            blocked = execute_search(ReadOnlySQLite(self.db_path), request)
        execute_impl.assert_not_called()
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["scanned"], 0)
        self.assertEqual(blocked["returned"], 0)
        self.assertFalse(blocked["result_window_within_cap"])

        estimated = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(**{**request.__dict__, "estimate_only": True}),
        )
        self.assertEqual(estimated["scanned"], 0)
        self.assertEqual(estimated["returned"], 0)
        self.assertFalse(estimated["would_run"])

    def test_authoritative_person_link_policy_uses_exact_normalized_combinations(self) -> None:
        self.assertTrue(is_authoritative_person_link(" manual ", " MANUAL_CONFIRMED "))
        self.assertTrue(is_authoritative_person_link("IG_PARENT_FOLDER", "home_folder_member"))
        self.assertFalse(is_authoritative_person_link("home_folder_member", "ig_parent_folder"))
        self.assertFalse(is_authoritative_person_link("arbitrary_folder", "home_folder_member"))
        self.assertFalse(is_authoritative_person_link("model", "model_candidate"))
        self.assertFalse(is_authoritative_person_link("manual", "unconfirmed"))
        self.assertFalse(is_authoritative_person_link("not_manual", "manual_confirmed"))

    def test_person_diversification_uses_authoritative_canonical_identity_and_explicit_unknown_policy(self) -> None:
        self._add_person_diversification_fixture()
        before = _count(self.db_path, "file_identity_links")
        options = SearchExecutionOptions(
            search_id="global_image_similarity_search",
            anchor_file_id=101,
            candidate_limit=10,
            limit=3,
            diversify_by_person=True,
        )
        first = execute_search(ReadOnlySQLite(self.db_path), options)
        second = execute_search(ReadOnlySQLite(self.db_path), options)
        after = _count(self.db_path, "file_identity_links")

        first_ids = [row["file_id"] for row in first["results"]]
        self.assertEqual(first_ids, [102, 103, 104])
        self.assertEqual(first_ids, [row["file_id"] for row in second["results"]])
        self.assertNotIn(109, first_ids)
        self.assertEqual(first["results"][0]["metadata"]["person_identity_ids"], [1])
        self.assertEqual(first["results"][1]["metadata"]["person_identity_ids"], [2])
        self.assertEqual(first["results"][0]["metadata"]["person_identity_status"], "authoritative")
        self.assertEqual(first["results"][1]["metadata"]["person_identity_status"], "authoritative")
        self.assertEqual(first["results"][2]["metadata"]["person_identity_status"], "unassigned")
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM file_identity_links WHERE file_id = 104").fetchone()[0], 0)
        self.assertEqual(first["person_diversification_status"], "partial_unknown")
        self.assertEqual(first["person_diversification_unknown_count"], 1)
        self.assertEqual(first["person_diversification_known_identity_count"], 2)
        self.assertEqual(first["status"], "partially_available")
        self.assertTrue(any("cannot be guaranteed" in warning for warning in first["warnings"]))
        self.assertEqual(before, after)

    def test_ambiguous_file_consumes_one_uncertain_slot_without_collapsing_people(self) -> None:
        self._add_person_diversification_fixture()
        self._add_identity_link(
            file_id=102,
            identity_id=2,
            source="ig_parent_folder",
            link_type="home_folder_member",
        )
        before = _count(self.db_path, "file_identity_links")
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="global_image_similarity_search",
                anchor_file_id=101,
                candidate_limit=10,
                limit=4,
                diversify_by_person=True,
            ),
        )
        after = _count(self.db_path, "file_identity_links")

        self.assertEqual([row["file_id"] for row in result["results"]], [102, 109, 103])
        ambiguous = result["results"][0]["metadata"]
        self.assertEqual(ambiguous["person_identity_status"], "ambiguous")
        self.assertEqual(ambiguous["person_identity_candidate_count"], 2)
        self.assertEqual(ambiguous["person_identity_ids"], [])
        self.assertEqual(ambiguous["person_identity_labels"], [])
        self.assertEqual(result["person_diversification_status"], "partial_ambiguous")
        self.assertEqual(result["person_diversification_ambiguous_count"], 1)
        self.assertEqual(result["person_diversification_unknown_count"], 0)
        self.assertEqual(result["person_diversification_known_identity_count"], 2)
        self.assertTrue(any("multiple authoritative person links" in warning for warning in result["warnings"]))
        self.assertEqual(before, after)

    def test_established_folder_link_requires_canonical_person_identity_type(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE file_identity_links SET source = 'ig_parent_folder', link_type = 'home_folder_member'")
            conn.execute("UPDATE identities SET identity_type = 'ig_folder'")
            conn.commit()
        with mock.patch("library_manager.search_execution._execute_search_impl") as execute_impl:
            result = execute_search(
                ReadOnlySQLite(self.db_path),
                SearchExecutionOptions(
                    search_id="global_image_similarity_search",
                    anchor_file_id=101,
                    candidate_limit=2,
                    limit=1,
                    diversify_by_person=True,
                ),
            )
        execute_impl.assert_not_called()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["scanned"], 0)
        self.assertTrue(
            any(error["code"] == "person_diversification_unavailable" for error in result["validation_errors"])
        )

    def test_person_diversification_unavailable_blocks_before_scoring(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("DROP TABLE identities")
            conn.commit()
        with mock.patch("library_manager.search_execution._execute_search_impl") as execute_impl:
            result = execute_search(
                ReadOnlySQLite(self.db_path),
                SearchExecutionOptions(
                    search_id="global_image_similarity_search",
                    anchor_file_id=101,
                    candidate_limit=2,
                    limit=1,
                    diversify_by_person=True,
                ),
            )
        execute_impl.assert_not_called()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["scanned"], 0)
        self.assertTrue(
            any(error["code"] == "person_diversification_unavailable" for error in result["validation_errors"])
        )

    def test_person_diversification_without_authoritative_links_blocks_before_scoring(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                UPDATE file_identity_links
                SET source = 'model', link_type = 'model_candidate'
                """
            )
            conn.commit()
        with mock.patch("library_manager.search_execution._execute_search_impl") as execute_impl:
            result = execute_search(
                ReadOnlySQLite(self.db_path),
                SearchExecutionOptions(
                    search_id="global_image_similarity_search",
                    anchor_file_id=101,
                    candidate_limit=2,
                    limit=1,
                    diversify_by_person=True,
                ),
            )
        execute_impl.assert_not_called()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["scanned"], 0)
        self.assertTrue(
            any(error["code"] == "person_diversification_unavailable" for error in result["validation_errors"])
        )

    def test_person_diversification_evidence_read_failure_blocks_before_scoring(self) -> None:
        with mock.patch(
            "library_manager.search_capabilities.authoritative_person_evidence_availability",
            return_value=PersonEvidenceAvailability(
                available=False,
                reason="Authoritative canonical person identity evidence could not be read safely.",
            ),
        ), mock.patch("library_manager.search_execution._execute_search_impl") as execute_impl:
            result = execute_search(
                ReadOnlySQLite(self.db_path),
                SearchExecutionOptions(
                    search_id="global_image_similarity_search",
                    anchor_file_id=101,
                    candidate_limit=2,
                    limit=1,
                    diversify_by_person=True,
                ),
            )
        execute_impl.assert_not_called()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["scanned"], 0)
        self.assertTrue(any("could not be read safely" in reason for reason in result["blocked_reasons"]))

    def test_capabilities_endpoint_exposes_deterministic_request_contract(self) -> None:
        client = TestClient(create_app())
        response = client.get("/search/capabilities?profile=fixture")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertIn("request_contract", data)
        self.assertEqual(data["request_contract"]["common_criteria"], [
            "root_id",
            "root_ids",
            "path_filter",
            "folder_filter",
            "include_tags",
            "include_all_tags",
            "include_any_tags",
            "exclude_tags",
            "estimate_only",
            "large_search_threshold",
            "allow_large_search",
        ])
        self.assertEqual(
            data["request_contract"]["common_request_options"],
            [
                "root_id",
                "root_ids",
                "path_filter",
                "folder_filter",
                "include_tags",
                "include_all_tags",
                "include_any_tags",
                "exclude_tags",
                "limit",
                "offset",
                "estimate_only",
                "large_search_threshold",
                "allow_large_search",
                "export_manifest",
            ],
        )
        self.assertEqual(data["request_contract"]["hard_caps"]["limit"], 100)
        self.assertEqual(data["request_contract"]["hard_caps"]["candidate_limit"], 10_000)
        self.assertEqual(
            data["request_contract"]["body_crop_result_window"],
            {
                "requested_window": "offset + limit",
                "effective_candidate_cap": "candidate_limit when supplied, otherwise hard_caps.candidate_limit",
                "impossible_window_behavior": "blocked before candidate scoring or result-row fetching",
                "estimate_only_behavior": "candidate sizing only; impossible windows report would_run=false",
            },
        )
        similarity = next(item for item in data["capabilities"] if item["id"] == "global_image_similarity_search")
        self.assertTrue(similarity["request_contract"]["can_estimate_without_scoring"])
        self.assertEqual(similarity["request_contract"]["anchor_input"], {"required": True, "one_of": ["anchor_file_id", "anchor_path"]})
        self.assertNotIn("required_anchor_inputs", similarity["request_contract"])
        self.assertIn("anchor_file_id", similarity["request_contract"]["request_options"])
        self.assertIn("include_tags", similarity["request_contract"]["request_options"])
        self.assertTrue(similarity["request_contract"]["read_only"])
        self.assertTrue(data["request_contract"]["execution_modes"])

    def test_post_and_get_search_requests_normalize_to_the_same_parameters(self) -> None:
        self._seed_search_criteria_fixture()
        client = TestClient(create_app())
        params = [
            ("profile", "fixture"),
            ("limit", "10"),
            ("estimate_only", "true"),
            ("root_ids", "decided"),
            ("include_any_tags", "favorite"),
            ("include_any_tags", "black"),
            ("path_filter", "portrait"),
        ]
        get_response = client.get("/search/execute/body_crop_candidate_search", params=params)
        self.assertEqual(get_response.status_code, 200)
        post_response = client.post(
            "/search/execute",
            json={
                "profile": "fixture",
                "search_mode": "body_crop_candidate_search",
                "limit": 10,
                "estimate_only": True,
                "root_ids": ["decided"],
                "include_any_tags": ["favorite", "black"],
                "path_filter": "portrait",
            },
        )
        self.assertEqual(post_response.status_code, 200)
        get_data = get_response.json()["data"]
        post_payload = post_response.json()
        post_data = post_payload["data"]
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = run_search_cli(
                [
                    "body_crop_candidate_search",
                    "--profile",
                    "fixture",
                    "--limit",
                    "10",
                    "--estimate-only",
                    "--root-id",
                    "decided",
                    "--include-any-tags",
                    "favorite,black",
                    "--path-filter",
                    "portrait",
                    "--summary",
                ]
            )
        self.assertEqual(code, 0)
        cli_data = json.loads(stdout.getvalue())
        self.assertTrue(post_payload["ok"])
        self.assertEqual(post_data["status"], "ok")
        self.assertEqual(post_data["parameters"], get_data["parameters"])
        self.assertEqual(post_data["criteria"], get_data["criteria"])
        self.assertEqual(cli_data["criteria"], post_data["criteria"])
        self.assertEqual(cli_data["would_run"], post_data["would_run"])
        self.assertIn("timing_ms", post_data)
        self.assertGreaterEqual(post_data["timing_ms"]["total"], 0.0)
        self.assertEqual(post_data["warnings"], [])
        self.assertEqual(post_data["suggestions"], [])
        self.assertTrue(post_data["read_only"])
        self.assertFalse(post_data["database_written"])
        self.assertIn("request_id", post_payload)

    def test_invalid_requests_share_core_validation_across_operator_entry_points(self) -> None:
        client = TestClient(create_app())
        cases = (
            {
                "name": "unknown",
                "search_id": "not_a_real_mode",
                "options": {},
                "query": {},
                "cli": [],
                "post": {},
                "code": "unknown_search_mode",
                "message": "Unknown search capability",
            },
            {
                "name": "deferred",
                "search_id": "pose_similarity_search",
                "options": {},
                "query": {},
                "cli": [],
                "post": {},
                "code": "search_mode_not_executable",
                "message": "Pose similarity",
            },
            {
                "name": "historical_non_executable",
                "search_id": "compatible_face_search",
                "options": {},
                "query": {},
                "cli": [],
                "post": {},
                "code": "search_mode_not_executable",
                "message": "historical or informational",
            },
            {
                "name": "missing_anchor",
                "search_id": "global_image_similarity_search",
                "options": {"candidate_limit": 10},
                "query": {"candidate_limit": 10},
                "cli": ["--candidate-limit", "10"],
                "post": {"candidate_limit": 10},
                "code": "missing_required_anchor",
                "message": "anchor_file_id or anchor_path is required",
            },
            {
                "name": "unsupported_body_option",
                "search_id": "person_bbox_search",
                "options": {"distinct_files": True},
                "query": {"distinct_files": True},
                "cli": ["--distinct-files"],
                "post": {"distinct_files": True},
                "code": "unsupported_request_option",
                "message": "distinct_files",
            },
        )
        with mock.patch(
            "library_manager.search_execution._execute_search_impl",
            side_effect=AssertionError("invalid request reached mode execution"),
        ):
            for case in cases:
                with self.subTest(case=case["name"], entry="direct"):
                    result = execute_search(
                        ReadOnlySQLite(self.db_path),
                        SearchExecutionOptions(search_id=case["search_id"], **case["options"]),
                    )
                    self.assertEqual(result["status"], "blocked")
                    self.assertEqual(result["scanned"], 0)
                    self.assertEqual(result["returned"], 0)
                    self.assertFalse(result["database_written"])
                    self.assertTrue(any(error["code"] == case["code"] for error in result["validation_errors"]))

                with self.subTest(case=case["name"], entry="post"):
                    response = client.post(
                        "/search/execute",
                        json={"profile": "fixture", "search_mode": case["search_id"], "limit": 5, **case["post"]},
                    )
                    payload = response.json()
                    self.assertFalse(payload["ok"])
                    self.assertTrue(any(error["code"] == case["code"] for error in payload["errors"]))

                with self.subTest(case=case["name"], entry="get"):
                    response = client.get(
                        f"/search/execute/{case['search_id']}",
                        params={"profile": "fixture", "limit": 5, **case["query"]},
                    )
                    payload = response.json()
                    self.assertFalse(payload["ok"])
                    self.assertTrue(any(error["code"] == case["code"] for error in payload["errors"]))

                with self.subTest(case=case["name"], entry="cli"):
                    output_path = Path(self.tmp.name) / "reports" / f"invalid-{case['name']}.json"
                    stdout = io.StringIO()
                    with redirect_stdout(stdout):
                        code = run_search_cli(
                            [
                                case["search_id"],
                                "--db-path",
                                str(self.db_path),
                                "--limit",
                                "5",
                                *case["cli"],
                                "--output",
                                str(output_path),
                            ]
                        )
                    result = json.loads(stdout.getvalue())
                    self.assertEqual(code, 2)
                    self.assertTrue(any(error["code"] == case["code"] for error in result["validation_errors"]))
                    self.assertFalse(output_path.exists())

                with self.subTest(case=case["name"], entry="review"):
                    response = client.get(
                        f"/search/review/{case['search_id']}.html",
                        params={"profile": "fixture", "limit": 5, **case["query"]},
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("<tr><th>status</th><td>blocked</td></tr>", response.text)
                    self.assertIn(case["message"], response.text)

    def test_direct_conflicting_anchors_block_before_embedding_lookup(self) -> None:
        with mock.patch(
            "library_manager.search_execution._execute_search_impl",
            side_effect=AssertionError("conflicting anchors reached execution"),
        ):
            result = execute_search(
                ReadOnlySQLite(self.db_path),
                SearchExecutionOptions(
                    search_id="global_image_similarity_search",
                    anchor_file_id=101,
                    anchor_path="relative-anchor.jpg",
                    candidate_limit=10,
                ),
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["scanned"], 0)
        self.assertEqual(result["returned"], 0)
        self.assertTrue(any(error["code"] == "invalid_request" for error in result["validation_errors"]))

    def test_core_option_overrides_cannot_bypass_mode_contract(self) -> None:
        with mock.patch(
            "library_manager.search_execution._execute_search_impl",
            side_effect=AssertionError("unsupported override reached execution"),
        ):
            result = execute_search(
                ReadOnlySQLite(self.db_path),
                SearchRequestCommon(search_id="person_bbox_search"),
                option_overrides={"distinct_files": True},
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["scanned"], 0)
        self.assertTrue(any(error["code"] == "unsupported_request_option" for error in result["validation_errors"]))

    def test_core_normalization_failures_return_safe_validation_blocks(self) -> None:
        cases = (
            (
                "unknown_override",
                SearchExecutionOptions(search_id="body_crop_candidate_search", limit=5),
                {"not_a_real_option": True},
            ),
            (
                "invalid_override_type",
                SearchExecutionOptions(search_id="body_crop_candidate_search", limit=5),
                {"limit": object()},
            ),
            (
                "malformed_direct_options",
                SearchExecutionOptions(search_id="body_crop_candidate_search", root_ids=None),
                None,
            ),
        )
        for name, options, overrides in cases:
            decision = validate_search_request(
                ReadOnlySQLite(self.db_path),
                options,
                option_overrides=overrides,
            )
            self.assertIsNone(decision.capability)
            self.assertEqual(decision.options, decision.options.normalized())
            self.assertEqual(decision.errors[0]["code"], "invalid_request")
            with self.subTest(case=name), mock.patch(
                "library_manager.search_execution._execute_search_impl",
                side_effect=AssertionError("normalization failure reached mode execution"),
            ), mock.patch(
                "library_manager.search_execution.cosine_similarity",
                side_effect=AssertionError("normalization failure reached scoring"),
            ), mock.patch(
                "library_manager.search_execution._global_embedding_source",
                side_effect=AssertionError("normalization failure reached embedding lookup"),
            ), mock.patch(
                "library_manager.search_export.build_search_manifest",
                side_effect=AssertionError("normalization failure reached export generation"),
            ), mock.patch(
                "library_manager.search_export.write_search_export",
                side_effect=AssertionError("normalization failure reached export writing"),
            ), mock.patch(
                "library_manager.search_export.search_result_to_html",
                side_effect=AssertionError("normalization failure reached report generation"),
            ):
                result = execute_search(
                    ReadOnlySQLite(self.db_path),
                    options,
                    option_overrides=overrides,
                )
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["scanned"], 0)
            self.assertEqual(result["returned"], 0)
            self.assertTrue(result["read_only"])
            self.assertFalse(result["database_written"])
            self.assertEqual(result["validation_errors"], [
                {
                    "code": "invalid_request",
                    "message": "Search request options could not be normalized safely.",
                }
            ])

    def test_get_and_review_reject_explicit_unsupported_false_option(self) -> None:
        client = TestClient(create_app())
        for path in (
            "/search/execute/person_bbox_search",
            "/search/review/person_bbox_search.html",
        ):
            with self.subTest(path=path), mock.patch(
                "library_manager.search_execution._execute_search_impl",
                side_effect=AssertionError("unsupported false option reached execution"),
            ):
                response = client.get(path, params={"profile": "fixture", "distinct_files": "false"})
            self.assertEqual(response.status_code, 200)
            if path.endswith(".html"):
                self.assertIn("<tr><th>status</th><td>blocked</td></tr>", response.text)
                self.assertIn("distinct_files", response.text)
            else:
                payload = response.json()
                self.assertFalse(payload["ok"])
                self.assertTrue(any(error["code"] == "unsupported_request_option" for error in payload["errors"]))

    def test_post_estimate_only_does_not_execute_expensive_scoring(self) -> None:
        self._seed_search_criteria_fixture()
        client = TestClient(create_app())
        with mock.patch("library_manager.search_execution.cosine_similarity", side_effect=AssertionError("scoring should not run")):
            response = client.post(
                "/search/execute",
                json={
                    "profile": "fixture",
                    "search_mode": "global_image_similarity_search",
                    "anchor_file_id": 101,
                    "limit": 10,
                    "candidate_limit": 10,
                    "estimate_only": True,
                    "include_any_tags": ["portrait"],
                },
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["candidate_count_estimate"], 1)
        self.assertEqual(data["returned"], 0)
        self.assertEqual(data["scanned"], 0)
        self.assertTrue(data["read_only"])
        self.assertFalse(data["database_written"])
        self.assertEqual(data["warnings"], [])
        self.assertEqual(data["suggestions"], [])

    def test_post_large_search_remains_blocked_until_explicitly_allowed(self) -> None:
        self._seed_large_tag_pool()
        client = TestClient(create_app())
        response = client.post(
            "/search/execute",
            json={
                "profile": "fixture",
                "search_mode": "body_crop_candidate_search",
                "root_ids": ["ig"],
                "limit": 10,
                "large_search_threshold": 1,
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["status"], "blocked")
        self.assertTrue(data["would_exceed_threshold"])
        self.assertFalse(data["would_run"])
        self.assertEqual(data["warnings"], [])
        self.assertEqual(data["suggestions"], [])
        self.assertTrue(any("large_search_threshold" in reason for reason in data["blocked_reasons"]))

    def test_non_executable_registry_capability_is_blocked_before_execute_search(self) -> None:
        client = TestClient(create_app())
        with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=AssertionError("mode execution should not run")):
            response = client.post(
                "/search/execute",
                json={
                    "profile": "fixture",
                    "search_mode": "pose_similarity_search",
                    "limit": 5,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["status"], "blocked")
        self.assertEqual(data["execution_state"], "deferred")
        self.assertFalse(data["would_run"])
        self.assertTrue(any(error["code"] == "search_mode_not_executable" for error in payload["errors"]))
        self.assertTrue(any("pose similarity" in reason.lower() for reason in data["blocked_reasons"]))

    def test_known_not_implemented_registry_capability_is_blocked_before_execute_search(self) -> None:
        client = TestClient(create_app())
        with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=AssertionError("mode execution should not run")):
            response = client.post(
                "/search/execute",
                json={
                    "profile": "fixture",
                    "search_mode": "compatible_face_search",
                    "limit": 5,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["status"], "blocked")
        self.assertEqual(data["execution_state"], "not_implemented")
        self.assertFalse(data["would_run"])
        self.assertTrue(any(error["code"] == "search_mode_not_executable" for error in payload["errors"]))

    def test_missing_required_similarity_anchor_blocks_before_execute_search(self) -> None:
        client = TestClient(create_app())
        with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=AssertionError("mode execution should not run")):
            response = client.post(
                "/search/execute",
                json={
                    "profile": "fixture",
                    "search_mode": "global_image_similarity_search",
                    "candidate_limit": 10,
                    "limit": 5,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["status"], "blocked")
        self.assertFalse(data["would_run"])
        self.assertTrue(any(error["code"] == "missing_required_anchor" for error in payload["errors"]))

    def test_post_allow_large_search_permits_bounded_execution(self) -> None:
        self._seed_large_tag_pool()
        client = TestClient(create_app())
        response = client.post(
            "/search/execute",
            json={
                "profile": "fixture",
                "search_mode": "body_crop_candidate_search",
                "root_ids": ["ig"],
                "limit": 5,
                "large_search_threshold": 1,
                "allow_large_search": True,
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertFalse(data["database_written"])
        self.assertTrue(data["read_only"])
        self.assertGreater(data["returned"], 0)
        self.assertEqual(data["warnings"], [])
        self.assertEqual(data["suggestions"], [])

    def test_person_bbox_distinct_files_is_blocked_before_execute_search(self) -> None:
        client = TestClient(create_app())
        with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=AssertionError("mode execution should not run")):
            response = client.post(
                "/search/execute",
                json={
                    "profile": "fixture",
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
        self.assertTrue(any("distinct_files" in reason for reason in payload["data"]["blocked_reasons"]))

    def test_body_crop_distinct_files_is_accepted(self) -> None:
        client = TestClient(create_app())
        with mock.patch("library_manager.api.search.execute_search") as mocked_execute:
            mocked_execute.return_value = {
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
            response = client.post(
                "/search/execute",
                json={
                    "profile": "fixture",
                    "search_mode": "body_crop_candidate_search",
                    "distinct_files": True,
                    "limit": 5,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(mocked_execute.called)

    def test_global_image_similarity_region_types_are_blocked_before_execute_search(self) -> None:
        client = TestClient(create_app())
        with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=AssertionError("mode execution should not run")):
            response = client.post(
                "/search/execute",
                json={
                    "profile": "fixture",
                    "search_mode": "global_image_similarity_search",
                    "anchor_file_id": 101,
                    "candidate_limit": 10,
                    "region_types": ["upper_body"],
                    "limit": 5,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")
        self.assertTrue(any(error["code"] == "unsupported_request_option" for error in payload["errors"]))
        self.assertTrue(any("region_types" in reason for reason in payload["data"]["blocked_reasons"]))

    def test_unknown_extra_post_fields_are_rejected_structurally(self) -> None:
        client = TestClient(create_app())
        with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=AssertionError("mode execution should not run")):
            response = client.post(
                "/search/execute",
                json={
                    "profile": "fixture",
                    "search_mode": "body_crop_candidate_search",
                    "limit": 5,
                    "bogus_field": True,
                },
            )
        self.assertEqual(response.status_code, 422)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")
        self.assertTrue(any(error["code"] == "invalid_request" for error in payload["errors"]))

    def test_unrelated_endpoint_validation_is_not_rewritten_as_search_response(self) -> None:
        client = TestClient(create_app())
        response = client.post("/ingestion/preflight?profile=fixture", json={})
        self.assertEqual(response.status_code, 422)
        payload = response.json()
        self.assertIn("detail", payload)
        self.assertNotIn("would_run", payload)
        self.assertNotIn("scanned", payload)

    def test_invalid_post_requests_do_not_execute_scoring(self) -> None:
        client = TestClient(create_app())
        with mock.patch("library_manager.search_execution._execute_search_impl", side_effect=AssertionError("mode execution should not run")):
            response = client.post("/search/execute", json={"profile": "fixture", "limit": 5})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        data = payload["data"]
        self.assertEqual(data["status"], "blocked")
        self.assertTrue(any("search_id or search_mode is required" in reason for reason in data["blocked_reasons"]))
        self.assertTrue(any(error["code"] == "invalid_request" for error in payload["errors"]))

    def test_post_search_id_and_search_mode_whitespace_normalize_consistently(self) -> None:
        self._seed_search_criteria_fixture()
        client = TestClient(create_app())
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
        for body, should_execute, expected_status in (
            (
                {
                    "profile": "fixture",
                    "search_id": "   ",
                    "search_mode": "body_crop_candidate_search",
                    "limit": 5,
                },
                True,
                "ok",
            ),
            (
                {
                    "profile": "fixture",
                    "search_id": "body_crop_candidate_search",
                    "search_mode": "   ",
                    "limit": 5,
                },
                True,
                "ok",
            ),
            (
                {
                    "profile": "fixture",
                    "search_id": " body_crop_candidate_search ",
                    "search_mode": "body_crop_candidate_search",
                    "limit": 5,
                },
                True,
                "ok",
            ),
            (
                {
                    "profile": "fixture",
                    "search_id": "body_crop_candidate_search",
                    "search_mode": "global_image_similarity_search",
                    "limit": 5,
                },
                False,
                "blocked",
            ),
            (
                {
                    "profile": "fixture",
                    "search_id": "   ",
                    "search_mode": "   ",
                    "limit": 5,
                },
                False,
                "blocked",
            ),
        ):
            with self.subTest(body=body):
                with mock.patch("library_manager.search_execution._execute_search_impl", return_value=valid_result) as mocked_execute:
                    response = client.post("/search/execute", json=body)
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(payload["data"]["status"], expected_status)
                if should_execute:
                    self.assertEqual(mocked_execute.call_count, 1)
                    self.assertTrue(payload["ok"])
                else:
                    self.assertEqual(mocked_execute.call_count, 0)
                    self.assertFalse(payload["ok"])
                    self.assertTrue(any(error["code"] == "invalid_request" for error in payload["errors"]))

    def test_unknown_post_search_mode_returns_clear_error(self) -> None:
        client = TestClient(create_app())
        response = client.post(
            "/search/execute",
            json={"profile": "fixture", "search_mode": "not_real", "limit": 5},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "blocked")
        self.assertTrue(any(error["code"] == "unknown_search_mode" for error in payload["errors"]))

    def test_blocked_response_when_schema_or_runtime_data_is_missing(self) -> None:
        stock = execute_search(
            ReadOnlySQLite(FIXTURE),
            SearchExecutionOptions(
                search_id="global_image_similarity_search",
                anchor_file_id=101,
                limit=5,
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
        self.assertEqual(region_types, ["full_person", "upper_body"])
        for region_type in region_types:
            self.assertIn(region_type, BODY_CROP_REGION_TYPES)
        self.assertNotIn("face", region_types)
        self.assertNotIn("head", region_types)
        metadata = result["results"][1]["metadata"]
        self.assertEqual(metadata["region_id"], 3)
        self.assertEqual(metadata["bbox"], {"x1": 12.0, "y1": 22.0, "x2": 52.0, "y2": 82.0})
        self.assertEqual(metadata["crop_width"], 40)
        self.assertEqual(metadata["crop_height"], 60)
        self.assertEqual(metadata["source_width"], 100)
        self.assertEqual(metadata["source_height"], 200)
        self.assertIn("upper_body crop is marked usable", result["results"][1]["reason"])

    def test_body_crop_candidate_filters_exclude_truncated_and_embedding_unusable(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "full_person", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 1, 1),
                (2, 103, "upper_body", 1.0, 12, 22, 82, 122, 70, 100, 100, 200, 0, 0),
                (3, 104, "torso", 1.0, 14, 24, 74, 124, 60, 100, 100, 200, 0, 1),
            ]
        )
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10, exclude_truncated=True),
        )
        self.assertEqual([item["metadata"]["region_id"] for item in result["results"]], [3, 2])
        self.assertFalse(any(item["metadata"]["region_truncated"] for item in result["results"]))

        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10, usable_for_embedding_only=True),
        )
        self.assertEqual([item["metadata"]["region_id"] for item in result["results"]], [3, 1])
        self.assertTrue(all(item["metadata"]["usable_for_embedding"] for item in result["results"]))

    def test_body_crop_candidate_min_crop_dimensions_and_region_type_filter(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "full_person", 1.0, 10, 20, 90, 180, 80, 160, 100, 200),
                (2, 103, "upper_body", 1.0, 12, 22, 52, 82, 40, 60, 100, 200),
                (3, 104, "pelvis_hips", 1.0, 14, 24, 104, 154, 90, 130, 100, 200),
            ]
        )
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10, min_crop_width=80, min_crop_height=120),
        )
        self.assertEqual([item["metadata"]["region_id"] for item in result["results"]], [1, 3])

        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10, region_types=("pelvis_hips",)),
        )
        self.assertEqual([item["metadata"]["region_type"] for item in result["results"]], ["pelvis_hips"])
        self.assertFalse(result["database_written"])

    def test_body_crop_candidate_invalid_region_type_is_blocked(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "full_person", 1.0, 10, 20, 90, 180, 80, 160, 100, 200),
            ]
        )
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10, region_types=("face",)),
        )
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(any("Invalid body crop region_type" in reason for reason in result["blocked_reasons"]))
        self.assertFalse(result["database_written"])

    def test_body_crop_candidate_distinct_files_returns_best_region_per_file(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "waist", 1.0, 10, 20, 50, 60, 40, 40, 100, 200, 0, 0),
                (2, 101, "upper_body", 1.0, 12, 22, 92, 142, 80, 120, 100, 200, 0, 1),
                (3, 103, "torso", 1.0, 14, 24, 74, 124, 60, 100, 100, 200, 0, 1),
                (4, 103, "full_person", 1.0, 16, 26, 56, 86, 40, 60, 100, 200, 1, 1),
            ]
        )
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10, distinct_files=True),
        )
        self.assertEqual([item["file_id"] for item in result["results"]], [101, 103])
        self.assertEqual([item["metadata"]["region_id"] for item in result["results"]], [2, 3])
        self.assertFalse(result["database_written"])

    def test_body_crop_person_diversification_uses_file_identity_links_not_file_ids(self) -> None:
        self._add_person_diversification_fixture()
        self._create_pose_derived_regions(
            [
                (1, 101, "full_person", 1.0, 0, 0, 100, 160, 100, 160, 100, 200),
                (2, 109, "full_person", 0.9, 0, 0, 90, 150, 90, 150, 100, 200),
                (3, 103, "full_person", 0.8, 0, 0, 80, 140, 80, 140, 100, 200),
                (4, 104, "full_person", 0.7, 0, 0, 70, 130, 70, 130, 100, 200),
            ]
        )
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                candidate_limit=10,
                limit=3,
                diversify_by_person=True,
            ),
        )
        self.assertEqual([row["file_id"] for row in result["results"]], [101, 103, 104])
        self.assertNotIn(109, [row["file_id"] for row in result["results"]])
        self.assertEqual(result["person_diversification_status"], "partial_unknown")
        self.assertEqual(result["status"], "partially_available")

    def test_body_crop_pool_limit_never_exceeds_effective_candidate_cap(self) -> None:
        self.assertEqual(
            _body_crop_pool_limit(
                SearchExecutionOptions(
                    search_id="body_crop_candidate_search",
                    limit=100,
                    offset=MAX_CANDIDATE_LIMIT * 2,
                )
            ),
            MAX_CANDIDATE_LIMIT,
        )
        self.assertEqual(
            _body_crop_pool_limit(
                SearchExecutionOptions(
                    search_id="body_crop_candidate_search",
                    limit=100,
                    offset=5_000,
                    candidate_limit=250,
                )
            ),
            250,
        )
        self.assertEqual(
            _body_crop_pool_limit(
                SearchExecutionOptions(
                    search_id="body_crop_candidate_search",
                    limit=10,
                    offset=240,
                    candidate_limit=250,
                )
            ),
            250,
        )

    def test_body_crop_window_equal_to_effective_cap_is_allowed(self) -> None:
        self._seed_search_criteria_fixture()
        for extra_options in ({}, {"distinct_files": True}):
            with self.subTest(extra_options=extra_options):
                db = ReadOnlySQLite(self.db_path)
                result = execute_search(
                    db,
                    SearchExecutionOptions(
                        search_id="body_crop_candidate_search",
                        limit=1,
                        offset=1,
                        candidate_limit=2,
                        **extra_options,
                    ),
                )
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["requested_window"], 2)
                self.assertEqual(result["effective_candidate_cap"], 2)
                self.assertTrue(result["result_window_within_cap"])
                self.assertTrue(_body_crop_result_queries(db))
                self.assertFalse(result["database_written"])

    def test_body_crop_impossible_window_blocks_before_direct_or_post_filter_row_query(self) -> None:
        self._seed_search_criteria_fixture()
        variants = (
            ("direct_sql", {}),
            ("distinct_files", {"distinct_files": True}),
            ("diversify_by_folder", {"diversify_by_folder": True}),
            ("diversify_by_person", {"diversify_by_person": True}),
        )
        before = _count(self.db_path, "pose_derived_regions")
        for name, extra_options in variants:
            with self.subTest(path=name):
                db = ReadOnlySQLite(self.db_path)
                result = execute_search(
                    db,
                    SearchExecutionOptions(
                        search_id="body_crop_candidate_search",
                        limit=5,
                        offset=250,
                        candidate_limit=250,
                        **extra_options,
                    ),
                )
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["requested_window"], 255)
                self.assertEqual(result["effective_candidate_cap"], 250)
                self.assertFalse(result["result_window_within_cap"])
                self.assertEqual(result["scanned"], 0)
                self.assertEqual(result["returned"], 0)
                self.assertFalse(result["would_run"])
                self.assertFalse(result["database_written"])
                self.assertFalse(_body_crop_result_queries(db))
                self.assertTrue(any("offset cannot enlarge" in reason for reason in result["blocked_reasons"]))
                self.assertTrue(any("Lower offset or limit" in suggestion for suggestion in result["suggestions"]))
        self.assertEqual(_count(self.db_path, "pose_derived_regions"), before)

    def test_body_crop_absent_candidate_limit_uses_hard_cap(self) -> None:
        self._seed_search_criteria_fixture()
        allowed = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=1,
                offset=MAX_CANDIDATE_LIMIT - 1,
            ),
        )
        self.assertEqual(allowed["status"], "ok")
        self.assertEqual(allowed["effective_candidate_cap"], MAX_CANDIDATE_LIMIT)
        self.assertTrue(allowed["result_window_within_cap"])

        db = ReadOnlySQLite(self.db_path)
        blocked = execute_search(
            db,
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=1,
                offset=MAX_CANDIDATE_LIMIT,
            ),
        )
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["effective_candidate_cap"], MAX_CANDIDATE_LIMIT)
        self.assertFalse(_body_crop_result_queries(db))

    def test_body_crop_estimate_sizes_candidates_without_fetching_or_scoring_rows(self) -> None:
        self._seed_search_criteria_fixture()
        db = ReadOnlySQLite(self.db_path)
        result = execute_search(
            db,
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=1,
                offset=2,
                candidate_limit=2,
                distinct_files=True,
                estimate_only=True,
            ),
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["candidate_count_estimate"], 3)
        self.assertEqual(result["requested_window"], 3)
        self.assertEqual(result["effective_candidate_cap"], 2)
        self.assertFalse(result["result_window_within_cap"])
        self.assertFalse(result["would_run"])
        self.assertEqual(result["scanned"], 0)
        self.assertEqual(result["returned"], 0)
        self.assertEqual(result["results"], [])
        self.assertFalse(_body_crop_result_queries(db))
        self.assertFalse(result["database_written"])

    def test_cli_main_api_and_review_cannot_bypass_body_crop_window_enforcement(self) -> None:
        self._seed_search_criteria_fixture()
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = run_search_cli(
                [
                    "body_crop_candidate_search",
                    "--db-path",
                    str(self.db_path),
                    "--limit",
                    "1",
                    "--offset",
                    "2",
                    "--candidate-limit",
                    "2",
                    "--distinct-files",
                ]
            )
        self.assertEqual(code, 2)
        cli_result = json.loads(stdout.getvalue())
        self.assertEqual(cli_result["status"], "blocked")
        self.assertEqual(cli_result["scanned"], 0)
        self.assertEqual(cli_result["returned"], 0)

        client = TestClient(create_app())
        response = client.post(
            "/search/execute",
            json={
                "profile": "fixture",
                "search_mode": "body_crop_candidate_search",
                "limit": 1,
                "offset": 2,
                "candidate_limit": 2,
                "distinct_files": True,
            },
        )
        self.assertEqual(response.status_code, 200)
        api_result = response.json()["data"]
        self.assertEqual(api_result["status"], "blocked")
        self.assertEqual(api_result["requested_window"], 3)
        self.assertEqual(api_result["effective_candidate_cap"], 2)
        self.assertEqual(api_result["scanned"], 0)
        self.assertEqual(api_result["returned"], 0)
        self.assertFalse(api_result["database_written"])

        query = {
            "profile": "fixture",
            "limit": 1,
            "offset": 2,
            "candidate_limit": 2,
            "distinct_files": True,
        }
        get_response = client.get("/search/execute/body_crop_candidate_search", params=query)
        self.assertEqual(get_response.status_code, 200)
        get_result = get_response.json()["data"]
        self.assertEqual(get_result["status"], "blocked")
        self.assertEqual(get_result["requested_window"], 3)
        self.assertEqual(get_result["scanned"], 0)
        self.assertEqual(get_result["returned"], 0)

        review_response = client.get("/search/review/body_crop_candidate_search.html", params=query)
        self.assertEqual(review_response.status_code, 200)
        self.assertIn("<tr><th>status</th><td>blocked</td></tr>", review_response.text)
        self.assertIn("<tr><th>returned</th><td>0</td></tr>", review_response.text)
        self.assertIn("<tr><th>scanned</th><td>0</td></tr>", review_response.text)
        self.assertIn("<tr><th>database_written</th><td>False</td></tr>", review_response.text)

    def test_cli_validation_exit_summary_and_threshold_block_contract(self) -> None:
        validation_output = Path(self.tmp.name) / "reports" / "invalid-summary.json"
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            validation_code = run_search_cli(
                [
                    "person_bbox_search",
                    "--db-path",
                    str(self.db_path),
                    "--distinct-files",
                    "--summary",
                    "--output",
                    str(validation_output),
                ]
            )
        validation_summary = json.loads(stdout.getvalue())
        self.assertEqual(validation_code, 2)
        self.assertEqual(
            [error["code"] for error in validation_summary["validation_errors"]],
            ["unsupported_request_option"],
        )
        self.assertFalse(validation_output.exists())

        self._seed_large_tag_pool()
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            threshold_code = run_search_cli(
                [
                    "body_crop_candidate_search",
                    "--db-path",
                    str(self.db_path),
                    "--root-id",
                    "ig",
                    "--large-search-threshold",
                    "1",
                    "--summary",
                ]
            )
        threshold_summary = json.loads(stdout.getvalue())
        self.assertEqual(threshold_code, 0)
        self.assertEqual(threshold_summary["status"], "blocked")
        self.assertEqual(threshold_summary["validation_errors"], [])
        self.assertTrue(threshold_summary["would_exceed_threshold"])

        self.assertEqual(_result_exit_code({"status": "error", "validation_errors": []}), 1)
        for status in ("ok", "estimated", "partially_available", "blocked"):
            self.assertEqual(_result_exit_code({"status": status, "validation_errors": []}), 0)

    def test_body_crop_summary_includes_region_metadata(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
            ]
        )
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10))
        summary = _summary(result)
        top = summary["top_results"][0]
        self.assertEqual(top["region_id"], 1)
        self.assertEqual(top["region_type"], "pelvis_hips")
        self.assertEqual(top["crop_width"], 80)
        self.assertEqual(top["crop_height"], 160)
        self.assertEqual(top["region_truncated"], 0)
        self.assertEqual(top["usable_for_embedding"], 1)
        self.assertIn("score", top)
        self.assertEqual(summary["requested_window"], 10)
        self.assertEqual(summary["effective_candidate_cap"], MAX_CANDIDATE_LIMIT)
        self.assertTrue(summary["result_window_within_cap"])

    def test_cli_estimate_only_parses_tag_filters(self) -> None:
        self._seed_search_criteria_fixture()
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = run_search_cli(
                [
                    "body_crop_candidate_search",
                    "--profile",
                    "fixture",
                    "--limit",
                    "10",
                    "--estimate-only",
                    "--include-tags",
                    "portrait",
                    "--include-any-tags",
                    "favorite",
                    "--exclude-tags",
                    "watermark_present_candidate",
                ]
            )
        self.assertEqual(code, 0)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["candidate_count_estimate"], 1)
        self.assertFalse(result["would_exceed_threshold"])
        self.assertTrue(result["would_run"])
        self.assertEqual(result["criteria"]["include_tags"], ["portrait"])
        self.assertEqual(result["criteria"]["include_any_tags"], ["favorite"])
        self.assertEqual(result["criteria"]["exclude_tags"], ["watermark_present_candidate"])
        self.assertEqual(result["returned"], 0)
        self.assertEqual(result["scanned"], 0)

    def test_api_estimate_only_parses_tag_filters(self) -> None:
        self._seed_search_criteria_fixture()
        client = TestClient(create_app())
        response = client.get(
            "/search/execute/body_crop_candidate_search",
            params=[
                ("profile", "fixture"),
                ("limit", "10"),
                ("estimate_only", "true"),
                ("include_tags", "portrait"),
                ("include_any_tags", "favorite"),
                ("exclude_tags", "watermark_present_candidate"),
            ],
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["candidate_count_estimate"], 1)
        self.assertFalse(data["would_exceed_threshold"])
        self.assertTrue(data["would_run"])
        self.assertEqual(data["criteria"]["include_tags"], ["portrait"])
        self.assertEqual(data["criteria"]["include_any_tags"], ["favorite"])
        self.assertEqual(data["criteria"]["exclude_tags"], ["watermark_present_candidate"])

    def test_tag_filters_narrow_body_crop_candidates(self) -> None:
        self._seed_search_criteria_fixture()
        db = ReadOnlySQLite(self.db_path)

        all_tags = execute_search(
            db,
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=10,
                include_all_tags=("portrait", "favorite"),
            ),
        )
        self.assertEqual([item["file_id"] for item in all_tags["results"]], [101])

        any_tags = execute_search(
            db,
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=10,
                include_any_tags=("favorite", "black"),
            ),
        )
        self.assertEqual([item["file_id"] for item in any_tags["results"]], [101, 120])

        excluded = execute_search(
            db,
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=10,
                exclude_tags=("favorite",),
            ),
        )
        self.assertEqual([item["file_id"] for item in excluded["results"]], [120, 103])
        self.assertFalse(excluded["database_written"])

    def test_root_path_and_folder_filters_narrow_candidates(self) -> None:
        self._seed_search_criteria_fixture()
        db = ReadOnlySQLite(self.db_path)

        by_root = execute_search(
            db,
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=10,
                root_ids=("decided",),
            ),
        )
        self.assertEqual([item["file_id"] for item in by_root["results"]], [120])

        by_path = execute_search(
            db,
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=10,
                path_filter="portrait.jpg",
            ),
        )
        self.assertEqual([item["file_id"] for item in by_path["results"]], [103])

        by_folder = execute_search(
            db,
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=10,
                folder_filter="joialexandri",
            ),
        )
        self.assertEqual([item["file_id"] for item in by_folder["results"]], [101])

    def test_large_folder_pool_narrowed_below_threshold_by_tags_runs_normally(self) -> None:
        self._seed_large_tag_pool()
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=10,
                root_ids=("decided",),
                large_search_threshold=1,
            ),
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual([item["file_id"] for item in result["results"]], [120])

    def test_post_filter_count_not_original_folder_count_controls_blocking(self) -> None:
        self._seed_large_tag_pool()
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=10,
                root_ids=("ig",),
                large_search_threshold=1,
            ),
        )
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(result["would_exceed_threshold"])
        self.assertFalse(result["would_run"])
        self.assertEqual(result["candidate_count"], 5)

    def test_post_filter_count_above_threshold_is_blocked(self) -> None:
        self._seed_large_tag_pool()
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=10,
                path_filter="img_",
                large_search_threshold=1,
            ),
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["candidate_count"], 3)
        self.assertTrue(result["would_exceed_threshold"])
        self.assertFalse(result["would_run"])
        self.assertTrue(any("large_search_threshold" in reason for reason in result["blocked_reasons"]))

    def test_allow_large_search_permits_blocked_search(self) -> None:
        self._seed_large_tag_pool()
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="body_crop_candidate_search",
                limit=10,
                folder_filter="joialexandri",
                large_search_threshold=1,
                allow_large_search=True,
            ),
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual({item["file_id"] for item in result["results"]}, {101, 150, 152})
        self.assertFalse(result["database_written"])

    def test_estimate_only_returns_candidate_count_without_scoring(self) -> None:
        self._seed_search_criteria_fixture()
        with mock.patch("library_manager.search_execution.cosine_similarity", side_effect=AssertionError("scoring should not run")):
            result = execute_search(
                ReadOnlySQLite(self.db_path),
                SearchExecutionOptions(
                    search_id="global_image_similarity_search",
                    anchor_file_id=101,
                    include_any_tags=("portrait",),
                    estimate_only=True,
                ),
            )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["candidate_count_estimate"], 1)
        self.assertTrue(result["would_run"])
        self.assertFalse(result["would_exceed_threshold"])
        self.assertEqual(result["returned"], 0)
        self.assertEqual(result["scanned"], 0)
        self.assertEqual(result["results"], [])
        self.assertIn("criteria", result)

    def test_candidate_limit_still_truncates_expensive_scanning_after_filtering(self) -> None:
        self._seed_search_criteria_fixture()
        self._insert_image_embedding(120, [0.0, 0.8, 0.6, 0.0])
        result = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(
                search_id="global_image_similarity_search",
                anchor_file_id=101,
                include_any_tags=("portrait", "black"),
                candidate_limit=1,
                limit=1,
            ),
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["scanned"], 1)
        self.assertEqual(result["returned"], 1)
        self.assertEqual(len(result["results"]), 1)

    def test_plain_legacy_search_preserves_behavior_without_new_options(self) -> None:
        self._seed_large_tag_pool()
        with mock.patch("library_manager.search_execution.DEFAULT_LARGE_SEARCH_THRESHOLD", 1):
            result = execute_search(
                ReadOnlySQLite(self.db_path),
                SearchExecutionOptions(
                    search_id="body_crop_candidate_search",
                    limit=10,
                ),
            )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["returned"], 6)
        self.assertEqual(result["scanned"], 6)
        self.assertFalse(result["database_written"])

    def test_tag_criteria_missing_storage_returns_documented_blocked_response(self) -> None:
        missing_tags_db_path = Path(self.tmp.name) / "missing_tags.sqlite"
        shutil.copy2(self.db_path, missing_tags_db_path)
        with closing(sqlite3.connect(missing_tags_db_path)) as conn:
            conn.execute("DROP TABLE image_tags")
            conn.commit()
        result = execute_search(
            ReadOnlySQLite(missing_tags_db_path),
            SearchExecutionOptions(
                search_id="global_image_similarity_search",
                anchor_file_id=101,
                limit=10,
                candidate_limit=10,
                include_any_tags=("portrait",),
            ),
        )
        self.assertIn(result["status"], {"blocked", "partially_available"})
        self.assertFalse(result["database_written"])
        self.assertTrue(any("image_tags" in reason for reason in result["blocked_reasons"]))

    def test_cli_json_export_writes_expected_manifest_fields(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
            ]
        )
        output_path = Path(self.tmp.name) / "reports" / "body_crop.json"
        with redirect_stdout(io.StringIO()):
            code = run_search_cli(
                [
                    "body_crop_candidate_search",
                    "--profile",
                    "fixture",
                    "--limit",
                    "10",
                    "--summary",
                    "--distinct-files",
                    "--exclude-truncated",
                    "--usable-for-embedding-only",
                    "--output",
                    str(output_path),
                    "--output-format",
                    "json",
                ]
            )
        self.assertEqual(code, 0)
        manifest = json.loads(output_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_type"], "library_manager_search_results")
        self.assertEqual(manifest["search_id"], "body_crop_candidate_search")
        self.assertEqual(manifest["status"], "ok")
        self.assertTrue(manifest["read_only"])
        self.assertFalse(manifest["database_written"])
        self.assertEqual(manifest["returned"], 1)
        self.assertEqual(manifest["scanned"], 1)
        self.assertIn("generated_at", manifest)
        self.assertTrue(manifest["parameters"]["distinct_files"])
        self.assertTrue(manifest["parameters"]["exclude_truncated"])
        self.assertTrue(manifest["parameters"]["usable_for_embedding_only"])
        self.assertEqual(manifest["results"][0]["metadata"]["region_type"], "pelvis_hips")
        self.assertEqual(manifest["results"][0]["metadata"]["crop_width"], 80)
        self.assertNotIn("review_export_name", manifest)
        self.assertNotIn("folder_annotation_proposal", manifest)
        for field in ANNOTATION_FIELDS:
            self.assertNotIn(field, manifest)

    def test_csv_export_writes_expected_columns(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
            ]
        )
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10))
        output_path = Path(self.tmp.name) / "reports" / "body_crop.csv"
        write_search_export(result, output_path, "csv", generated_at="2026-07-11T00:00:00Z")
        with output_path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            rows = list(reader)
        self.assertEqual(reader.fieldnames, list(CSV_COLUMNS))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["search_id"], "body_crop_candidate_search")
        self.assertEqual(rows[0]["file_id"], "101")
        self.assertEqual(rows[0]["region_id"], "1")
        self.assertEqual(rows[0]["region_type"], "pelvis_hips")
        self.assertEqual(rows[0]["bbox_x1"], "10.0")
        self.assertEqual(rows[0]["bbox_y1"], "20.0")
        self.assertEqual(rows[0]["bbox_x2"], "90.0")
        self.assertEqual(rows[0]["bbox_y2"], "180.0")
        self.assertEqual(rows[0]["crop_width"], "80")
        self.assertEqual(rows[0]["crop_height"], "160")
        self.assertEqual(rows[0]["region_truncated"], "0")
        self.assertEqual(rows[0]["usable_for_embedding"], "1")
        self.assertEqual(rows[0]["source_width"], "100")
        self.assertEqual(rows[0]["source_height"], "200")
        for field in ANNOTATION_FIELDS:
            self.assertNotIn(field, rows[0])

    def test_html_export_is_metadata_only_and_does_not_copy_images(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
            ]
        )
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10))
        output_dir = Path(self.tmp.name) / "html_report"
        output_path = output_dir / "body_crop.html"
        write_search_export(result, output_path, "html", generated_at="2026-07-11T00:00:00Z")
        html = output_path.read_text(encoding="utf-8").lower()
        self.assertIn("read-only metadata report", html)
        self.assertIn("pelvis_hips", html)
        self.assertIn("parameters", html)
        self.assertNotIn("export review json", html)
        self.assertNotIn("data-review-field", html)
        self.assertNotIn("data-annotation-field", html)
        self.assertNotIn("folder-annotation-proposal", html)
        self.assertNotIn("search-review-rows", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("data:image", html)
        self.assertNotIn("base64", html)
        self.assertEqual([path.name for path in output_dir.iterdir()], ["body_crop.html"])

    def test_cli_html_export_does_not_create_thumbnails_without_opt_in(self) -> None:
        image_path = self._create_test_image("source.jpg", size=(100, 80))
        self._point_file_to_image(101, image_path, width=100, height=80)
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 60, 40, 50, 20, 100, 80, 0, 1),
            ]
        )
        output_dir = Path(self.tmp.name) / "reports"
        output_path = output_dir / "body_crop.html"
        thumbnail_dir = output_dir / "thumbnails"
        with redirect_stdout(io.StringIO()):
            code = run_search_cli(
                [
                    "body_crop_candidate_search",
                    "--profile",
                    "fixture",
                    "--limit",
                    "10",
                    "--summary",
                    "--output",
                    str(output_path),
                    "--output-format",
                    "html",
                    "--thumbnail-dir",
                    str(thumbnail_dir),
                ]
            )
        self.assertEqual(code, 0)
        self.assertTrue(output_path.exists())
        self.assertFalse(thumbnail_dir.exists())
        html = output_path.read_text(encoding="utf-8").lower()
        self.assertNotIn("export review json", html)
        self.assertNotIn("data-review-field", html)
        self.assertNotIn("data-annotation-field", html)
        self.assertNotIn("folder-annotation-proposal", html)
        self.assertNotIn("search-review-rows", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("data:image", html)
        self.assertNotIn("base64", html)

    def test_cli_html_export_with_review_controls_is_browser_local_only(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
            ]
        )
        before = _count(self.db_path, "pose_derived_regions")
        output_dir = Path(self.tmp.name) / "reports"
        output_path = output_dir / "body_crop.html"
        with redirect_stdout(io.StringIO()):
            code = run_search_cli(
                [
                    "body_crop_candidate_search",
                    "--profile",
                    "fixture",
                    "--limit",
                    "10",
                    "--summary",
                    "--output",
                    str(output_path),
                    "--output-format",
                    "html",
                    "--include-review-controls",
                ]
            )
        after = _count(self.db_path, "pose_derived_regions")
        self.assertEqual(code, 0)
        self.assertEqual(before, after)
        html = output_path.read_text(encoding="utf-8")
        lower = html.lower()
        self.assertIn("export review json", lower)
        self.assertIn("export review csv", lower)
        self.assertIn("clear decisions", lower)
        self.assertIn("data-review-notes", lower)
        self.assertNotIn("data-annotation-field", lower)
        self.assertNotIn("folder-annotation-proposal", lower)
        for field in REVIEW_DECISION_FIELDS:
            self.assertIn(f"data-review-field='{field}'", html)
        headers = _result_headers(html)
        self.assertEqual(headers[0], "row_index")
        self.assertGreater(headers.index("review"), headers.index("source_height"))
        self.assertEqual(headers[-1], "review")
        context = _html_json_script(html, "search-review-context")
        self.assertEqual(context["review_export_name"], "body_crop_review_decisions")
        self.assertIn("browser-side review controls", lower)
        self.assertNotIn("<img", lower)
        self.assertNotIn("data:image", lower)
        self.assertNotIn("base64", lower)

    def test_review_export_js_contains_expected_logic_and_fields(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
            ]
        )
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10))
        output_path = Path(self.tmp.name) / "reports" / "body_crop.html"
        write_search_export(
            result,
            output_path,
            "html",
            generated_at="2026-07-11T00:00:00Z",
            include_review_controls=True,
            review_export_name="candidate_quality",
        )
        html = output_path.read_text(encoding="utf-8")
        self.assertIn("function exportReviewJson()", html)
        self.assertIn("function exportReviewCsv()", html)
        self.assertIn("function toCsv(rowsForExport)", html)
        self.assertIn("new Blob", html)
        self.assertIn("URL.createObjectURL", html)
        self.assertIn("JSON.stringify(reviewPayload()", html)
        context = _html_json_script(html, "search-review-context")
        self.assertEqual(context["manifest_type"], "library_manager_search_review_decisions")
        self.assertEqual(context["review_export_name"], "candidate_quality")
        fields = _html_json_script(html, "search-review-export-fields")
        expected_fields = {
            "search_id",
            "report_generated_at",
            "row_index",
            "file_id",
            "display_path",
            "root_id",
            "root_name",
            "relative_path",
            "path",
            "score",
            "similarity",
            "reason",
            "region_id",
            "region_type",
            "bbox_x1",
            "bbox_y1",
            "bbox_x2",
            "bbox_y2",
            "crop_width",
            "crop_height",
            "region_truncated",
            "usable_for_embedding",
            "source_width",
            "source_height",
            "selected_decisions",
            "notes",
        }
        self.assertTrue(expected_fields.issubset(set(fields)))
        self.assertEqual(fields, list(REVIEW_EXPORT_COLUMNS))
        for field in REVIEW_DECISION_FIELDS:
            self.assertIn(f"decision_{field}", fields)
        rows = _html_json_script(html, "search-review-rows")
        self.assertEqual(rows[0]["row_index"], 1)
        self.assertEqual(rows[0]["search_id"], "body_crop_candidate_search")
        self.assertEqual(rows[0]["report_generated_at"], "2026-07-11T00:00:00Z")
        self.assertEqual(rows[0]["file_id"], 101)
        self.assertEqual(rows[0]["region_id"], 1)
        self.assertEqual(rows[0]["region_type"], "pelvis_hips")
        self.assertEqual(rows[0]["bbox_x1"], 10.0)
        self.assertEqual(rows[0]["crop_width"], 80)
        self.assertFalse(rows[0]["decision_keep"])
        self.assertEqual(rows[0]["selected_decisions"], [])
        self.assertEqual(rows[0]["notes"], "")

    def test_cli_annotation_controls_require_review_controls(self) -> None:
        output_path = Path(self.tmp.name) / "reports" / "body_crop.html"
        with self.assertRaises(SystemExit) as raised, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            run_search_cli(
                [
                    "body_crop_candidate_search",
                    "--profile",
                    "fixture",
                    "--limit",
                    "10",
                    "--output",
                    str(output_path),
                    "--output-format",
                    "html",
                    "--include-annotation-controls",
                ]
            )
        self.assertNotEqual(raised.exception.code, 0)
        self.assertFalse(output_path.exists())

    def test_html_annotation_controls_render_rows_without_folder_panel(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
            ]
        )
        before = _count(self.db_path, "pose_derived_regions")
        output_path = Path(self.tmp.name) / "reports" / "body_crop_annotations.html"
        with redirect_stdout(io.StringIO()):
            code = run_search_cli(
                [
                    "body_crop_candidate_search",
                    "--profile",
                    "fixture",
                    "--limit",
                    "10",
                    "--summary",
                    "--output",
                    str(output_path),
                    "--output-format",
                    "html",
                    "--include-review-controls",
                    "--include-annotation-controls",
                ]
            )
        after = _count(self.db_path, "pose_derived_regions")
        self.assertEqual(code, 0)
        self.assertEqual(before, after)
        html = output_path.read_text(encoding="utf-8")
        lower = html.lower()
        self.assertNotIn("folder-annotation-proposal", lower)
        self.assertNotIn("data-folder-field", lower)
        for field in ANNOTATION_FIELDS:
            self.assertIn(f"data-annotation-field='{field}'", html)
        headers = _result_headers(html)
        self.assertEqual(headers[0], "row_index")
        self.assertGreater(headers.index("review"), headers.index("source_height"))
        self.assertGreater(headers.index("annotations"), headers.index("review"))
        self.assertEqual(headers[-2:], ["review", "annotations"])
        self.assertNotIn("<img", lower)
        self.assertNotIn("data:image", lower)
        self.assertNotIn("base64", lower)

    def test_annotation_export_schema_includes_row_fields_without_folder_ui(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
            ]
        )
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10))
        output_path = Path(self.tmp.name) / "reports" / "body_crop_annotations.html"
        write_search_export(
            result,
            output_path,
            "html",
            generated_at="2026-07-11T00:00:00Z",
            include_review_controls=True,
            include_annotation_controls=True,
            review_export_name="candidate_annotations",
        )
        html = output_path.read_text(encoding="utf-8")
        context = _html_json_script(html, "search-review-context")
        self.assertTrue(context["annotations_enabled"])
        fields = _html_json_script(html, "search-review-export-fields")
        self.assertEqual(fields, list(ANNOTATION_REVIEW_EXPORT_COLUMNS))
        for field in ANNOTATION_FIELDS:
            self.assertIn(field, fields)
        self.assertIn("row_kind", fields)
        self.assertIn("folder_annotation_proposal", html)
        self.assertNotIn("folderOnlyCsvRow", html)
        annotation_fields = _html_json_script(html, "search-review-annotation-fields")
        self.assertEqual(annotation_fields, list(ANNOTATION_FIELDS))
        rows = _html_json_script(html, "search-review-rows")
        self.assertFalse(rows[0]["nsfw"])
        self.assertEqual(rows[0]["suggest_tags"], "")
        self.assertEqual(rows[0]["identity_aliases"], "")
        self.assertEqual(rows[0]["race_ethnicity_tags"], "")
        self.assertEqual(rows[0]["row_kind"], "result_review")
        lower = html.lower()
        self.assertNotIn("folder-annotation-proposal", lower)
        self.assertNotIn("data-folder-field", lower)
        self.assertNotIn("data:image", lower)
        self.assertNotIn("base64", lower)

    def test_cli_html_export_with_thumbnails_uses_relative_bbox_links(self) -> None:
        image_path = self._create_test_image("source.jpg", size=(100, 80))
        self._point_file_to_image(101, image_path, width=100, height=80)
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 60, 40, 50, 20, 100, 80, 0, 1),
            ]
        )
        before = _count(self.db_path, "pose_derived_regions")
        output_dir = Path(self.tmp.name) / "reports"
        output_path = output_dir / "body_crop.html"
        thumbnail_dir = output_dir / "thumbnails"
        with redirect_stdout(io.StringIO()):
            code = run_search_cli(
                [
                    "body_crop_candidate_search",
                    "--profile",
                    "fixture",
                    "--limit",
                    "10",
                    "--summary",
                    "--output",
                    str(output_path),
                    "--output-format",
                    "html",
                    "--include-thumbnails",
                    "--thumbnail-dir",
                    str(thumbnail_dir),
                    "--thumbnail-size",
                    "64",
                ]
            )
        after = _count(self.db_path, "pose_derived_regions")
        self.assertEqual(code, 0)
        self.assertEqual(before, after)
        thumb_path = thumbnail_dir / "file_101_region_1_row_0001.jpg"
        self.assertTrue(thumb_path.exists())
        with Image.open(thumb_path) as thumb:
            self.assertEqual(thumb.size, (50, 20))
        html = output_path.read_text(encoding="utf-8")
        self.assertIn("src='thumbnails/file_101_region_1_row_0001.jpg'", html)
        self.assertIn("bbox", html)
        self.assertNotIn(str(image_path), html.split("src='", 1)[1].split("'", 1)[0])
        headers = _result_headers(html)
        self.assertEqual(headers[0], "thumbnail")
        lower = html.lower()
        self.assertNotIn("data:image", lower)
        self.assertNotIn("base64", lower)

    def test_html_thumbnail_invalid_bbox_falls_back_safely(self) -> None:
        image_path = self._create_test_image("source_invalid_bbox.jpg", size=(100, 80))
        self._point_file_to_image(101, image_path, width=100, height=80)
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 80, 20, 10, 40, 50, 20, 100, 80, 0, 1),
            ]
        )
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10))
        output_dir = Path(self.tmp.name) / "fallback_report"
        output_path = output_dir / "body_crop.html"
        thumbnail_dir = output_dir / "thumbnails"
        write_search_export(
            result,
            output_path,
            "html",
            generated_at="2026-07-11T00:00:00Z",
            thumbnail_options=SearchThumbnailOptions(thumbnail_dir=thumbnail_dir, size=64),
            location_resolver=self.location_resolver,
        )
        thumb_path = thumbnail_dir / "file_101_region_1_row_0001.jpg"
        self.assertTrue(thumb_path.exists())
        with Image.open(thumb_path) as thumb:
            self.assertEqual(thumb.size, (64, 51))
        html = output_path.read_text(encoding="utf-8")
        self.assertIn("Invalid bbox; used whole-image thumbnail.", html)
        self.assertIn("src='thumbnails/file_101_region_1_row_0001.jpg'", html)
        lower = html.lower()
        self.assertNotIn("data:image", lower)
        self.assertNotIn("base64", lower)

    def test_report_thumbnail_directory_is_gitignored(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        completed = subprocess.run(
            ["git", "check-ignore", "reports/thumbnails/example.jpg"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_export_does_not_write_to_database(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
            ]
        )
        before = _count(self.db_path, "pose_derived_regions")
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10))
        write_search_export(result, Path(self.tmp.name) / "reports" / "body_crop.json", "json")
        after = _count(self.db_path, "pose_derived_regions")
        self.assertEqual(before, after)
        self.assertFalse(result["database_written"])

    def test_export_path_handling_writes_only_explicit_path(self) -> None:
        self._create_pose_derived_regions(
            [
                (1, 101, "pelvis_hips", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
            ]
        )
        result = execute_search(ReadOnlySQLite(self.db_path), SearchExecutionOptions(search_id="body_crop_candidate_search", limit=10))
        source_root = Path(self.tmp.name) / "source_root"
        source_root.mkdir()
        image_path = source_root / "source.jpg"
        image_path.write_bytes(b"source image bytes")
        output_path = source_root / "explicit_report.json"
        write_search_export(result, output_path, "json", generated_at="2026-07-11T00:00:00Z")
        self.assertEqual(image_path.read_bytes(), b"source image bytes")
        self.assertEqual(sorted(path.name for path in source_root.iterdir()), ["explicit_report.json", "source.jpg"])

    def test_api_execute_can_return_exportable_manifest_payload(self) -> None:
        client = TestClient(create_app())
        response = client.get(
            "/search/execute/global_image_similarity_search?profile=fixture&anchor_file_id=101&candidate_limit=10&limit=2&export_manifest=true"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["manifest_type"], "library_manager_search_results")
        self.assertEqual(data["search_id"], "global_image_similarity_search")
        self.assertIn("generated_at", data)
        self.assertTrue(data["export_safety"]["metadata_only"])
        self.assertFalse(data["export_safety"]["images_copied"])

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
        self.assertTrue(any("Face/head regions" in reason for reason in result["blocked_reasons"]))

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
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["execution_state"], "deferred")
        self.assertTrue(any(error["code"] == "search_mode_not_executable" for error in result["validation_errors"]))
        self.assertTrue(any("Pose similarity" in reason for reason in result["blocked_reasons"]))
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

    def test_label_propagation_offset_uses_ranked_window(self) -> None:
        base = SearchExecutionOptions(
            search_id="label_propagation_queue",
            seed_tag="portrait",
            candidate_limit=2,
            limit=1,
            min_similarity=0.0,
        )
        first = execute_search(ReadOnlySQLite(self.db_path), base)
        second = execute_search(
            ReadOnlySQLite(self.db_path),
            SearchExecutionOptions(**{**base.__dict__, "offset": 1}),
        )
        self.assertEqual([row["file_id"] for row in first["results"]], [103])
        self.assertEqual([row["file_id"] for row in second["results"]], [104])
        self.assertEqual(second["scanned"], 2)
        self.assertEqual(second["returned"], 1)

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
        self.assertIn("read-only metadata report", html)
        self.assertNotIn("<img", html)

    def _create_pose_derived_regions(self, rows: list[tuple]) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pose_derived_regions (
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
            for row in rows:
                derived_region_id, file_id, region_type, confidence, x1, y1, x2, y2, crop_width, crop_height, source_width, source_height = row[:12]
                region_truncated = row[12] if len(row) > 12 else 0
                usable_for_embedding = row[13] if len(row) > 13 else 1
                conn.execute(
                    """
                    INSERT INTO pose_derived_regions (
                        derived_region_id, file_id, person_instance_id, candidate_id, region_type,
                        x1, y1, x2, y2, crop_width, crop_height, source_width, source_height,
                        anchor_confidence, region_visible, region_truncated, region_usable, usable_for_embedding
                    )
                    VALUES (?, ?, 1, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 1, ?)
                    """,
                    (
                        derived_region_id,
                        file_id,
                        region_type,
                        x1,
                        y1,
                        x2,
                        y2,
                        crop_width,
                        crop_height,
                        source_width,
                        source_height,
                        confidence,
                        region_truncated,
                        usable_for_embedding,
                    ),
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

    def _create_file_variant(
        self,
        source_file_id: int,
        new_file_id: int,
        *,
        root_name: str,
        relative_path: str,
        parent_folder: str,
        top_folder: str,
        filename: str,
        stem: str,
        path: str,
    ) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO files (
                    file_id, path, root_name, role, priority, phase, relative_path, parent_folder, top_folder,
                    filename, stem, extension, size_bytes, mtime_ns, width, height, image_pixels, ig_timestamp_ms,
                    first_seen, last_seen, last_changed, missing, needs_metadata, needs_face_embedding,
                    needs_image_embedding, needs_tag_normalization, read_error, face_status, face_count,
                    primary_face_score, primary_face_area_ratio, primary_face_center_score, extra_face_count, face_processed_at
                )
                SELECT
                    ?, ?, ?, role, priority, phase, ?, ?, ?,
                    ?, ?, extension, size_bytes, mtime_ns, width, height, image_pixels, ig_timestamp_ms,
                    first_seen, last_seen, last_changed, missing, needs_metadata, needs_face_embedding,
                    needs_image_embedding, needs_tag_normalization, read_error, face_status, face_count,
                    primary_face_score, primary_face_area_ratio, primary_face_center_score, extra_face_count, face_processed_at
                FROM files
                WHERE file_id = ?
                """,
                (
                    new_file_id,
                    path,
                    root_name,
                    relative_path,
                    parent_folder,
                    top_folder,
                    filename,
                    stem,
                    source_file_id,
                ),
            )
            conn.commit()

    def _insert_image_tags(self, rows: list[tuple[int, str, str, str, str, float, int]]) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executemany(
                """
                INSERT INTO image_tags (
                    file_id, tag, tag_norm, tag_type, source, confidence, is_manual
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()

    def _insert_image_embedding(self, file_id: int, values: list[float]) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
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
                (_blob(values), file_id),
            )
            conn.commit()

    def _seed_large_tag_pool(self, *, tag_specs: dict[int, tuple[str, ...]] | None = None) -> None:
        self._seed_search_criteria_fixture()
        self._create_file_variant(
            101,
            150,
            root_name="ig",
            relative_path="joialexandri\\img_150.jpg",
            parent_folder="joialexandri",
            top_folder="joialexandri",
            filename="img_150.jpg",
            stem="img_150",
            path="G:\\photo_data\\working_sets\\ig\\joialexandri\\img_150.jpg",
        )
        self._create_file_variant(
            103,
            151,
            root_name="ig",
            relative_path="othermodel\\portrait_151.jpg",
            parent_folder="othermodel",
            top_folder="othermodel",
            filename="portrait_151.jpg",
            stem="portrait_151",
            path="G:\\photo_data\\working_sets\\ig\\othermodel\\portrait_151.jpg",
        )
        self._create_file_variant(
            101,
            152,
            root_name="ig",
            relative_path="joialexandri\\img_152.jpg",
            parent_folder="joialexandri",
            top_folder="joialexandri",
            filename="img_152.jpg",
            stem="img_152",
            path="G:\\photo_data\\working_sets\\ig\\joialexandri\\img_152.jpg",
        )
        self._create_pose_derived_regions(
            [
                (4, 150, "upper_body", 0.91, 11, 21, 91, 181, 80, 160, 100, 200, 0, 1),
                (5, 151, "torso", 0.90, 12, 22, 92, 182, 80, 160, 100, 200, 0, 1),
                (6, 152, "full_person", 0.89, 13, 23, 93, 183, 80, 160, 100, 200, 0, 1),
            ]
        )
        if tag_specs:
            self._insert_image_tags(
                [
                    (file_id, tag, tag, "content", "folder", 0.4, 0)
                    for file_id, tags in sorted(tag_specs.items())
                    for tag in tags
                ]
            )

    def _seed_search_criteria_fixture(self) -> None:
        self._create_file_variant(
            103,
            120,
            root_name="decided",
            relative_path="othermodel\\portrait2.jpg",
            parent_folder="othermodel",
            top_folder="othermodel",
            filename="portrait2.jpg",
            stem="portrait2",
            path="G:\\photo_data\\working_sets\\decided\\othermodel\\portrait2.jpg",
        )
        self._create_pose_derived_regions(
            [
                (1, 101, "upper_body", 1.0, 10, 20, 90, 180, 80, 160, 100, 200, 0, 1),
                (2, 103, "torso", 0.95, 12, 22, 72, 142, 60, 120, 100, 200, 0, 1),
                (3, 120, "full_person", 0.92, 14, 24, 84, 184, 70, 160, 100, 200, 0, 1),
            ]
        )
        self._insert_image_tags(
            [
                (103, "portrait", "portrait", "content", "folder", 0.4, 0),
                (120, "black", "black", "content", "folder", 0.4, 0),
            ]
        )

    def _create_test_image(self, name: str, *, size: tuple[int, int]) -> Path:
        path = self.configured_roots["ig"] / "source_images" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        image = Image.new("RGB", size, color=(20, 80, 140))
        image.save(path, "JPEG")
        return path

    def _point_file_to_image(self, file_id: int, path: Path, *, width: int, height: int) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            root_name = str(
                conn.execute(
                    "SELECT root_name FROM files WHERE file_id = ?",
                    (file_id,),
                ).fetchone()[0]
            )
            relative_path = path.relative_to(self.configured_roots[root_name]).as_posix()
            conn.execute(
                """
                UPDATE files
                SET path = ?, relative_path = ?, width = ?, height = ?, missing = 0
                WHERE file_id = ?
                """,
                (str(path), relative_path, width, height, file_id),
            )
            conn.commit()


def _blob(values: list[float]) -> bytes:
    return struct.pack("<" + "f" * len(values), *values)


def _count(path: Path, table: str) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _body_crop_result_queries(db: ReadOnlySQLite) -> list[str]:
    return [
        entry.sql
        for entry in db.query_log
        if "select pr.*, f.path" in " ".join(entry.sql.lower().split())
    ]


def _html_json_script(html_text: str, script_id: str):
    marker = f"<script type='application/json' id='{script_id}'>"
    payload = html_text.split(marker, 1)[1].split("</script>", 1)[0]
    return json.loads(payload)


def _result_headers(html_text: str) -> list[str]:
    result_fragment = html_text.split("<h2>Results</h2>", 1)[1]
    parser = _HeaderParser()
    parser.feed(result_fragment)
    return parser.headers


class _HeaderParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.headers: list[str] = []
        self._in_th = False
        self._current: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "th":
            self._in_th = True
            self._current = []

    def handle_data(self, data: str) -> None:
        if self._in_th:
            self._current.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "th" and self._in_th:
            self.headers.append("".join(self._current).strip())
            self._in_th = False


if __name__ == "__main__":
    unittest.main()
