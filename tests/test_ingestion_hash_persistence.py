from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys
from unittest import mock

from fastapi.testclient import TestClient

from library_manager.api.writer_app import ACKNOWLEDGEMENT_ENV_VAR, ACKNOWLEDGEMENT_VALUE, create_app
from library_manager.asset_identity import (
    insert_asset_identity,
    install_asset_identity_schema,
)
from library_manager.config import AppConfig
from library_manager.db.controlled_writer import ControlledExactHashWriter, ControlledSQLiteWriter
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import CurrentFileLocationError
from library_manager.ingestion_hash_persistence import (
    HASH_PERSISTENCE_CONFIRMATION_TOKEN,
    ExactHashPersistenceService,
    IngestionHashPersistenceRequest,
)


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class IngestionHashPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.tmp.name).resolve()
        self.root = self.repo_root / "hash_root"
        self.batch_root = self.root / "batch"
        self.many_root = self.root / "many"
        self.batch_root.mkdir(parents=True)
        self.many_root.mkdir(parents=True)
        self.db_path = self.repo_root / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self._install_and_backfill_asset_identities()
        self.config_path = self.repo_root / "config.json"
        self.previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        self.previous_root = os.environ.get("LIBRARY_MANAGER_SCRIPTS_ROOT")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(self.config_path)
        self.config_path.write_text(
            json.dumps(
                {
                    "database": {"production_path": str(self.db_path), "fixture_path": str(self.db_path)},
                    "paths": {"reports_dir": str(self.repo_root / "reports")},
                    "library_roots": [
                        {
                            "root_id": "hash_root",
                            "name": "hash_root",
                            "database_root_name": "hash_root",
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
        self.file_ids = self._seed_batch_files()
        self.many_file_ids = self._seed_many_files()
        self._ensure_asset_hashes_table()
        self.asset_hashes_before = self._count("asset_hashes")
        self.ct = HASH_PERSISTENCE_CONFIRMATION_TOKEN

    def tearDown(self) -> None:
        if self.previous_config is None:
            os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
        else:
            os.environ["LIBRARY_MANAGER_CONFIG"] = self.previous_config
        if self.previous_root is None:
            os.environ.pop("LIBRARY_MANAGER_SCRIPTS_ROOT", None)
        else:
            os.environ["LIBRARY_MANAGER_SCRIPTS_ROOT"] = self.previous_root
        self.tmp.cleanup()

    def test_dry_run_finds_only_registered_files_and_writes_nothing(self) -> None:
        before_hashes = self._count("asset_hashes")
        result = self._service().persist(
            IngestionHashPersistenceRequest(profile="fixture", root_id="hash_root", relative_path="batch", sample_limit=10)
        )
        self.assertTrue(result["dry_run"])
        self.assertTrue(result["read_only"])
        self.assertFalse(result["database_written"])
        self.assertFalse(result["source_files_written"])
        self.assertFalse(result["source_files_modified"])
        self.assertEqual(result["candidate_count"], len(self.file_ids))
        self.assertEqual(result["proposed_insert_count"], len(self.file_ids))
        self.assertGreater(result["timing_ms"]["hashing"], 0.0)
        self.assertIn("read_only_query_log_delta", result["query_counts"])
        self.assertEqual(self._count("asset_hashes"), before_hashes)

    def test_apply_requires_scope_file_ids_operation_and_confirmation(self) -> None:
        service = self._service()
        blocked_scope = service.persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                apply=True,
                confirmation_token=self.ct,
                file_ids=list(self.file_ids),
            )
        )
        self.assertEqual(blocked_scope["status"], "blocked")
        self.assertTrue(any("scope" in reason.lower() for reason in blocked_scope["blocked_reasons"]))

        blocked_ids = service.persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                apply=True,
                confirmation_token=self.ct,
            )
        )
        self.assertEqual(blocked_ids["status"], "blocked")
        self.assertTrue(any("file_ids" in reason for reason in blocked_ids["blocked_reasons"]))

        blocked_token = service.persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=list(self.file_ids),
                apply=True,
            )
        )
        self.assertEqual(blocked_token["status"], "blocked")
        self.assertFalse(blocked_token["confirmation_valid"])

        blocked_operation = service.persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=list(self.file_ids),
                apply=True,
                confirmation_token=self.ct,
            )
        )
        self.assertEqual(blocked_operation["status"], "blocked")
        self.assertTrue(any("operation_id" in reason for reason in blocked_operation["blocked_reasons"]))

    def test_apply_with_scope_mismatch_blocks_entire_batch(self) -> None:
        result = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="other",
                file_ids=list(self.file_ids),
                apply=True,
                confirmation_token=self.ct,
                operation_id="hash-batch-1",
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["inserted_count"], 0)
        self.assertGreaterEqual(result["conflict_count"], 0)
        self.assertTrue(result["write_transaction_executed"] is False)

    def test_apply_inserts_stable_sha256_and_is_idempotent(self) -> None:
        file_id = self.file_ids[0]
        result = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=[file_id],
                apply=True,
                confirmation_token=self.ct,
                operation_id="hash-batch-apply-1",
            )
        )
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["dry_run"])
        self.assertFalse(result["read_only"])
        self.assertTrue(result["database_written"])
        self.assertEqual(result["inserted_count"], 1)
        expected = hashlib.sha256((self.batch_root / "keep.jpg").read_bytes()).hexdigest()
        stored = self._fetch_hash_row(file_id)
        self.assertEqual(stored["content_hash"], expected)

        second = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=[file_id],
                apply=True,
                confirmation_token=self.ct,
                operation_id="hash-batch-apply-2",
            )
        )
        self.assertFalse(second["database_written"])
        self.assertTrue(second["applied_noop"])
        self.assertTrue(second["read_only"])
        self.assertEqual(second["already_present_count"], 1)
        self.assertEqual(result["inserted_file_ids"], [file_id])
        self.assertEqual(len(result["inserted_hash_ids"]), 1)
        self.assertNotEqual(result["inserted_file_ids"][0], result["inserted_hash_ids"][0])

    def test_legacy_stored_path_is_never_hashed_or_revalidated(self) -> None:
        file_id = self.file_ids[0]
        current_path = self.batch_root / "keep.jpg"
        legacy_path = self.repo_root / "legacy_G_equivalent" / "batch" / "keep.jpg"
        legacy_path.parent.mkdir(parents=True)
        legacy_path.write_bytes(b"old!-bytes")
        self.assertEqual(legacy_path.stat().st_size, current_path.stat().st_size)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE files SET path = ? WHERE file_id = ?",
                (str(legacy_path), file_id),
            )
            conn.commit()

        opened: list[Path] = []
        real_open = os.open

        def recording_open(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                opened.append(Path(path))
            return real_open(path, *args, **kwargs)

        with mock.patch("library_manager.file_location.os.open", side_effect=recording_open):
            result = self._service().persist(
                IngestionHashPersistenceRequest(
                    profile="fixture",
                    root_id="hash_root",
                    relative_path="batch",
                    file_ids=[file_id],
                    apply=True,
                    confirmation_token=self.ct,
                    operation_id="hash-current-location-only",
                )
            )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["inserted_count"], 1)
        self.assertIn(current_path, opened)
        self.assertNotIn(legacy_path, opened)
        expected = hashlib.sha256(current_path.read_bytes()).hexdigest()
        self.assertEqual(self._fetch_hash_row(file_id)["content_hash"], expected)
        self.assertNotEqual(expected, hashlib.sha256(legacy_path.read_bytes()).hexdigest())

    def test_duplicate_content_is_reported_but_permitted(self) -> None:
        first = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=[self.file_ids[2]],
                apply=True,
                confirmation_token=self.ct,
                operation_id="hash-dup-1",
            )
        )
        self.assertEqual(first["inserted_count"], 1)
        second = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=[self.file_ids[3]],
                apply=True,
                confirmation_token=self.ct,
                operation_id="hash-dup-2",
            )
        )
        self.assertEqual(second["status"], "ok")
        self.assertGreaterEqual(second["duplicate_content_match_count"], 1)
        self.assertEqual(second["inserted_count"], 1)

    def test_duplicate_content_within_same_batch_is_reported_and_inserted(self) -> None:
        result = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=[self.file_ids[2], self.file_ids[3]],
                apply=True,
                confirmation_token=self.ct,
                operation_id="hash-intra-batch-dup",
            )
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["inserted_count"], 2)
        self.assertGreaterEqual(result["duplicate_content_match_count"], 2)
        self.assertEqual(len(result["inserted_hash_ids"]), 2)

    def test_transaction_time_conflict_after_preview_rolls_back(self) -> None:
        preview = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=[self.file_ids[0]],
            )
        )
        self.assertEqual(preview["status"], "ok")
        original_apply = ControlledExactHashWriter.apply_sha256_hashes

        def inject_conflict(writer_self, root_name, scope, root_real, rows):
            self._insert_hash_row(self.file_ids[0], "f" * 64, status="failed")
            return original_apply(writer_self, root_name, scope, root_real, rows)

        with mock.patch.object(ControlledExactHashWriter, "apply_sha256_hashes", new=inject_conflict):
            result = self._service().persist(
                IngestionHashPersistenceRequest(
                    profile="fixture",
                    root_id="hash_root",
                    relative_path="batch",
                    file_ids=[self.file_ids[0]],
                    apply=True,
                    confirmation_token=self.ct,
                    operation_id="hash-tx-conflict-1",
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        self.assertEqual(result["inserted_count"], 0)
        self.assertGreaterEqual(result["conflict_count"], 1)
        self.assertTrue(any("rollback" in reason.lower() for reason in result["blocked_reasons"]))

    def test_path_change_between_preview_and_apply_rolls_back_entire_batch(self) -> None:
        preview = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=[self.file_ids[0], self.file_ids[1]],
            )
        )
        self.assertEqual(preview["status"], "ok")
        original_apply = ControlledExactHashWriter.apply_sha256_hashes

        def mutate_path(writer_self, root_name, scope, root_real, rows):
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute(
                    "UPDATE files SET relative_path = ?, parent_folder = ? WHERE file_id = ?",
                    ("batch\\moved.jpg", "batch", self.file_ids[0]),
                )
                conn.commit()
            return original_apply(writer_self, root_name, scope, root_real, rows)

        with mock.patch.object(ControlledExactHashWriter, "apply_sha256_hashes", new=mutate_path):
            result = self._service().persist(
                IngestionHashPersistenceRequest(
                    profile="fixture",
                    root_id="hash_root",
                    relative_path="batch",
                    file_ids=[self.file_ids[0], self.file_ids[1]],
                    apply=True,
                    confirmation_token=self.ct,
                    operation_id="hash-path-conflict-1",
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        self.assertEqual(result["inserted_count"], 0)
        self.assertGreaterEqual(result["conflict_count"], 1)
        self.assertEqual(self._count("asset_hashes"), self.asset_hashes_before)

    def test_unavailable_configured_root_returns_structured_block(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            config_path = Path(tmp.name) / "config.json"
            missing_root = Path(tmp.name) / "missing-root"
            config_path.write_text(
                json.dumps(
                    {
                        "database": {"production_path": str(self.db_path), "fixture_path": str(self.db_path)},
                        "paths": {"reports_dir": str(self.repo_root / "reports")},
                        "library_roots": [
                            {
                                "root_id": "missing_root",
                                "name": "missing_root",
                                "database_root_name": "hash_root",
                                "path": str(missing_root),
                                "role": "library",
                                "enabled": True,
                                "order": 0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
            os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
            try:
                result = ExactHashPersistenceService(ReadOnlySQLite(self.db_path)).persist(
                    IngestionHashPersistenceRequest(
                        profile="fixture",
                        root_id="missing_root",
                        relative_path="batch",
                        file_ids=[self.file_ids[0]],
                        apply=True,
                        confirmation_token=self.ct,
                        operation_id="hash-missing-root",
                    )
                )
            finally:
                if previous_config is None:
                    os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
                else:
                    os.environ["LIBRARY_MANAGER_CONFIG"] = previous_config
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["database_written"])
            self.assertTrue(any("unavailable" in reason.lower() or "unreadable" in reason.lower() for reason in result["blocked_reasons"]))
        finally:
            tmp.cleanup()

    def test_existing_conflict_blocks_the_whole_transaction(self) -> None:
        self._insert_hash_row(self.file_ids[2], "0" * 64, status="failed")
        result = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=[self.file_ids[2], self.file_ids[3]],
                apply=True,
                confirmation_token=self.ct,
                operation_id="hash-conflict-1",
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["inserted_count"], 0)
        self.assertGreaterEqual(result["conflict_count"], 1)
        self.assertFalse(result["database_written"])
        self.assertEqual(self._count("asset_hashes"), self.asset_hashes_before + 1)

    def test_missing_and_unreadable_files_block_apply(self) -> None:
        self._mark_file_missing(self.file_ids[4])

        unreadable_service = self._service()

        def reject_open(stage, file_id, path):
            if stage == "after_pre_open_validation":
                raise CurrentFileLocationError("unreadable_file", "fixture unreadable")

        unreadable_service.file_location_resolver.verification_hook = reject_open
        unreadable = unreadable_service.persist(
                IngestionHashPersistenceRequest(
                    profile="fixture",
                    root_id="hash_root",
                    relative_path="batch",
                    file_ids=[self.file_ids[0]],
                    apply=True,
                    confirmation_token=self.ct,
                    operation_id="hash-unreadable-1",
                )
            )
        self.assertEqual(unreadable["status"], "blocked")
        self.assertGreaterEqual(unreadable["unreadable_count"], 1)

        result = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=[self.file_ids[4]],
                apply=True,
                confirmation_token=self.ct,
                operation_id="hash-missing-1",
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertGreaterEqual(result["missing_count"], 1)

    def test_changed_during_hash_blocks_apply(self) -> None:
        target = self.batch_root / "changed.jpg"

        mutated = False

        def mutate_after_open(stage, file_id, path):
            nonlocal mutated
            if stage == "after_descriptor_open" and path == target and not mutated:
                mutated = True
                path.write_bytes(b"changed-during-hash")

        service = self._service()
        service.file_location_resolver.verification_hook = mutate_after_open
        result = service.persist(
                IngestionHashPersistenceRequest(
                    profile="fixture",
                    root_id="hash_root",
                    relative_path="batch",
                    file_ids=[self.file_ids[5]],
                    apply=True,
                    confirmation_token=self.ct,
                    operation_id="hash-changed-1",
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertGreaterEqual(result["unstable_count"], 1)

    def test_same_size_same_mtime_replacement_during_verified_hash_persists_no_row(self) -> None:
        target = self.batch_root / "keep.jpg"
        before = target.stat()
        replacement_bytes = b"Z" * before.st_size
        replaced = False

        def replace_after_descriptor_open(stage, file_id, path):
            nonlocal replaced
            if stage != "after_descriptor_open" or path != target or replaced:
                return
            replaced = True
            replacement = path.with_suffix(".replacement")
            replacement.write_bytes(replacement_bytes)
            os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
            try:
                os.replace(replacement, path)
            except OSError as exc:
                replacement.unlink(missing_ok=True)
                raise CurrentFileLocationError(
                    "replacement_blocked_by_platform",
                    "The platform denied replacement while the verified descriptor was open.",
                ) from exc

        service = self._service()
        service.file_location_resolver.verification_hook = replace_after_descriptor_open
        result = service.persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="batch",
                file_ids=[self.file_ids[0]],
                apply=True,
                confirmation_token=self.ct,
                operation_id="hash-same-metadata-replacement",
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["inserted_count"], 0)
        with closing(sqlite3.connect(self.db_path)) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM asset_hashes WHERE file_id=? AND hash_algorithm='sha256'",
                (self.file_ids[0],),
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_query_counts_are_chunk_bounded(self) -> None:
        result = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="many",
                sample_limit=5,
            )
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["candidate_count"], len(self.many_file_ids))
        self.assertEqual(result["query_counts"]["hash_lookup"], 2)
        self.assertEqual(result["query_counts"]["duplicate_lookup"], 2)

    def test_recursive_scope_discovery_treats_like_characters_literally(self) -> None:
        cases = [
            ("120901_", ["120901A", "1209011"]),
            ("sale%set", ["saleXset", "saleZZset"]),
            ("bang!scope", ["bangXscope"]),
        ]
        writer = ControlledSQLiteWriter(self.db_path)
        expected_ids: dict[str, int] = {}
        for scope, siblings in cases:
            path = self.root / scope / "inside.jpg"
            path.parent.mkdir(parents=True)
            result = writer.apply_new_files(
                "hash_root",
                [self._registration_row(path, relative_path=f"{scope}\\inside.jpg", content=f"inside-{scope}".encode("utf-8"))],
            )
            expected_ids[scope] = result.inserted_file_ids[0]
            for sibling in siblings:
                sibling_path = self.root / sibling / "outside.jpg"
                sibling_path.parent.mkdir(parents=True)
                writer.apply_new_files(
                    "hash_root",
                    [
                        self._registration_row(
                            sibling_path,
                            relative_path=f"{sibling}\\outside.jpg",
                            content=f"outside-{sibling}".encode("utf-8"),
                        )
                    ],
                )

        for scope, _siblings in cases:
            with self.subTest(scope=scope):
                service = self._service()
                query_log_started = len(service.db.query_log)
                result = service.persist(
                    IngestionHashPersistenceRequest(
                        profile="fixture",
                        root_id="hash_root",
                        relative_path=scope,
                        recursive=True,
                        sample_limit=10,
                    )
                )
                actual_queries = len(service.db.query_log) - query_log_started
                self.assertEqual(result["candidate_count"], 1)
                self.assertEqual(result["eligible_file_ids"], [expected_ids[scope]])
                self.assertEqual(result["query_counts"]["read_only_query_log_delta"], actual_queries)
                self.assertEqual(result["query_counts"]["total"], actual_queries)
                scope_queries = [entry.sql.lower() for entry in service.db.query_log if "relative_path like" in entry.sql.lower()]
                self.assertTrue(scope_queries)
                self.assertTrue(all("escape '!'" in sql for sql in scope_queries))

    def test_blocked_hash_query_counts_use_actual_query_log_delta(self) -> None:
        path = self.root / "count_scope" / "blocked.txt"
        path.parent.mkdir(parents=True)
        writer = ControlledSQLiteWriter(self.db_path)
        writer.apply_new_files(
            "hash_root",
            [self._registration_row(path, relative_path="count_scope\\blocked.txt", content=b"not-an-image")],
        )
        service = self._service()
        query_log_started = len(service.db.query_log)
        result = service.persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="count_scope",
                recursive=True,
            )
        )
        actual_queries = len(service.db.query_log) - query_log_started
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["query_counts"]["read_only_query_log_delta"], actual_queries)
        self.assertEqual(result["query_counts"]["total"], actual_queries)
        self.assertFalse(result["database_written"])

    def test_windows_separator_and_case_handling(self) -> None:
        result = self._service().persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_root",
                relative_path="BATCH",
                file_ids=[self.file_ids[0]],
            )
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["requested_root_id"], "hash_root")
        self.assertEqual(result["resolved_root_name"], "hash_root")

    def test_preview_keeps_logical_and_database_root_identity_distinct(self) -> None:
        config = AppConfig.from_dict(
            {
                "database": {"production_path": str(self.db_path), "fixture_path": str(self.db_path)},
                "library_roots": [
                    {
                        "root_id": "hash_library",
                        "name": "Hash Library",
                        "database_root_name": "hash_root",
                        "path": str(self.root),
                        "enabled": True,
                    }
                ],
            }
        )
        result = ExactHashPersistenceService(ReadOnlySQLite(self.db_path), config=config).persist(
            IngestionHashPersistenceRequest(
                profile="fixture",
                root_id="hash_library",
                relative_path="batch",
                file_ids=[self.file_ids[0]],
            )
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["logical_root_id"], "hash_library")
        self.assertEqual(result["database_root_name"], "hash_root")
        self.assertFalse(result["database_written"])

    def test_unresolved_root_does_not_reach_hash_writer(self) -> None:
        config = AppConfig.from_dict(
            {
                "database": {"production_path": str(self.db_path), "fixture_path": str(self.db_path)},
                "library_roots": [
                    {
                        "root_id": "unmapped",
                        "name": "Unmapped",
                        "database_root_name": "hash_rooot",
                        "path": str(self.root),
                        "enabled": True,
                    }
                ],
            }
        )
        service = ExactHashPersistenceService(ReadOnlySQLite(self.db_path), config=config)
        with mock.patch.object(
            service,
            "_validate_and_hash_rows",
            side_effect=AssertionError("unproven root reached hashing work"),
        ), mock.patch.object(
            ControlledExactHashWriter,
            "apply_sha256_hashes",
            side_effect=AssertionError("unproven root reached hash writer"),
        ):
            result = service.persist(
                IngestionHashPersistenceRequest(
                    profile="fixture",
                    root_id="unmapped",
                    relative_path="batch",
                    file_ids=[self.file_ids[0]],
                    apply=True,
                    confirmation_token=self.ct,
                    operation_id="unmapped-root",
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["validation_errors"][0]["code"], "unproven_database_root")
        self.assertEqual(result["hashed_count"], 0)
        self.assertFalse(result["database_written"])

    def test_missing_asset_hashes_table_returns_structured_block(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp.name) / "no_hashes.sqlite"
            shutil.copy2(FIXTURE, db_path)
            config = AppConfig.from_dict(
                {
                    "database": {"production_path": str(db_path), "fixture_path": str(db_path)},
                    "library_roots": [
                        {
                            "root_id": "hash_root",
                            "name": "Hash Root",
                            "database_root_name": "erome2",
                            "path": str(self.root),
                            "enabled": True,
                        }
                    ],
                }
            )
            service = ExactHashPersistenceService(ReadOnlySQLite(db_path), config=config)
            result = service.persist(
                IngestionHashPersistenceRequest(
                    profile="fixture",
                    root_id="hash_root",
                    relative_path="batch",
                    file_ids=[self.file_ids[0]],
                    apply=False,
                )
            )
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["schema_compatible"])
            self.assertTrue(result["file_id_generation_supported"])
            self.assertTrue(result["missing_required_columns"])
        finally:
            tmp.cleanup()

    def test_api_and_cli_parse_the_same_scope_and_safety_fields(self) -> None:
        client = TestClient(create_app())
        with mock.patch.dict(os.environ, {ACKNOWLEDGEMENT_ENV_VAR: ACKNOWLEDGEMENT_VALUE}):
            response = client.post(
                "/ingestion/hashes/persist?profile=fixture",
                json={
                    "root_id": "hash_root",
                    "relative_path": "batch",
                    "file_ids": [self.file_ids[0]],
                    "apply": False,
                    "sample_limit": 3,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()["data"]
        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["database_written"])
        self.assertEqual(payload["requested_root_id"], "hash_root")
        self.assertEqual(payload["relative_path"], "batch")

        cli = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "tools" / "persist_ingestion_hashes.py"),
                "--profile",
                "fixture",
                "--root-id",
                "hash_root",
                "--relative-path",
                "batch",
                "--file-id",
                str(self.file_ids[0]),
                "--summary",
            ],
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "LIBRARY_MANAGER_CONFIG": str(self.config_path)},
        )
        summary = json.loads(cli.stdout)
        self.assertTrue(summary["dry_run"])
        self.assertFalse(summary["database_written"])
        self.assertEqual(summary["relative_path"], "batch")

    def _service(self) -> ExactHashPersistenceService:
        return ExactHashPersistenceService(ReadOnlySQLite(self.db_path))

    def _seed_batch_files(self) -> list[int]:
        writer = ControlledSQLiteWriter(self.db_path)
        rows = [
            self._registration_row(self.batch_root / "keep.jpg", relative_path="batch\\keep.jpg", content=b"keep-bytes"),
            self._registration_row(self.batch_root / "keep-two.jpg", relative_path="batch\\keep-two.jpg", content=b"keep-2-bytes"),
            self._registration_row(self.batch_root / "dup-a.jpg", relative_path="batch\\dup-a.jpg", content=b"duplicate-bytes"),
            self._registration_row(self.batch_root / "dup-b.jpg", relative_path="batch\\dup-b.jpg", content=b"duplicate-bytes"),
            self._registration_row(self.batch_root / "missing.jpg", relative_path="batch\\missing.jpg", content=b"missing-bytes"),
            self._registration_row(self.batch_root / "changed.jpg", relative_path="batch\\changed.jpg", content=b"changed-bytes"),
        ]
        result = writer.apply_new_files("hash_root", rows)
        return result.inserted_file_ids

    def _seed_many_files(self) -> list[int]:
        writer = ControlledSQLiteWriter(self.db_path)
        rows = []
        for index in range(205):
            path = self.many_root / f"many_{index:03d}.jpg"
            content = f"many-{index}".encode("utf-8")
            rows.append(self._registration_row(path, relative_path=f"many\\many_{index:03d}.jpg", content=content))
        result = writer.apply_new_files("hash_root", rows)
        return result.inserted_file_ids

    def _registration_row(self, path: Path, *, relative_path: str, content: bytes) -> dict[str, object]:
        path.write_bytes(content)
        stat = path.stat()
        return {
            "path": str(path),
            "root_name": "hash_root",
            "role": "library",
            "priority": 0,
            "phase": "unknown",
            "relative_path": relative_path,
            "parent_folder": relative_path.rsplit("\\", 1)[0] if "\\" in relative_path else "hash_root",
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
            "first_seen": "2026-07-13T00:00:00Z",
            "last_seen": "2026-07-13T00:00:00Z",
            "last_changed": "2026-07-13T00:00:00Z",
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

    def _fetch_hash_row(self, file_id: int) -> dict[str, object]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT file_id, hash_algorithm, content_hash, status, size_bytes, source_mtime_ns FROM asset_hashes WHERE file_id = ?",
                (file_id,),
            ).fetchone()
            return dict(row)

    def _count(self, table: str) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def _mark_file_missing(self, file_id: int) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE files SET missing = 1 WHERE file_id = ?", (file_id,))
            conn.commit()

    def _ensure_asset_hashes_table(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS asset_hashes (
                    hash_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL,
                    hash_algorithm TEXT NOT NULL,
                    content_hash TEXT,
                    size_bytes INTEGER,
                    source_mtime_ns INTEGER,
                    processed_at TEXT,
                    status TEXT,
                    error TEXT
                )
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_asset_hashes_file_algorithm ON asset_hashes(file_id, hash_algorithm)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_asset_hashes_lookup ON asset_hashes(hash_algorithm, content_hash, status)"
            )
            conn.commit()

    def _install_and_backfill_asset_identities(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "uq_test_files_path_binary ON files(path COLLATE BINARY)"
            )
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            file_ids = [
                int(row[0])
                for row in conn.execute(
                    """
                    SELECT f.file_id
                    FROM files AS f
                    LEFT JOIN asset_identities AS ai ON ai.file_id = f.file_id
                    WHERE ai.file_id IS NULL
                    ORDER BY f.file_id
                    """
                ).fetchall()
            ]
            for file_id in file_ids:
                insert_asset_identity(
                    conn,
                    file_id,
                    assignment_source="synthetic_hash_test_backfill",
                )
            conn.commit()

    def _insert_hash_row(self, file_id: int, content_hash: str, *, status: str) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO asset_hashes (
                    file_id, hash_algorithm, content_hash, size_bytes, source_mtime_ns, processed_at, status, error
                ) VALUES (?, 'sha256', ?, NULL, NULL, '2026-07-13T00:00:00Z', ?, NULL)
                """,
                (file_id, content_hash, status),
            )
            conn.commit()


if __name__ == "__main__":
    unittest.main()
