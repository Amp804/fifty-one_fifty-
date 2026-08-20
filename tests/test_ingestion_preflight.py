from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
import stat
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from library_manager.api.app import create_app
from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.ingestion_preflight import (
    IngestionPreflightDeadlineExceededError,
    IngestionPreflightRequest,
    IngestionPreflightService,
    _path_is_equal_or_beneath,
    _relative_path_beneath,
    infer_ingestion_preflight_format,
    render_markdown,
    write_ingestion_preflight_report,
)
from tools.preflight_ingestion import main as preflight_cli


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class IngestionPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.tmp.name)
        self.root = self.repo_root / "ingest_root"
        self.root.mkdir()
        (self.root / "nested").mkdir()
        self._write_bytes("nested/nested_keep.jpg", b"nested-image-bytes")
        self._write_bytes("keep.jpg", b"keep-image-bytes")
        self._write_bytes("changed.jpg", b"changed-image-bytes")
        self._write_bytes("duplicate.jpg", b"keep-image-bytes")
        self._write_bytes("new_only.jpg", b"brand-new-image-bytes")
        self._write_bytes("ambiguous.jpg", b"ambiguous-image-bytes")
        self._write_bytes("unicode_ñ.jpg", b"unicode-image-bytes")
        self._write_bytes("unsupported.txt", b"plain text")
        self._write_bytes("conflict.jpg", b"conflict-image-bytes")
        self.db_path = self.repo_root / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self.config_path = self.repo_root / "config.json"
        self.previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(self.config_path)
        self._seed_db()

    def tearDown(self) -> None:
        if self.previous_config is None:
            os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
        else:
            os.environ["LIBRARY_MANAGER_CONFIG"] = self.previous_config
        self.tmp.cleanup()

    def test_api_and_cli_parse_preflight_options(self) -> None:
        client = TestClient(create_app())
        response = client.post(
            "/ingestion/preflight?profile=fixture",
            json={
                "root_id": "ingest_root",
                "relative_path": "",
                "recursive": True,
                "source_type": "instagram",
                "source_reference": "fixture-batch-001",
                "compute_hashes": False,
                "max_files": 50,
                "large_scan_threshold": 50000,
                "allow_large_scan": False,
                "sample_limit": 3,
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertTrue(data["read_only"])
        self.assertFalse(data["database_written"])
        self.assertFalse(data["source_files_written"])
        self.assertEqual(data["root_id"], "ingest_root")
        self.assertEqual(data["source_type"], "instagram")
        self.assertEqual(data["source_reference"], "fixture-batch-001")

        output_path = self.repo_root / "reports" / "ingestion_preflight.json"
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = preflight_cli(
                [
                    "--profile",
                    "fixture",
                    "--root-id",
                    "ingest_root",
                    "--relative-path",
                    "",
                    "--source-type",
                    "instagram",
                    "--source-reference",
                    "fixture-batch-001",
                    "--sample-limit",
                    "3",
                    "--output",
                    str(output_path),
                    "--output-format",
                    "json",
                    "--summary",
                ]
            )
        self.assertEqual(code, 0)
        self.assertTrue(output_path.exists())
        summary = json.loads(stdout.getvalue())
        self.assertTrue(summary["read_only"])
        self.assertFalse(summary["database_written"])
        self.assertEqual(summary["root_id"], "ingest_root")
        self.assertTrue(summary["discovery_complete"])
        self.assertTrue(summary["filesystem_stability_proven"])
        self.assertEqual(summary["filesystem_issue_count"], 0)

    def test_deadline_stage_checks_cover_discovery_stat_database_and_hash_chunks(
        self,
    ) -> None:
        for stage, compute_hashes in (
            ("discovery_entry", False),
            ("filesystem_stat_iteration", False),
            ("preflight_path_database_batch", False),
            ("preflight_hash_chunk", True),
        ):
            with self.subTest(stage=stage):
                service = self._service()

                def deadline_hook(observed_stage: str) -> None:
                    if observed_stage == stage:
                        raise IngestionPreflightDeadlineExceededError(stage)

                with mock.patch.object(
                    service,
                    "_deadline_check_hook",
                    side_effect=deadline_hook,
                ), self.assertRaises(
                    IngestionPreflightDeadlineExceededError
                ) as failure:
                    service.preflight(
                        IngestionPreflightRequest(
                            profile="fixture",
                            root_id="ingest_root",
                            compute_hashes=compute_hashes,
                        ),
                        deadline=float("inf"),
                    )
                self.assertEqual(failure.exception.stage, stage)

    def test_directory_enumeration_checks_real_iterator_before_full_consumption(
        self,
    ) -> None:
        clock_state = {"value": 0.0}

        class AdvancingScandir:
            def __init__(self):
                self.consumed = 0
                self.remaining = 10
                self.closed = False

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.closed = True
                return False

            def __iter__(self):
                return self

            def __next__(self):
                if self.remaining == 0:
                    raise StopIteration
                self.remaining -= 1
                self.consumed += 1
                clock_state["value"] += 1.0
                return mock.Mock(
                    name=f"entry-{self.consumed}",
                    path=str(self_root / f"entry-{self.consumed}.jpg"),
                )

        self_root = self.root
        iterator = AdvancingScandir()
        service = IngestionPreflightService(
            ReadOnlySQLite(self.db_path),
            config=self._config(),
            clock=lambda: clock_state["value"],
        )
        with mock.patch(
            "library_manager.ingestion_preflight.os.scandir",
            return_value=iterator,
        ), self.assertRaises(
            IngestionPreflightDeadlineExceededError
        ) as failure:
            list(
                service._iter_discovered_files(
                    self.root,
                    recursive=True,
                    deadline=3.0,
                )
            )
        self.assertEqual(failure.exception.stage, "directory_enumeration")
        self.assertEqual(iterator.consumed, 3)
        self.assertEqual(iterator.remaining, 7)
        self.assertTrue(iterator.closed)

    def test_classifications_cover_unchanged_changed_new_and_requires_hash(self) -> None:
        result = self._service().preflight(
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=False, sample_limit=10)
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["unchanged_count"], 2)
        self.assertEqual(result["changed_count"], 1)
        self.assertEqual(result["proposed_new_count"], 3)
        self.assertEqual(result["requires_hash_count"], 1)
        self.assertFalse(result["would_exceed_threshold"])
        self.assertFalse(result["blocked_reasons"])
        classifications = result["classification_counts"]
        self.assertEqual(classifications["unchanged"], 2)
        self.assertEqual(classifications["changed_at_existing_path"], 1)
        self.assertEqual(classifications["new"], 3)
        self.assertEqual(classifications["requires_hash_for_classification"], 1)

    def test_exact_duplicate_detection_requires_hashing(self) -> None:
        result = self._service().preflight(
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=True, sample_limit=10)
        )
        self.assertEqual(result["status"], "ok")
        self.assertGreaterEqual(result["exact_duplicate_count"], 1)
        duplicate = self._sample_by_name(result, "duplicate.jpg")
        self.assertEqual(duplicate["classification"], "exact_duplicate_existing_file")
        self.assertTrue(duplicate["content_hash"])
        self.assertTrue(duplicate["matched_exact_file_ids"])

    def test_unsupported_extension_and_unicode_filenames_are_reported(self) -> None:
        result = self._service().preflight(
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=False, sample_limit=10)
        )
        unsupported = self._sample_by_name(result, "unsupported.txt")
        unicode_row = self._sample_by_name(result, "unicode_ñ.jpg")
        self.assertEqual(unsupported["classification"], "unsupported")
        self.assertEqual(unicode_row["classification"], "unchanged")
        self.assertEqual(unicode_row["relative_path"], "unicode_ñ.jpg")

    def test_large_scan_threshold_blocks_before_hashing(self) -> None:
        service = self._service()
        seen = {"count": 0}

        def iterator(*args, **kwargs):
            for index in range(20):
                seen["count"] += 1
                yield {
                    "path": str(self.root / f"threshold_{index}.jpg"),
                    "relative_path": None,
                    "filename": f"threshold_{index}.jpg",
                    "extension": ".jpg",
                    "size_bytes": 10,
                    "mtime_ns": 10_000 + index,
                    "supported": True,
                    "readable": True,
                    "classification": None,
                    "reason": "",
                    "hash_needed": False,
                    "hash_algorithm": None,
                    "content_hash": None,
                }

        with mock.patch.object(service, "_iter_discovered_files", side_effect=iterator), mock.patch.object(
            service, "_missing_rows", side_effect=AssertionError("missing rows should not be assessed")
        ), mock.patch.object(
            service,
            "_hash_candidate_rows",
            side_effect=AssertionError("hashing should not run"),
        ):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=True,
                    max_files=3,
                    large_scan_threshold=10,
                    sample_limit=10,
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(result["would_exceed_threshold"])
        self.assertFalse(result["would_run"])
        self.assertTrue(result["missing_assessment_complete"] is False)
        self.assertIsNone(result["missing_count"])
        self.assertEqual(result["missing_rows"], [])
        self.assertTrue(result["discovered_count_is_lower_bound"])
        self.assertEqual(result["discovered_count"], 11)
        self.assertEqual(result["retained_count"], 3)
        self.assertEqual(len(result["sample_rows"]), 3)
        self.assertEqual(seen["count"], 11)
        self.assertEqual(result["database_path_lookup_queries"], 0)
        self.assertEqual(result["database_name_size_lookup_queries"], 0)
        self.assertEqual(result["database_hash_lookup_queries"], 0)
        self.assertEqual(result["missing_file_queries"], 0)
        self.assertTrue(any("large_scan_threshold" in reason for reason in result["blocked_reasons"]))

    def test_threshold_zero_is_honored(self) -> None:
        result = self._service().preflight(
            IngestionPreflightRequest(
                profile="fixture",
                root_id="ingest_root",
                compute_hashes=False,
                large_scan_threshold=0,
                sample_limit=5,
            )
        )
        self.assertEqual(result["threshold"], 0)
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(result["would_exceed_threshold"])
        self.assertFalse(result["missing_assessment_complete"])
        self.assertIsNone(result["missing_count"])
        self.assertTrue(result["discovered_count_is_lower_bound"])
        self.assertEqual(result["discovered_count"], 1)
        self.assertEqual(result["database_path_lookup_queries"], 0)
        self.assertEqual(result["database_name_size_lookup_queries"], 0)
        self.assertEqual(result["database_hash_lookup_queries"], 0)
        self.assertEqual(result["missing_file_queries"], 0)

    def test_streaming_iterator_stops_at_threshold_plus_one_before_hashing(self) -> None:
        service = self._service()
        seen = {"count": 0}

        def iterator(*args, **kwargs):
            for index in range(1000):
                seen["count"] += 1
                yield {
                    "path": str(self.root / f"huge_{index}.jpg"),
                    "relative_path": None,
                    "filename": f"huge_{index}.jpg",
                    "extension": ".jpg",
                    "size_bytes": 10,
                    "mtime_ns": 10_000 + index,
                    "supported": True,
                    "readable": True,
                    "classification": None,
                    "reason": "",
                    "hash_needed": False,
                    "hash_algorithm": None,
                    "content_hash": None,
                }

        with mock.patch.object(service, "_iter_discovered_files", side_effect=iterator), mock.patch.object(
            service,
            "_hash_candidate_rows",
            side_effect=AssertionError("hashing should not run"),
        ):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=True,
                    large_scan_threshold=5,
                    sample_limit=5,
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["discovered_count"], 6)
        self.assertEqual(seen["count"], 6)
        self.assertFalse(result["would_run"])
        self.assertTrue(result["would_exceed_threshold"])
        self.assertFalse(result["missing_assessment_complete"])
        self.assertIsNone(result["missing_count"])
        self.assertTrue(result["discovered_count_is_lower_bound"])
        self.assertEqual(result["database_path_lookup_queries"], 0)
        self.assertEqual(result["database_name_size_lookup_queries"], 0)
        self.assertEqual(result["database_hash_lookup_queries"], 0)
        self.assertEqual(result["missing_file_queries"], 0)

    def test_batched_classification_matches_per_file_lookup_behavior(self) -> None:
        service = self._service()
        unicode_name = "unicode_" + chr(241) + ".jpg"
        rows = [
            self._discovered_entry("keep.jpg"),
            self._discovered_entry("changed.jpg"),
            self._discovered_entry("duplicate.jpg"),
            self._discovered_entry("new_only.jpg"),
            self._discovered_entry("conflict.jpg"),
            self._discovered_entry("unsupported.txt"),
            self._discovered_entry(unicode_name),
            self._discovered_entry("nested/nested_keep.jpg"),
        ]
        slow_service = self._service()

        def iterator(*args, **kwargs):
            for row in rows:
                yield dict(row)

        def slow_path_lookup(root_name, incoming_rows, **_kwargs):
            matches: dict[int, list[dict]] = {}
            count = 0
            for row in incoming_rows:
                count += 1
                matches[int(row["scan_index"])] = slow_service._lookup_existing_rows(root_name, row["relative_path"])
            return matches, count

        def slow_name_size_lookup(root_name, incoming_rows, **_kwargs):
            matches: dict[int, list[dict]] = {}
            count = 0
            for row in incoming_rows:
                count += 1
                matches[int(row["scan_index"])] = slow_service._lookup_existing_name_size_matches(
                    root_name,
                    row["filename"],
                    row["size_bytes"],
                )
            return matches, count

        def slow_hash_lookup(root_name, hash_algorithm, content_hashes, **_kwargs):
            return slow_service._lookup_hash_matches(root_name, hash_algorithm, content_hashes), 1 if content_hashes else 0

        with mock.patch.object(service, "_iter_discovered_files", side_effect=iterator), mock.patch.object(
            slow_service, "_iter_discovered_files", side_effect=iterator
        ), mock.patch.object(
            slow_service, "_lookup_existing_rows_batch", side_effect=slow_path_lookup
        ), mock.patch.object(slow_service, "_lookup_existing_name_size_matches_batch", side_effect=slow_name_size_lookup), mock.patch.object(
            slow_service, "_lookup_hash_matches_batch", side_effect=slow_hash_lookup
        ):
            batch_result = service.preflight(
                IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=True, sample_limit=50)
            )
            slow_result = slow_service.preflight(
                IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=True, sample_limit=50)
            )

        self.assertEqual(batch_result["classification_counts"], slow_result["classification_counts"])
        self.assertEqual(batch_result["proposed_new_count"], slow_result["proposed_new_count"])
        self.assertEqual(batch_result["unchanged_count"], slow_result["unchanged_count"])
        self.assertEqual(batch_result["changed_count"], slow_result["changed_count"])
        self.assertEqual(batch_result["exact_duplicate_count"], slow_result["exact_duplicate_count"])
        self.assertEqual(batch_result["missing_count"], slow_result["missing_count"])
        self.assertEqual(
            [
                (row["relative_path"], row["classification"], row.get("existing_file_id"), row.get("matched_exact_file_ids", []))
                for row in batch_result["sample_rows"]
            ],
            [
                (row["relative_path"], row["classification"], row.get("existing_file_id"), row.get("matched_exact_file_ids", []))
                for row in slow_result["sample_rows"]
            ],
        )

    def test_query_counts_scale_by_chunk_count(self) -> None:
        for size, expected_path_queries in [(32, 1), (1000, 4), (10000, 34)]:
            with self.subTest(size=size):
                service = self._service()

                def iterator(*args, **kwargs):
                    for index in range(size):
                        yield self._discovered_entry(f"batch_{index}.jpg", mtime_ns=70_000 + index)

                query_log_start = len(service.db.query_log)
                with mock.patch.object(service, "_iter_discovered_files", side_effect=iterator), mock.patch.object(
                    service.db, "fetch_all", wraps=service.db.fetch_all
                ) as fetch_all:
                    batched = service.preflight(
                        IngestionPreflightRequest(
                            profile="fixture",
                            root_id="ingest_root",
                            compute_hashes=False,
                            allow_large_scan=True,
                            max_files=10_000,
                            large_scan_threshold=size + 1000,
                            sample_limit=1,
                        )
                    )
                sql_log = [str(call.args[0]).lower() for call in fetch_all.call_args_list]
                path_queries = [
                    sql
                    for sql in sql_log
                    if "from files" in sql and "relative_path in (" in sql and "join incoming" not in sql and "with incoming" not in sql
                ]
                name_size_queries = [
                    sql
                    for sql in sql_log
                    if "from files" in sql and "(lower(f.filename), f.size_bytes) in (values" in sql
                ]
                self.assertEqual(batched["database_path_lookup_queries"], expected_path_queries)
                self.assertEqual(batched["database_name_size_lookup_queries"], expected_path_queries)
                self.assertEqual(batched["database_hash_lookup_queries"], 0)
                self.assertEqual(batched["hash_algorithm_lookup_queries"], 1)
                self.assertEqual(batched["missing_file_queries"], 1)
                self.assertEqual(len(path_queries), expected_path_queries)
                self.assertEqual(len(name_size_queries), expected_path_queries)
                self.assertEqual(batched["total_preflight_queries"], len(service.db.query_log) - query_log_start)
                self.assertEqual(batched["discovered_count"], size)
                self.assertTrue(batched["missing_assessment_complete"])
                for key in [
                    "filesystem_discovery",
                    "database_path_lookup",
                    "database_name_size_lookup",
                    "file_hashing",
                    "database_hash_lookup",
                    "missing_file_assessment",
                ]:
                    self.assertIn(key, batched["timing_ms"])
                self.assertEqual(batched["query_phase_breakdown"]["path_lookup"], expected_path_queries)
                self.assertEqual(batched["query_phase_breakdown"]["name_size_lookup"], expected_path_queries)
                self.assertEqual(batched["query_phase_breakdown"]["hash_algorithm_lookup"], 1)
                self.assertEqual(batched["query_phase_breakdown"]["hash_lookup"], 0)
                self.assertEqual(batched["query_phase_breakdown"]["missing_file"], 1)
                self.assertFalse(any("join incoming" in sql for sql in path_queries))
                self.assertFalse(any("with incoming" in sql for sql in path_queries))
                self.assertTrue(any("relative_path in (" in sql for sql in path_queries))
                self.assertTrue(any("(lower(f.filename), f.size_bytes) in (values" in sql for sql in name_size_queries))

    def test_mixed_separator_scope_normalizes_scope_and_keeps_matches(self) -> None:
        expected_scope = str(Path("nested"))
        expected_relative_path = str(Path("nested") / "nested_keep.jpg")
        result = self._service().preflight(
            IngestionPreflightRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                compute_hashes=False,
                sample_limit=5,
            )
        )
        self.assertEqual(result["normalized_relative_scope"], expected_scope)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["proposed_new_count"], 1)
        self.assertTrue(any(row["relative_path"] == expected_relative_path for row in result["sample_rows"]))

    def test_missing_assessment_treats_wildcards_and_escape_character_literally(self) -> None:
        cases = [
            ("120901_", ["120901A", "1209011"]),
            ("sale%set", ["saleXset", "saleZZset"]),
            ("bang!scope", ["bangXscope"]),
            ("unicode_é", ["unicodeAé"]),
        ]
        with closing(sqlite3.connect(self.db_path)) as conn:
            file_id = 9600
            for scope, siblings in cases:
                (self.root / scope).mkdir()
                rows = [(scope, self.root / scope), (f"{scope}\\missing.jpg", self.root / scope / "missing.jpg")]
                rows.extend((f"{sibling}\\outside.jpg", self.root / sibling / "outside.jpg") for sibling in siblings)
                for relative_path, path in rows:
                    self._insert_file(
                        conn,
                        file_id=file_id,
                        path=path,
                        relative_path=relative_path,
                        size_bytes=1,
                        mtime_ns=1,
                        image_pixels=1,
                        missing=True,
                        filename=path.name,
                    )
                    file_id += 1
            conn.commit()

        for scope, siblings in cases:
            with self.subTest(scope=scope):
                service = self._service()
                result = service.preflight(
                    IngestionPreflightRequest(
                        profile="fixture",
                        root_id="ingest_root",
                        relative_path=scope,
                        recursive=True,
                        compute_hashes=False,
                        sample_limit=10,
                    )
                )
                missing_paths = {row["relative_path"] for row in result["missing_rows"]}
                self.assertEqual(missing_paths, {scope, f"{scope}\\missing.jpg"})
                self.assertEqual(result["missing_count"], 2)
                self.assertFalse(any(any(path.startswith(sibling) for sibling in siblings) for path in missing_paths))
                scope_queries = [entry.sql.lower() for entry in service.db.query_log if "from files" in entry.sql.lower() and "like" in entry.sql.lower()]
                self.assertTrue(scope_queries)
                self.assertTrue(all("escape '!'" in sql for sql in scope_queries))

    def test_timing_and_query_fields_exist_for_complete_scan(self) -> None:
        result = self._service().preflight(
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=False, sample_limit=5)
        )
        for key in [
            "filesystem_discovery",
            "database_path_lookup",
            "database_name_size_lookup",
            "file_hashing",
            "database_hash_lookup",
            "missing_file_assessment",
            "scan",
            "hash",
        ]:
            self.assertIn(key, result["timing_ms"])
        for key in [
            "database_path_lookup_queries",
            "database_name_size_lookup_queries",
            "database_hash_lookup_queries",
            "hash_algorithm_lookup_queries",
            "missing_file_queries",
            "total_preflight_queries",
            "asset_hashes_available",
            "query_phase_breakdown",
        ]:
            self.assertIn(key, result)
        self.assertTrue(result["asset_hashes_available"])
        self.assertEqual(result["query_phase_breakdown"]["path_lookup"], result["database_path_lookup_queries"])

    def test_hash_match_queries_are_bounded_in_batches(self) -> None:
        service = self._service()
        content_hashes = [f"{index:064x}" for index in range(900)]
        with mock.patch.object(service.db, "fetch_all", wraps=service.db.fetch_all) as fetch_all:
            service._lookup_hash_matches_batch("ingest_root", "sha256", content_hashes)
        batch_queries = [call for call in fetch_all.call_args_list if "content_hash in (" in str(call.args[0]).lower()]
        self.assertEqual(len(batch_queries), 3)
        for call in batch_queries:
            sql = str(call.args[0]).lower()
            self.assertLessEqual(sql.count("?"), 402)

    def test_directory_reparse_point_is_skipped_conservatively_where_testable(self) -> None:
        if os.name != "nt" or not hasattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"):
            self.skipTest("Windows reparse-point attributes are not available")

        class FakeStat:
            st_file_attributes = stat.FILE_ATTRIBUTE_REPARSE_POINT

        class FakeEntry:
            def __init__(self, name: str, path: Path):
                self.name = name
                self.path = str(path)

            def is_dir(self, follow_symlinks: bool = False) -> bool:
                return True

            def is_file(self, follow_symlinks: bool = False) -> bool:
                return False

            def is_symlink(self) -> bool:
                return False

            def stat(self, follow_symlinks: bool = False):
                return FakeStat()

        class FakeScandir:
            def __init__(self, entries: list[FakeEntry]):
                self.entries = entries

            def __iter__(self):
                return iter(self.entries)

            def __enter__(self):
                return self.entries

            def __exit__(self, exc_type, exc, tb):
                return False

        escape_dir = self.root / "junction"

        def fake_scandir(path):
            if Path(path).resolve(strict=False) == self.root.resolve(strict=False):
                return FakeScandir([FakeEntry("junction", escape_dir)])
            return FakeScandir([])

        with mock.patch("library_manager.ingestion_preflight.os.scandir", side_effect=fake_scandir):
            result = self._service().preflight(
                IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=False)
            )
        self.assertEqual(result["status"], "partially_available")
        self.assertEqual(result["conflict_count"], 1)
        self.assertFalse(result["discovery_complete"])
        self.assertFalse(result["filesystem_stability_proven"])
        self.assertFalse(result["missing_assessment_complete"])
        self.assertTrue(result["discovered_count_is_lower_bound"])
        self.assertTrue(any("reparse point" in row["reason"].lower() for row in result["sample_rows"]))

    def test_configured_root_reparse_is_blocked_before_discovery_or_hashing(self) -> None:
        target = self.repo_root / "configured_root_target"
        self.root.rename(target)
        try:
            self._create_directory_link(self.root, target)
            service = self._service()
            with mock.patch.object(
                service,
                "_iter_discovered_files",
                side_effect=AssertionError("unsafe configured root reached discovery"),
            ), mock.patch.object(
                service,
                "_hash_candidate_rows",
                side_effect=AssertionError("unsafe configured root reached hashing"),
            ):
                result = service.preflight(
                    IngestionPreflightRequest(
                        profile="fixture",
                        root_id="ingest_root",
                        compute_hashes=True,
                    )
                )
        finally:
            if self.root.exists() or self.root.is_symlink():
                self._remove_directory_link(self.root)
            target.rename(self.root)

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["discovered_count"], 0)
        self.assertFalse(result["discovery_complete"])
        self.assertFalse(result["filesystem_stability_proven"])
        self.assertTrue(any("reparse point" in reason.lower() for reason in result["blocked_reasons"]))

    def test_real_directory_reparse_escape_is_partial_and_never_scanned(self) -> None:
        outside = self.repo_root / "outside"
        outside.mkdir()
        (outside / "escaped.jpg").write_bytes(b"must-not-be-ingested")
        escape = self.root / "escape"
        try:
            self._create_directory_link(escape, outside)
            result = self._service().preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=True,
                    sample_limit=50,
                )
            )
        finally:
            if escape.exists() or escape.is_symlink():
                self._remove_directory_link(escape)

        self.assertEqual(result["status"], "partially_available")
        self.assertFalse(result["discovery_complete"])
        self.assertFalse(result["filesystem_stability_proven"])
        self.assertFalse(result["missing_assessment_complete"])
        self.assertTrue(result["discovered_count_is_lower_bound"])
        self.assertFalse(any(row["filename"] == "escaped.jpg" for row in result["sample_rows"]))
        escape_row = self._sample_by_name(result, "escape")
        self.assertEqual(escape_row["classification"], "path_conflict")

    def test_queued_directory_replacement_is_rejected_before_descent(self) -> None:
        service = self._service()
        nested = self.root / "nested"
        moved = self.root / "nested_original"
        replaced = False

        def replace_before_descent(path: Path) -> None:
            nonlocal replaced
            if self._same_path(path, nested) and not replaced:
                replaced = True
                nested.rename(moved)
                nested.mkdir()
                (nested / "intruder.jpg").write_bytes(b"replacement-directory-content")

        with mock.patch.object(service, "_before_directory_open", side_effect=replace_before_descent):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=False,
                    sample_limit=50,
                )
            )

        self.assertTrue(replaced)
        self.assertEqual(result["status"], "partially_available")
        self.assertFalse(result["discovery_complete"])
        self.assertFalse(result["filesystem_stability_proven"])
        self.assertFalse(result["missing_assessment_complete"])
        self.assertFalse(any(row["filename"] == "intruder.jpg" for row in result["sample_rows"]))
        issue = self._sample_by_name(result, "nested")
        self.assertEqual(issue["classification"], "path_conflict")
        self.assertIn("identity changed", issue["reason"].lower())

    def test_file_replacement_before_retention_is_rejected(self) -> None:
        service = self._service()
        candidate = self.root / "new_only.jpg"
        moved = self.root / "new_only.original"
        replaced = False

        def replace_before_retention(path: Path) -> None:
            nonlocal replaced
            if self._same_path(path, candidate) and not replaced:
                replaced = True
                candidate.rename(moved)
                candidate.write_bytes(b"replacement-file-content")

        with mock.patch.object(service, "_before_file_retention", side_effect=replace_before_retention):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=False,
                    sample_limit=50,
                )
            )

        self.assertTrue(replaced)
        self.assertEqual(result["status"], "partially_available")
        self.assertFalse(result["filesystem_stability_proven"])
        row = self._sample_by_name(result, "new_only.jpg")
        self.assertEqual(row["classification"], "path_conflict")
        self.assertFalse(row["supported"])
        self.assertIsNone(row["content_hash"])

    def test_parent_replacement_before_retention_is_rejected(self) -> None:
        service = self._service()
        nested = self.root / "nested"
        candidate = nested / "nested_keep.jpg"
        moved = self.root / "nested_original"
        replaced = False

        def replace_parent_before_retention(path: Path) -> None:
            nonlocal replaced
            if self._same_path(path, candidate) and not replaced:
                replaced = True
                nested.rename(moved)
                nested.mkdir()
                candidate.write_bytes(b"replacement-parent-content")

        with mock.patch.object(
            service,
            "_before_file_retention",
            side_effect=replace_parent_before_retention,
        ):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=False,
                    sample_limit=50,
                )
            )

        self.assertTrue(replaced)
        self.assertEqual(result["status"], "partially_available")
        self.assertFalse(result["discovery_complete"])
        row = self._sample_by_name(result, "nested_keep.jpg")
        self.assertEqual(row["classification"], "path_conflict")
        self.assertIsNone(row["content_hash"])

    def test_file_replacement_before_hashing_is_rejected_without_accepting_hash(self) -> None:
        service = self._service()
        candidate = self.root / "duplicate.jpg"
        moved = self.root / "duplicate.original"
        replaced = False

        def replace_before_hash(path: Path) -> None:
            nonlocal replaced
            if self._same_path(path, candidate) and not replaced:
                replaced = True
                candidate.rename(moved)
                candidate.write_bytes(b"replacement-hash-content")

        with mock.patch.object(service, "_before_file_hash", side_effect=replace_before_hash):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=True,
                    sample_limit=50,
                )
            )

        self.assertTrue(replaced)
        self.assertEqual(result["status"], "partially_available")
        self.assertFalse(result["discovery_complete"])
        self.assertFalse(result["filesystem_stability_proven"])
        row = self._sample_by_name(result, "duplicate.jpg")
        self.assertEqual(row["classification"], "path_conflict")
        self.assertIsNone(row["content_hash"])

    def test_parent_replacement_before_hashing_is_rejected_without_accepting_hash(self) -> None:
        service = self._service()
        nested = self.root / "nested"
        candidate = nested / "nested_keep.jpg"
        moved = self.root / "nested_original"
        outside = self.repo_root / "outside_hash_target"
        outside.mkdir()
        (outside / "nested_keep.jpg").write_bytes(b"escaped-parent-hash-content")
        replaced = False

        def replace_parent_before_hash(path: Path) -> None:
            nonlocal replaced
            if self._same_path(path, candidate) and not replaced:
                replaced = True
                nested.rename(moved)
                self._create_directory_link(nested, outside)

        try:
            with mock.patch.object(service, "_before_file_hash", side_effect=replace_parent_before_hash):
                result = service.preflight(
                    IngestionPreflightRequest(
                        profile="fixture",
                        root_id="ingest_root",
                        compute_hashes=True,
                        sample_limit=50,
                    )
                )
        finally:
            if nested.exists() or nested.is_symlink():
                self._remove_directory_link(nested)

        self.assertTrue((outside / "nested_keep.jpg").exists())
        self.assertTrue(replaced)
        self.assertEqual(result["status"], "partially_available")
        self.assertFalse(result["discovery_complete"])
        row = self._sample_by_name(result, "nested_keep.jpg")
        self.assertEqual(row["classification"], "path_conflict")
        self.assertIsNone(row["content_hash"])

    def test_max_files_and_threshold_have_distinct_behavior(self) -> None:
        service = self._service()

        def iterator(*args, **kwargs):
            for index in range(20):
                yield {
                    "path": str(self.root / f"cap_{index}.jpg"),
                    "relative_path": None,
                    "filename": f"cap_{index}.jpg",
                    "extension": ".jpg",
                    "size_bytes": 10,
                    "mtime_ns": 20_000 + index,
                    "supported": True,
                    "readable": True,
                    "classification": None,
                    "reason": "",
                    "hash_needed": False,
                    "hash_algorithm": None,
                    "content_hash": None,
                }

        with mock.patch.object(service, "_iter_discovered_files", side_effect=iterator):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=False,
                    max_files=3,
                    large_scan_threshold=100,
                    allow_large_scan=True,
                    sample_limit=5,
                )
            )
        self.assertEqual(result["status"], "partially_available")
        self.assertTrue(result["scan_capped"])
        self.assertFalse(result["would_exceed_threshold"])
        self.assertEqual(result["retained_count"], 3)
        self.assertEqual(result["discovered_count"], 20)
        self.assertEqual(len(result["sample_rows"]), 3)
        self.assertFalse(result["missing_assessment_complete"])
        self.assertIsNone(result["missing_count"])
        self.assertEqual(result["missing_rows"], [])
        self.assertFalse(result["discovered_count_is_lower_bound"])

    def test_capped_scan_reports_partial_counts(self) -> None:
        service = self._service()

        def iterator(*args, **kwargs):
            for index in range(8):
                yield {
                    "path": str(self.root / f"partial_{index}.jpg"),
                    "relative_path": None,
                    "filename": f"partial_{index}.jpg",
                    "extension": ".jpg",
                    "size_bytes": 10,
                    "mtime_ns": 30_000 + index,
                    "supported": True,
                    "readable": True,
                    "classification": None,
                    "reason": "",
                    "hash_needed": False,
                    "hash_algorithm": None,
                    "content_hash": None,
                }

        with mock.patch.object(service, "_iter_discovered_files", side_effect=iterator):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=False,
                    max_files=2,
                    large_scan_threshold=100,
                    allow_large_scan=True,
                )
            )
        self.assertEqual(result["status"], "partially_available")
        self.assertTrue(result["scan_capped"])
        self.assertEqual(result["retained_count"], 2)
        self.assertEqual(result["discovered_count"], 8)
        self.assertTrue(any("processing cap" in warning for warning in result["warnings"]))
        self.assertFalse(result["missing_assessment_complete"])
        self.assertIsNone(result["missing_count"])
        self.assertEqual(result["missing_rows"], [])
        self.assertFalse(result["discovered_count_is_lower_bound"])

    def test_complete_small_scans_report_genuinely_missing_files(self) -> None:
        result = self._service().preflight(
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=False, sample_limit=10)
        )
        self.assertTrue(result["missing_assessment_complete"])
        self.assertIsInstance(result["missing_count"], int)
        self.assertGreaterEqual(result["missing_count"], 1)
        self.assertTrue(any(row["relative_path"] == "missing.jpg" for row in result["missing_rows"]))
        self.assertFalse(result["discovered_count_is_lower_bound"])

    def test_threshold_blocked_scans_do_not_execute_missing_query(self) -> None:
        service = self._service()

        def iterator(*args, **kwargs):
            for index in range(5):
                yield {
                    "path": str(self.root / f"blocked_{index}.jpg"),
                    "relative_path": None,
                    "filename": f"blocked_{index}.jpg",
                    "extension": ".jpg",
                    "size_bytes": 10,
                    "mtime_ns": 40_000 + index,
                    "supported": True,
                    "readable": True,
                    "classification": None,
                    "reason": "",
                    "hash_needed": False,
                    "hash_algorithm": None,
                    "content_hash": None,
                }

        with mock.patch.object(service, "_iter_discovered_files", side_effect=iterator), mock.patch.object(
            service, "_missing_rows", side_effect=AssertionError("missing rows should not be queried")
        ):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=False,
                    large_scan_threshold=1,
                    sample_limit=5,
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["missing_assessment_complete"])
        self.assertIsNone(result["missing_count"])
        self.assertEqual(result["missing_rows"], [])

    def test_discovery_cap_marks_missing_assessment_incomplete(self) -> None:
        service = self._service()

        def iterator(*args, **kwargs):
            for index in range(10):
                yield {
                    "path": str(self.root / f"cap_{index}.jpg"),
                    "relative_path": None,
                    "filename": f"cap_{index}.jpg",
                    "extension": ".jpg",
                    "size_bytes": 10,
                    "mtime_ns": 50_000 + index,
                    "supported": True,
                    "readable": True,
                    "classification": None,
                    "reason": "",
                    "hash_needed": False,
                    "hash_algorithm": None,
                    "content_hash": None,
                }

        with mock.patch.object(service, "_iter_discovered_files", side_effect=iterator), mock.patch(
            "library_manager.ingestion_preflight.MAX_DISCOVERY_COUNT", 3
        ), mock.patch.object(service, "_missing_rows", side_effect=AssertionError("missing rows should not be queried")):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=False,
                    allow_large_scan=True,
                )
            )
        self.assertEqual(result["status"], "partially_available")
        self.assertFalse(result["missing_assessment_complete"])
        self.assertIsNone(result["missing_count"])
        self.assertEqual(result["missing_rows"], [])
        self.assertTrue(result["discovered_count_is_lower_bound"])
        self.assertIsNone(result["would_exceed_threshold"])

    def test_lower_bound_counts_and_threshold_unknown_state_are_serialized(self) -> None:
        service = self._service()

        def iterator(*args, **kwargs):
            for index in range(10):
                yield {
                    "path": str(self.root / f"unknown_{index}.jpg"),
                    "relative_path": None,
                    "filename": f"unknown_{index}.jpg",
                    "extension": ".jpg",
                    "size_bytes": 10,
                    "mtime_ns": 60_000 + index,
                    "supported": True,
                    "readable": True,
                    "classification": None,
                    "reason": "",
                    "hash_needed": False,
                    "hash_algorithm": None,
                    "content_hash": None,
                }

        with mock.patch.object(service, "_iter_discovered_files", side_effect=iterator), mock.patch(
            "library_manager.ingestion_preflight.MAX_DISCOVERY_COUNT", 3
        ):
            result = service.preflight(
                IngestionPreflightRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=False,
                    allow_large_scan=True,
                )
            )
        self.assertTrue(result["discovered_count_is_lower_bound"])
        self.assertFalse(result["missing_assessment_complete"])
        self.assertIsNone(result["missing_count"])
        self.assertIsNone(result["would_exceed_threshold"])

    def test_small_subfolder_uses_scope_limited_queries(self) -> None:
        service = self._service()
        result = service.preflight(
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", relative_path="nested", compute_hashes=False)
        )
        self.assertEqual(result["resolved_root_name"], "ingest_root")
        sql_log = [entry.sql.lower() for entry in service.db.query_log]
        self.assertTrue(any("relative_path" in sql and "root_name = ?" in sql for sql in sql_log if "from files" in sql))
        self.assertFalse(any("select ah.file_id, ah.hash_algorithm, ah.content_hash, ah.status" in sql for sql in sql_log))
        self.assertFalse(any("order by ah.file_id, ah.hash_id" in sql for sql in sql_log))
        self.assertFalse(
            any(
                "select file_id, root_name, relative_path, parent_folder, filename, extension" in sql
                and "from files" in sql
                and "where root_name = ?" in sql
                and "and (" not in sql
                and "order by file_id" in sql
                for sql in sql_log
            )
        )

    def test_requested_root_id_alias_uses_canonical_root_name(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp.name) / "alias.sqlite"
            shutil.copy2(self.db_path, db_path)
            config_path = Path(tmp.name) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "database": {"production_path": str(db_path), "fixture_path": str(db_path)},
                        "paths": {"reports_dir": str(Path(tmp.name) / "reports")},
                        "library_roots": [
                            {
                                "root_id": "ingest_alias",
                                "name": "Ingestion Display",
                                "database_root_name": "ingest_root",
                                "path": str(self.root),
                                "role": "library",
                                "enabled": True,
                                "order": 0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            previous = os.environ.get("LIBRARY_MANAGER_CONFIG")
            os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
            try:
                service = IngestionPreflightService(
                    ReadOnlySQLite(db_path),
                    config=self._config_with_root("ingest_alias", "Ingestion Display"),
                )
                result = service.preflight(
                    IngestionPreflightRequest(profile="fixture", root_id="ingest_alias", compute_hashes=False)
                )
            finally:
                if previous is None:
                    os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
                else:
                    os.environ["LIBRARY_MANAGER_CONFIG"] = previous
            self.assertEqual(result["requested_root_id"], "ingest_alias")
            self.assertEqual(result["logical_root_id"], "ingest_alias")
            self.assertEqual(result["resolved_root_name"], "ingest_root")
            self.assertEqual(result["root_name"], "ingest_root")
            self.assertGreater(result["discovered_count"], 0)
        finally:
            tmp.cleanup()

    def test_allow_large_scan_permits_threshold_block(self) -> None:
        result = self._service().preflight(
            IngestionPreflightRequest(
                profile="fixture",
                root_id="ingest_root",
                compute_hashes=True,
                large_scan_threshold=1,
                allow_large_scan=True,
                sample_limit=10,
            )
        )
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["would_exceed_threshold"])
        self.assertTrue(result["would_run"])
        self.assertGreater(result["exact_duplicate_count"], 0)

    @unittest.skipUnless(os.name == "nt", "Windows short-path aliases are Windows-specific")
    def test_windows_short_root_alias_preserves_containment_relative_paths_and_hashing(self) -> None:
        short_root = self._windows_short_path(self.root)
        if os.path.normcase(str(short_root)) == os.path.normcase(str(self.root)):
            self.skipTest("An alternate Windows short-path alias is unavailable")

        service = IngestionPreflightService(
            ReadOnlySQLite(self.db_path),
            config=self._config_with_root(
                "ingest_root",
                "ingest_root",
                root_path=short_root,
            ),
        )
        result = service.preflight(
            IngestionPreflightRequest(
                profile="fixture",
                root_id="ingest_root",
                compute_hashes=True,
                sample_limit=50,
            )
        )

        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["discovery_complete"])
        self.assertTrue(result["filesystem_stability_proven"])
        self.assertEqual(result["filesystem_issue_count"], 0)
        self.assertEqual(
            self._sample_by_name(result, "nested_keep.jpg")["relative_path"],
            "nested\\nested_keep.jpg",
        )
        self.assertEqual(
            self._sample_by_name(result, "duplicate.jpg")["classification"],
            "exact_duplicate_existing_file",
        )
        self.assertFalse(
            any(
                str(row.get("relative_path") or "").startswith("..")
                for row in result["sample_rows"]
            )
        )

    @unittest.skipUnless(os.name == "nt", "Windows short-path aliases are Windows-specific")
    def test_windows_short_alias_projects_missing_descendants_but_rejects_outside_paths(self) -> None:
        short_root = self._windows_short_path(self.root)
        if os.path.normcase(str(short_root)) == os.path.normcase(str(self.root)):
            self.skipTest("An alternate Windows short-path alias is unavailable")

        missing_child = short_root / "future" / "image.jpg"
        outside = self.repo_root / "outside" / "image.jpg"

        self.assertTrue(_path_is_equal_or_beneath(missing_child, self.root))
        self.assertEqual(
            _relative_path_beneath(missing_child, self.root),
            "future\\image.jpg",
        )
        self.assertFalse(_path_is_equal_or_beneath(outside, self.root))
        self.assertIsNone(_relative_path_beneath(outside, self.root))

    def test_unprovable_path_projection_and_identity_fail_containment_closed(self) -> None:
        candidate = self.root / "future" / "image.jpg"
        with mock.patch(
            "library_manager.ingestion_preflight._project_path_from_existing_ancestor",
            return_value=None,
        ):
            self.assertFalse(_path_is_equal_or_beneath(candidate, self.root))
            self.assertIsNone(_relative_path_beneath(candidate, self.root))
        with mock.patch(
            "library_manager.ingestion_preflight._relative_path_from_filesystem_identity",
            return_value=None,
        ):
            self.assertFalse(_path_is_equal_or_beneath(candidate, self.root))
            self.assertIsNone(_relative_path_beneath(candidate, self.root))

    def test_sample_and_output_limits_are_bounded(self) -> None:
        result = self._service().preflight(
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=False, sample_limit=2)
        )
        self.assertLessEqual(len(result["sample_rows"]), 2)
        markdown = render_markdown(result)
        self.assertIn("Ingestion Preflight", markdown)
        self.assertIn("proposed_processing_states", json.dumps(result, sort_keys=True))

    def test_missing_asset_hashes_table_does_not_crash(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp.name) / "no_hashes.sqlite"
            shutil.copy2(self.db_path, db_path)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("DROP TABLE asset_hashes")
                conn.commit()
            config_path = Path(tmp.name) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "database": {"production_path": str(db_path), "fixture_path": str(db_path)},
                        "paths": {"reports_dir": str(Path(tmp.name) / "reports")},
                        "library_roots": [{"root_id": "ingest_root", "name": "ingest_root", "path": str(self.root), "role": "library"}],
                    }
                ),
                encoding="utf-8",
            )
            previous = os.environ.get("LIBRARY_MANAGER_CONFIG")
            os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
            try:
                result = IngestionPreflightService(ReadOnlySQLite(db_path), config=None).preflight(
                    IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=False)
                )
            finally:
                if previous is None:
                    os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
                else:
                    os.environ["LIBRARY_MANAGER_CONFIG"] = previous
            self.assertEqual(result["status"], "ok")
            self.assertFalse(result["hash_index_available"])
        finally:
            tmp.cleanup()

    def test_invalid_root_and_traversal_rejections(self) -> None:
        service = self._service()
        invalid = service.preflight(IngestionPreflightRequest(profile="fixture", root_id="missing-root"))
        self.assertEqual(invalid["status"], "blocked")
        self.assertTrue(any("not configured" in reason for reason in invalid["blocked_reasons"]))
        with self.assertRaises(ValueError):
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", relative_path="..\\escape").normalized()
        with self.assertRaises(ValueError):
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", relative_path=r"C:\escape").normalized()
        with self.assertRaises(ValueError):
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", relative_path=r"\\server\share").normalized()

    def test_disabled_root_blocks_before_filesystem_discovery(self) -> None:
        config = AppConfig.from_dict(
            {
                **self._config().to_dict(),
                "library_roots": [
                    {
                        **self._config().library_roots[0].to_dict(),
                        "enabled": False,
                    }
                ],
            }
        )
        service = IngestionPreflightService(ReadOnlySQLite(self.db_path), config=config)
        with mock.patch.object(
            service,
            "_iter_discovered_files",
            side_effect=AssertionError("disabled root reached filesystem discovery"),
        ):
            result = service.preflight(IngestionPreflightRequest(profile="fixture", root_id="ingest_root"))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["discovered_count"], 0)
        self.assertFalse(result["database_written"])

    def test_unproven_explicit_database_root_blocks_before_filesystem_discovery(self) -> None:
        config = AppConfig.from_dict(
            {
                **self._config().to_dict(),
                "library_roots": [
                    {
                        **self._config().library_roots[0].to_dict(),
                        "database_root_name": "ingest_rooot",
                    }
                ],
            }
        )
        service = IngestionPreflightService(ReadOnlySQLite(self.db_path), config=config)
        with mock.patch.object(
            service,
            "_iter_discovered_files",
            side_effect=AssertionError("unproven root reached filesystem discovery"),
        ):
            result = service.preflight(IngestionPreflightRequest(profile="fixture", root_id="ingest_root"))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["validation_errors"][0]["code"], "unproven_database_root")
        self.assertEqual(result["discovered_count"], 0)
        self.assertFalse(result["database_written"])

    def test_symlink_escape_is_skipped_conservatively_where_testable(self) -> None:
        class FakeEntry:
            def __init__(self, name: str, path: Path, *, is_dir: bool = False, is_symlink: bool = False):
                self.name = name
                self.path = str(path)
                self._is_dir = is_dir
                self._is_symlink = is_symlink

            def is_dir(self, follow_symlinks: bool = False) -> bool:
                return self._is_dir

            def is_file(self, follow_symlinks: bool = False) -> bool:
                return not self._is_dir

            def is_symlink(self) -> bool:
                return self._is_symlink

            def stat(self, follow_symlinks: bool = False):  # pragma: no cover - never called in this test
                raise OSError("should not stat")

        class FakeScandir:
            def __init__(self, entries: list[FakeEntry]):
                self.entries = entries

            def __iter__(self):
                return iter(self.entries)

            def __enter__(self):
                return self.entries

            def __exit__(self, exc_type, exc, tb):
                return False

        escape_dir = self.root / "escape"

        def fake_scandir(path):
            if Path(path).resolve(strict=False) == self.root.resolve(strict=False):
                return FakeScandir([FakeEntry("escape", escape_dir, is_dir=True, is_symlink=True)])
            return FakeScandir([])

        with mock.patch("library_manager.ingestion_preflight.os.scandir", side_effect=fake_scandir):
            result = self._service().preflight(
                IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=False)
            )
        self.assertEqual(result["status"], "partially_available")
        self.assertEqual(result["conflict_count"], 1)
        self.assertFalse(result["discovery_complete"])
        self.assertFalse(result["filesystem_stability_proven"])
        self.assertFalse(result["missing_assessment_complete"])
        self.assertTrue(result["discovered_count_is_lower_bound"])
        self.assertTrue(any("reparse point" in row["reason"].lower() for row in result["sample_rows"]))

    def test_reports_are_writable_to_json_and_markdown(self) -> None:
        result = self._service().preflight(
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=False)
        )
        json_path = self.repo_root / "reports" / "preflight.json"
        md_path = self.repo_root / "reports" / "preflight.md"
        write_ingestion_preflight_report(result, json_path, infer_ingestion_preflight_format(json_path, None))
        write_ingestion_preflight_report(result, md_path, infer_ingestion_preflight_format(md_path, None))
        self.assertTrue(json_path.exists())
        self.assertTrue(md_path.exists())
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertTrue(payload["read_only"])
        self.assertIn("sample_rows", payload)

    def test_no_database_writes_occur(self) -> None:
        before = self._count("files")
        result = self._service().preflight(
            IngestionPreflightRequest(profile="fixture", root_id="ingest_root", compute_hashes=True)
        )
        after = self._count("files")
        self.assertEqual(before, after)
        self.assertTrue(result["read_only"])
        self.assertFalse(result["database_written"])

    def test_count_helper_releases_fixture_for_immediate_removal(self) -> None:
        disposable_db = self.repo_root / "immediate-removal.sqlite"
        shutil.copy2(self.db_path, disposable_db)

        for _ in range(3):
            self.assertGreater(self._count_at(disposable_db, "files"), 0)
        with self.assertRaises(sqlite3.OperationalError):
            self._count_at(disposable_db, "missing_table")

        disposable_db.unlink()
        self.assertFalse(disposable_db.exists())

    def _create_directory_link(self, link: Path, target: Path) -> None:
        if os.name == "nt":
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                text=True,
                check=False,
            )
            if completed.returncode != 0:
                self.skipTest(
                    f"Directory junction creation is unavailable: {completed.stderr.strip()}"
                )
            return
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlink creation is unavailable: {exc}")

    def _remove_directory_link(self, link: Path) -> None:
        if os.name == "nt":
            completed = subprocess.run(
                ["cmd", "/d", "/c", "rmdir", str(link)],
                capture_output=True,
                text=True,
                check=False,
            )
            if completed.returncode != 0:
                raise AssertionError(
                    "Directory junction cleanup failed: "
                    f"{completed.stderr.strip() or completed.stdout.strip()}"
                )
            return
        if link.is_symlink():
            link.unlink()
        else:
            link.rmdir()

    def _same_path(self, first: Path, second: Path) -> bool:
        try:
            return os.path.samefile(first, second)
        except (FileNotFoundError, OSError):
            return (
                os.path.normcase(str(Path(first).resolve(strict=False)))
                == os.path.normcase(str(Path(second).resolve(strict=False)))
            )

    def _windows_short_path(self, path: Path) -> Path:
        import ctypes

        get_short_path_name = ctypes.windll.kernel32.GetShortPathNameW
        required = int(get_short_path_name(str(path), None, 0))
        if required <= 0:
            self.skipTest("Windows short-path aliases are unavailable")
        buffer = ctypes.create_unicode_buffer(required)
        written = int(get_short_path_name(str(path), buffer, required))
        if written <= 0 or written >= required:
            self.skipTest("Windows short-path aliases are unavailable")
        return Path(buffer.value)

    def _service(self) -> IngestionPreflightService:
        return IngestionPreflightService(ReadOnlySQLite(self.db_path), config=self._config())

    def _config(self):
        payload = {
            "database": {
                "production_path": str(self.db_path),
                "fixture_path": str(self.db_path),
            },
            "paths": {
                "reports_dir": str(self.repo_root / "reports"),
            },
            "library_roots": [
                {
                    "root_id": "ingest_root",
                    "name": "ingest_root",
                    "path": str(self.root),
                    "role": "library",
                    "enabled": True,
                    "order": 0,
                }
            ],
            "providers": [],
        }
        return AppConfig.from_dict(payload)

    def _seed_db(self) -> None:
        self.config_path.write_text(json.dumps(self._config().to_dict()), encoding="utf-8")
        keep_path = self.root / "keep.jpg"
        changed_path = self.root / "changed.jpg"
        ambiguous_path = self.root / "ambiguous.jpg"
        unicode_path = self.root / "unicode_ñ.jpg"
        conflict_path = self.root / "conflict.jpg"
        keep_stat = keep_path.stat()
        changed_stat = changed_path.stat()
        unicode_stat = unicode_path.stat()
        conflict_stat = conflict_path.stat()
        ambiguous_stat = ambiguous_path.stat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute(
                """
                INSERT OR REPLACE INTO roots (
                    root_name, path, role, priority, enabled, face_default,
                    build_identity_centroids, read_exif_tags, last_config_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "ingest_root",
                    str(self.root),
                    "library",
                    1,
                    1,
                    0,
                    0,
                    0,
                    "2026-07-12T00:00:00Z",
                ),
            )
            files = [
                (9001, keep_path, "keep.jpg", keep_stat.st_size, keep_stat.st_mtime_ns, 1_000, False, "keep.jpg"),
                (9003, unicode_path, "unicode_ñ.jpg", unicode_stat.st_size, unicode_stat.st_mtime_ns, 3_000, False, "unicode_ñ.jpg"),
                (9004, conflict_path, "conflict.jpg", conflict_stat.st_size, conflict_stat.st_mtime_ns, 4_000, False, "conflict.jpg"),
                (9005, conflict_path, "conflict.jpg", conflict_stat.st_size, conflict_stat.st_mtime_ns, 4_000, False, "conflict.jpg"),
                (9006, self.root / "missing.jpg", "missing.jpg", 500, 5_000, 5_000, True, "missing.jpg"),
                (9007, self.root / "old" / "ambiguous.jpg", "old/ambiguous.jpg", ambiguous_stat.st_size, ambiguous_stat.st_mtime_ns, 210, False, "ambiguous.jpg"),
            ]
            for file_id, path, relative_path, size_bytes, mtime_ns, pixels, missing, filename in files:
                self._insert_file(
                    conn,
                    file_id=file_id,
                    path=path,
                    relative_path=relative_path,
                    size_bytes=size_bytes,
                    mtime_ns=mtime_ns,
                    image_pixels=pixels,
                    missing=missing,
                    filename=filename,
                )
            self._insert_file(
                conn,
                file_id=9011,
                path=self.root / "changed.jpg",
                relative_path="changed.jpg",
                size_bytes=max(1, changed_stat.st_size - 1),
                mtime_ns=max(1, changed_stat.st_mtime_ns - 1_000),
                image_pixels=0,
                missing=False,
                filename="changed.jpg",
            )
            self._insert_file(
                conn,
                file_id=9012,
                path=self.root / "old" / "ambiguous.jpg",
                relative_path="old/ambiguous.jpg",
                size_bytes=ambiguous_stat.st_size,
                mtime_ns=ambiguous_stat.st_mtime_ns,
                image_pixels=ambiguous_stat.st_size,
                missing=False,
                filename="ambiguous.jpg",
            )
            self._insert_file(
                conn,
                file_id=9013,
                path=self.root / "conflict.jpg",
                relative_path="conflict.jpg",
                size_bytes=conflict_stat.st_size,
                mtime_ns=conflict_stat.st_mtime_ns,
                image_pixels=conflict_stat.st_size,
                missing=False,
                filename="conflict.jpg",
            )
            self._insert_file(
                conn,
                file_id=9014,
                path=self.root / "conflict.jpg",
                relative_path="conflict.jpg",
                size_bytes=conflict_stat.st_size,
                mtime_ns=conflict_stat.st_mtime_ns,
                image_pixels=conflict_stat.st_size,
                missing=False,
                filename="conflict.jpg",
            )
            hashes = [
                (9001, "sha256", hashlib.sha256((self.root / "keep.jpg").read_bytes()).hexdigest(), "ok"),
                (9003, "sha256", hashlib.sha256((self.root / "unicode_ñ.jpg").read_bytes()).hexdigest(), "ok"),
                (9004, "sha256", hashlib.sha256((self.root / "conflict.jpg").read_bytes()).hexdigest(), "ok"),
                (9005, "sha256", hashlib.sha256((self.root / "conflict.jpg").read_bytes()).hexdigest(), "ok"),
                (9011, "sha256", "0" * 64, "ok"),
                (9012, "sha256", "1" * 64, "ok"),
            ]
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS asset_hashes (
                    hash_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL,
                    hash_algorithm TEXT,
                    content_hash TEXT,
                    size_bytes INTEGER,
                    source_mtime_ns INTEGER,
                    processed_at TEXT,
                    status TEXT,
                    error TEXT
                )
                """
            )
            for file_id, algorithm, content_hash, status in hashes:
                conn.execute(
                    """
                    INSERT INTO asset_hashes (
                        file_id, hash_algorithm, content_hash, size_bytes, source_mtime_ns, processed_at, status, error
                    ) VALUES (?, ?, ?, NULL, NULL, ?, ?, NULL)
                    """,
                    (
                        file_id,
                        algorithm,
                        content_hash,
                        "2026-07-12T00:00:00Z",
                        status,
                    ),
                )
            conn.commit()

    def _insert_file(
        self,
        conn: sqlite3.Connection,
        *,
        file_id: int,
        path: Path,
        relative_path: str,
        size_bytes: int,
        mtime_ns: int,
        image_pixels: int,
        missing: bool,
        filename: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO files (
                file_id, path, root_name, role, priority, phase, relative_path, parent_folder,
                top_folder, filename, stem, extension, size_bytes, mtime_ns, width, height,
                image_pixels, ig_timestamp_ms, first_seen, last_seen, last_changed, missing,
                needs_metadata, needs_face_embedding, needs_image_embedding, needs_tag_normalization,
                read_error, face_status, face_count, primary_face_score, primary_face_area_ratio,
                primary_face_center_score, extra_face_count, face_processed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_id,
                str(path),
                "ingest_root",
                "library",
                1,
                "current",
                relative_path,
                str(Path(relative_path).parent) if relative_path else "",
                str(Path(relative_path).parts[0]) if relative_path and Path(relative_path).parts else "",
                filename,
                Path(filename).stem,
                path.suffix.lower(),
                size_bytes,
                mtime_ns,
                100,
                100,
                image_pixels,
                "2026-07-12T00:00:00Z",
                "2026-07-12T00:00:00Z",
                "2026-07-12T00:00:00Z",
                "2026-07-12T00:00:00Z",
                1 if missing else 0,
                0,
                0,
                0,
                0,
                None,
                "ready",
                0,
                None,
                None,
                None,
                0,
                None,
            ),
        )

    def _write_bytes(self, relative_name: str, content: bytes) -> None:
        target = self.root / relative_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def _service(self) -> IngestionPreflightService:
        return IngestionPreflightService(ReadOnlySQLite(self.db_path), config=self._config())

    def _config(self):
        return self._config_with_root("ingest_root", "ingest_root")

    def _config_with_root(
        self,
        root_id: str,
        root_name: str,
        *,
        root_path: Path | None = None,
    ):
        from library_manager.config import AppConfig

        payload = {
            "database": {
                "production_path": str(self.db_path),
                "fixture_path": str(self.db_path),
            },
            "paths": {"reports_dir": str(self.repo_root / "reports")},
            "library_roots": [
                {
                    "root_id": root_id,
                    "name": root_name,
                    "database_root_name": "ingest_root",
                    "path": str(root_path or self.root),
                    "role": "library",
                    "enabled": True,
                    "order": 0,
                }
            ],
            "providers": [],
        }
        return AppConfig.from_dict(payload)

    def _count(self, table: str) -> int:
        return self._count_at(self.db_path, table)

    @staticmethod
    def _count_at(db_path: Path, table: str) -> int:
        with closing(sqlite3.connect(db_path)) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def _sample_by_name(self, result: dict, filename: str) -> dict:
        for row in result.get("sample_rows", []):
            if row.get("filename") == filename:
                return row
        raise AssertionError(f"Sample row not found for {filename}")

    def _discovered_entry(self, relative_name: str, *, size_bytes: int = 10, mtime_ns: int = 80_000) -> dict:
        path = self.root / relative_name
        return {
            "path": str(path),
            "relative_path": None,
            "filename": Path(relative_name).name,
            "extension": path.suffix.lower(),
            "size_bytes": size_bytes,
            "mtime_ns": mtime_ns,
            "supported": path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"},
            "readable": True,
            "classification": None,
            "reason": "",
            "hash_needed": False,
            "hash_algorithm": None,
            "content_hash": None,
        }


if __name__ == "__main__":
    unittest.main()
