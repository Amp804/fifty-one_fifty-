from __future__ import annotations

from contextlib import closing
import json
import os
import subprocess
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
import sys
from unittest import mock

from fastapi.testclient import TestClient

from library_manager.api.writer_app import ACKNOWLEDGEMENT_ENV_VAR, ACKNOWLEDGEMENT_VALUE, create_app
from library_manager.asset_identity import (
    AssetIdentityCallerLocalTriggerError,
    insert_asset_identity,
    install_asset_identity_schema,
    is_valid_asset_id,
)
from library_manager.config import AppConfig
from library_manager.db.controlled_writer import ControlledSQLiteWriter
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.ingestion_preflight import IngestionPreflightService
from library_manager.ingestion_registration import (
    REGISTRATION_CONFIRMATION_TOKEN,
    ControlledFileRegistrationService,
    IngestionRegistrationRequest,
)


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class IngestionRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.tmp.name)
        self.root = self.repo_root / "ingest_root"
        self.confirmation = REGISTRATION_CONFIRMATION_TOKEN
        self.tok = self.confirmation
        self.root.mkdir()
        (self.root / "nested").mkdir()
        self._write_bytes("keep.jpg", b"keep-image-bytes")
        self._write_bytes("changed.jpg", b"changed-image-bytes")
        self._write_bytes("new_only.jpg", b"brand-new-image-bytes")
        self._write_bytes("nested/nested_keep.jpg", b"nested-image-bytes")
        self._write_bytes("unicode_ñ.jpg", b"unicode-image-bytes")
        self._write_bytes("unsupported.txt", b"plain text")
        self.db_path = self.repo_root / "fixture.sqlite"
        shutil.copy2(FIXTURE, self.db_path)
        self.config_path = self.repo_root / "config.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "database": {"production_path": str(self.db_path), "fixture_path": str(self.db_path)},
                    "paths": {"reports_dir": str(self.repo_root / "reports")},
                    "library_roots": [
                        {
                            "root_id": "ingest_root",
                            "name": "ingest_root",
                            "database_root_name": "ingest_root",
                            "path": str(self.root),
                            "role": "library",
                            "enabled": True,
                            "order": 0,
                        }
                    ],
                    "providers": [],
                }
            ),
            encoding="utf-8",
        )
        self.previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(self.config_path)
        self._seed_db()
        self._install_and_backfill_asset_identities()
        self.file_count_before = self._count("files")
        self.face_embeddings_before = self._count("face_embeddings")

    def tearDown(self) -> None:
        if self.previous_config is None:
            os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
        else:
            os.environ["LIBRARY_MANAGER_CONFIG"] = self.previous_config
        self.tmp.cleanup()

    def test_dry_run_default_and_api_surface_are_no_write(self) -> None:
        client = TestClient(create_app())
        with mock.patch.dict(os.environ, {ACKNOWLEDGEMENT_ENV_VAR: ACKNOWLEDGEMENT_VALUE}):
            response = client.post(
                "/ingestion/register?profile=fixture",
                json={
                    "root_id": "ingest_root",
                    "relative_path": "",
                    "recursive": True,
                    "compute_hashes": False,
                    "sample_limit": 5,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()["data"]
        self.assertFalse(payload["apply_requested"])
        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["database_written"])
        self.assertFalse(payload["applied_noop"])
        self.assertFalse(payload["write_transaction_executed"])
        self.assertTrue(payload["schema_compatible"])
        self.assertEqual(payload["proposed_insert_count"], 3)
        self.assertEqual(payload["inserted_count"], 0)
        self.assertEqual(self._count("files"), self.file_count_before)

    def test_service_apply_requires_nonempty_scope(self) -> None:
        result = self._service().register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                apply=True,
                confirmation_token=self.tok,
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        self.assertFalse(result["write_transaction_executed"])
        self.assertTrue(any("nonempty relative_path" in reason for reason in result["blocked_reasons"]))
        self.assertEqual(self._count("files"), self.file_count_before)

    def test_api_apply_requires_nonempty_scope(self) -> None:
        client = TestClient(create_app())
        with mock.patch.dict(os.environ, {ACKNOWLEDGEMENT_ENV_VAR: ACKNOWLEDGEMENT_VALUE}):
            response = client.post(
                "/ingestion/register?profile=fixture",
                json={
                    "root_id": "ingest_root",
                    "apply": True,
                    "confirmation_token": self.confirmation,
                },
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()["data"]
        self.assertEqual(payload["status"], "blocked")
        self.assertFalse(payload["database_written"])
        self.assertTrue(any("nonempty relative_path" in reason for reason in payload["blocked_reasons"]))

    def test_cli_apply_requires_nonempty_scope(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "tools" / "register_ingestion.py"),
                "--profile",
                "fixture",
                "--root-id",
                "ingest_root",
                "--apply",
                "--confirmation-token",
                self.confirmation,
                "--summary",
            ],
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "LIBRARY_MANAGER_CONFIG": str(self.config_path)},
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "blocked")
        self.assertFalse(payload["database_written"])
        self.assertTrue(any("nonempty relative_path" in reason for reason in payload["blocked_reasons"]))

    def test_apply_requires_exact_confirmation(self) -> None:
        result = self._service().register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                apply=True,
                confirmation_token="WRONG_TOKEN",
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["confirmation_valid"])
        self.assertFalse(result["database_written"])
        self.assertTrue(any("Confirmation token" in reason for reason in result["blocked_reasons"]))
        self.assertEqual(self._count("files"), self.file_count_before)

    def test_confirmation_without_apply_performs_no_writes(self) -> None:
        result = self._service().register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                confirmation_token=self.tok,
            )
        )
        self.assertTrue(result["confirmation_valid"])
        self.assertFalse(result["apply_requested"])
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["database_written"])
        self.assertEqual(result["proposed_insert_count"], 3)
        self.assertEqual(self._count("files"), self.file_count_before)

    def test_registration_preview_matches_preflight_for_same_request(self) -> None:
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            sample_limit=10,
        )
        preflight = IngestionPreflightService(ReadOnlySQLite(self.db_path), config=self._config()).preflight(
            request.to_preflight_request()
        )
        registration = self._service().register(request)
        self.assertEqual(registration["classification_counts"], preflight["classification_counts"])
        self.assertEqual(registration["proposed_insert_count"], preflight["proposed_new_count"])
        self.assertEqual(registration["sample_rows"], preflight["sample_rows"])

    def test_literal_underscore_scope_excludes_prefix_siblings_through_apply_recheck(self) -> None:
        self._write_bytes("120901_/inside.jpg", b"inside-literal-scope")
        self._write_bytes("120901A/outside-a.jpg", b"outside-prefix-a")
        self._write_bytes("1209011/outside-1.jpg", b"outside-prefix-1")
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="120901_",
            recursive=True,
            sample_limit=10,
        )
        preview = self._service().register(request)
        self.assertEqual(preview["proposed_insert_count"], 1)
        self.assertEqual({row["relative_path"] for row in preview["sample_rows"]}, {"120901_\\inside.jpg"})

        applied = self._service().register(
            IngestionRegistrationRequest(
                **{
                    **request.__dict__,
                    "apply": True,
                    "confirmation_token": self.tok,
                    "operation_id": "literal-scope-registration",
                }
            )
        )
        self.assertEqual(applied["inserted_count"], 1)
        self.assertTrue(applied["database_written"])
        self.assertEqual(self._count_where("files", "relative_path = '120901_\\inside.jpg'"), 1)
        self.assertEqual(self._count_where("files", "relative_path LIKE '120901A%'"), 0)
        self.assertEqual(self._count_where("files", "relative_path LIKE '1209011%'"), 0)

    def test_registration_inserts_only_new_supported_rows_and_preserves_existing_rows(self) -> None:
        before = self.file_count_before
        before_embeddings = self.face_embeddings_before
        result = self._service().register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                apply=True,
                confirmation_token=self.tok,
                requested_by="tester",
                reason="fixture smoke",
                source_type="manual",
                source_reference="fixture-batch-1",
                sample_limit=10,
            )
        )
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["confirmation_valid"])
        self.assertTrue(result["database_written"])
        self.assertFalse(result["applied_noop"])
        self.assertTrue(result["write_transaction_executed"])
        self.assertEqual(result["proposed_insert_count"], 1)
        self.assertEqual(result["inserted_count"], 1)
        self.assertEqual(len(result["inserted_file_ids"]), 1)
        self.assertEqual(len(result["inserted_asset_ids"]), 1)
        self.assertTrue(is_valid_asset_id(result["inserted_asset_ids"][0]))
        self.assertEqual(result["inserted_rows"][0]["asset_id"], result["inserted_asset_ids"][0])
        self.assertEqual(result["asset_identity_assignment_count"], 1)
        self.assertEqual(
            self._count_where(
                "asset_identities",
                f"file_id = {int(result['inserted_file_ids'][0])}",
            ),
            1,
        )
        self.assertEqual(result["requested_by"], "tester")
        self.assertEqual(result["reason"], "fixture smoke")
        self.assertEqual(result["source_type"], "manual")
        self.assertEqual(result["source_reference"], "fixture-batch-1")
        self.assertEqual(self._count("files"), before + 1)
        self.assertEqual(self._count("face_embeddings"), before_embeddings)
        self.assertEqual(self._count_where("files", "filename = 'changed.jpg'"), 1)
        self.assertEqual(self._count_where("files", "filename = 'keep.jpg'"), 1)
        self.assertEqual(self._count_where("files", "filename = 'unsupported.txt'"), 0)
        self.assertTrue(any(row["filename"] == "nested_keep.jpg" for row in result["inserted_rows"]))
        self.assertTrue(result["processing_gap_rows"])
        self.assertTrue(all("search_processing_status" in row for row in result["processing_gap_rows"]))
        self.assertTrue(all(row.get("needs_metadata") == 1 for row in result["processing_gap_rows"]))
        self.assertTrue(all("needs_face_embedding" in row and "needs_image_embedding" in row for row in result["processing_gap_rows"]))

    def test_rerunning_same_registration_inserts_zero_duplicates(self) -> None:
        first = self._service().register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                apply=True,
                confirmation_token=self.tok,
                sample_limit=10,
            )
        )
        second = self._service().register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                apply=True,
                confirmation_token=self.tok,
                sample_limit=10,
            )
        )
        self.assertEqual(first["inserted_count"], 1)
        self.assertEqual(second["inserted_count"], 0)
        self.assertTrue(second["applied_noop"])
        self.assertEqual(second["skipped_existing_count"], 1)
        self.assertEqual(second["skipped_rows"][0]["file_id"], first["inserted_file_ids"][0])
        self.assertEqual(second["skipped_rows"][0]["asset_id"], first["inserted_asset_ids"][0])
        self.assertEqual(second["asset_identity_rows"][0]["asset_id"], first["inserted_asset_ids"][0])
        self.assertEqual(second["proposed_insert_count"], 0)
        self.assertFalse(second["database_written"])
        self.assertFalse(second["dry_run"])
        self.assertFalse(second["write_transaction_executed"])
        self.assertTrue(second["read_only"])

    def test_legacy_missing_identity_blocks_apply_but_not_dry_run(self) -> None:
        legacy_path = self.root / "legacy_without_id.jpg"
        legacy_path.write_bytes(b"legacy-without-identity")
        stat = legacy_path.stat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            self._insert_file(
                conn,
                file_id=9901,
                path=legacy_path,
                relative_path="legacy_without_id.jpg",
                size_bytes=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                image_pixels=100,
                missing=False,
                filename=legacy_path.name,
                role="library",
                phase="unknown",
            )
            conn.commit()
        dry_run = self._service().register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="new_only.jpg",
            )
        )
        apply_result = self._service().register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="new_only.jpg",
                apply=True,
                confirmation_token=self.tok,
            )
        )
        self.assertFalse(dry_run["database_written"])
        self.assertTrue(dry_run["asset_identity_migration_required"])
        self.assertEqual(apply_result["status"], "blocked")
        self.assertFalse(apply_result["database_written"])
        self.assertFalse(apply_result["write_transaction_executed"])
        self.assertTrue(apply_result["asset_identity_migration_required"])
        self.assertTrue(
            any("migration required" in reason.lower() for reason in apply_result["blocked_reasons"])
        )
        self.assertEqual(self._count_where("files", "filename = 'new_only.jpg'"), 0)

    def test_caller_local_temp_trigger_guard_returns_structured_block(
        self,
    ) -> None:
        self._write_bytes(
            "nested/temp_trigger_guard.jpg",
            b"caller-local-temp-trigger-guard",
        )
        writer = mock.Mock()
        writer.apply_new_files.side_effect = (
            AssetIdentityCallerLocalTriggerError(
                "asset identity mutation requires identity-owned writes to "
                "be free of caller-local TEMP triggers; conflict_count=1"
            )
        )
        with mock.patch(
            "library_manager.ingestion_registration.ControlledSQLiteWriter",
            return_value=writer,
        ):
            result = self._service().register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                )
            )

        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        self.assertFalse(result["write_transaction_executed"])
        self.assertTrue(
            result["caller_local_temp_trigger_conflict"]
        )
        self.assertTrue(result["schema_compatible"])
        self.assertFalse(result["asset_identity_migration_required"])
        self.assertIn(
            "caller-local TEMP trigger",
            result["database_written_reason"],
        )
        self.assertEqual(self._count("files"), self.file_count_before)

    def test_configured_excluded_stage_blocks_registration_apply(self) -> None:
        self._write_bytes("excluded/new.jpg", b"excluded-new-image")
        payload = self._config().to_dict()
        payload["workflow_stages"] = [
            {
                "stage_key": "managed",
                "label": "Managed",
                "ownership": [
                    {"root_id": "ingest_root", "precedence": 10},
                ],
                "management_policy": "managed",
                "registration_policy": "discovery",
                "human_review_required": False,
                "allowed_destination_stages": ["excluded"],
            },
            {
                "stage_key": "excluded",
                "label": "Excluded",
                "ownership": [
                    {
                        "root_id": "ingest_root",
                        "path_prefix": "excluded",
                        "precedence": 100,
                    },
                ],
                "management_policy": "excluded",
                "registration_policy": "never",
                "human_review_required": True,
                "allowed_destination_stages": ["managed"],
            },
        ]
        service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=AppConfig.from_dict(payload),
        )
        preview = service.register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="excluded",
            )
        )
        result = service.register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="excluded",
                apply=True,
                confirmation_token=self.tok,
            )
        )
        self.assertFalse(preview["workflow_policy"]["explicit_registration_allowed"])
        self.assertFalse(preview["workflow_policy"]["automatic_discovery_allowed"])
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        self.assertFalse(result["write_transaction_executed"])
        self.assertTrue(
            any("workflow policy" in reason.lower() for reason in result["blocked_reasons"])
        )
        self.assertEqual(self._count_where("files", "filename = 'new.jpg'"), 0)

    def test_workflow_assessment_is_bounded_but_checks_rows_beyond_sample(self) -> None:
        payload = self._config().to_dict()
        payload["workflow_stages"] = [
            {
                "stage_key": "managed",
                "label": "Managed",
                "ownership": [{"root_id": "ingest_root", "precedence": 10}],
                "management_policy": "managed",
                "registration_policy": "discovery",
                "human_review_required": False,
                "allowed_destination_stages": ["excluded"],
            },
            {
                "stage_key": "excluded",
                "label": "Excluded",
                "ownership": [
                    {
                        "root_id": "ingest_root",
                        "path_prefix": "excluded",
                        "precedence": 100,
                    }
                ],
                "management_policy": "excluded",
                "registration_policy": "never",
                "human_review_required": True,
                "allowed_destination_stages": ["managed"],
            },
        ]
        service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=AppConfig.from_dict(payload),
        )
        assessment = service._workflow_registration_assessment(
            root_id="ingest_root",
            rows=[
                {"relative_path": "managed\\first.jpg"},
                {"relative_path": "excluded\\blocked.jpg"},
                {"relative_path": "managed\\last.jpg"},
            ],
            sample_limit=1,
        )
        self.assertFalse(assessment["explicit_registration_allowed"])
        self.assertEqual(assessment["blocked_count"], 1)
        self.assertEqual(len(assessment["rows"]), 1)
        self.assertEqual(len(assessment["blocked_reason_samples"]), 1)
        self.assertEqual(len(assessment["blocked_reasons"]), 1)
        self.assertTrue(assessment["samples_truncated"])

    def test_toctou_recheck_skips_rows_that_appeared_since_preview(self) -> None:
        service = self._service()
        inspection = service._inspect_scope(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                sample_limit=5,
            ).to_preflight_request()
        )
        self.assertEqual(inspection["public_result"]["proposed_new_count"], 1)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            cursor = conn.execute(
                """
                INSERT INTO files (
                    path, root_name, role, priority, phase, relative_path, parent_folder, top_folder,
                    filename, stem, extension, size_bytes, mtime_ns, first_seen, last_seen, last_changed,
                    missing, needs_metadata, needs_face_embedding, needs_image_embedding, needs_tag_normalization
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(self.root / "nested" / "nested_keep.jpg"),
                    "ingest_root",
                    "identity_registry",
                    1,
                    "unknown",
                    "nested\\nested_keep.jpg",
                    "nested",
                    "nested",
                    "nested_keep.jpg",
                    "nested_keep",
                    ".jpg",
                    self._file_stat("nested/nested_keep.jpg").st_size,
                    self._file_stat("nested/nested_keep.jpg").st_mtime_ns,
                    "2026-07-13T00:00:00Z",
                    "2026-07-13T00:00:00Z",
                    "2026-07-13T00:00:00Z",
                    0,
                    1,
                    0,
                    0,
                    1,
                ),
            )
            if cursor.lastrowid is None:
                raise AssertionError("TOCTOU fixture insert did not return file_id")
            insert_asset_identity(
                conn,
                int(cursor.lastrowid),
                assignment_source="synthetic_toctou_insert",
            )
            conn.commit()
        with unittest.mock.patch.object(service, "_inspect_scope", return_value=inspection):
            result = service.register(
                IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                apply=True,
                confirmation_token=self.tok,
                    sample_limit=5,
                )
            )
        self.assertEqual(result["status"], "partially_available")
        self.assertEqual(result["proposed_insert_count"], 1)
        self.assertEqual(result["inserted_count"], 0)
        self.assertEqual(result["skipped_existing_count"], 1)
        self.assertFalse(result["database_written"])
        self.assertFalse(result["dry_run"])
        self.assertTrue(result["applied_noop"])
        self.assertTrue(result["write_transaction_executed"])

    def test_changed_file_is_skipped_before_write(self) -> None:
        service = self._service()
        inspection = service._inspect_scope(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                sample_limit=5,
            ).to_preflight_request()
        )
        target = self.root / "nested" / "nested_keep.jpg"
        target.write_bytes(b"changed-after-preflight")
        with unittest.mock.patch.object(service, "_inspect_scope", return_value=inspection):
            result = service.register(
                IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                apply=True,
                confirmation_token=self.tok,
                sample_limit=5,
            )
        )
        self.assertEqual(result["status"], "partially_available")
        self.assertEqual(result["skipped_changed_count"], 1)
        self.assertEqual(result["skipped_missing_count"], 0)
        self.assertEqual(result["inserted_count"], 0)
        self.assertFalse(result["write_transaction_executed"])
        self.assertFalse(result["database_written"])
        self.assertFalse(result["dry_run"])
        self.assertTrue(result["applied_noop"])

    def test_missing_file_is_skipped_before_write(self) -> None:
        service = self._service()
        inspection = service._inspect_scope(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                sample_limit=5,
            ).to_preflight_request()
        )
        target = self.root / "nested" / "nested_keep.jpg"
        target.unlink()
        with unittest.mock.patch.object(service, "_inspect_scope", return_value=inspection):
            result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                    sample_limit=5,
                )
            )
        self.assertEqual(result["status"], "partially_available")
        self.assertEqual(result["skipped_missing_count"], 1)
        self.assertEqual(result["skipped_changed_count"], 0)
        self.assertEqual(result["inserted_count"], 0)
        self.assertFalse(result["write_transaction_executed"])
        self.assertFalse(result["database_written"])
        self.assertFalse(result["dry_run"])
        self.assertTrue(result["applied_noop"])

    def test_schema_guard_blocks_missing_required_column(self) -> None:
        tmp, db_path, _root, config_path = self._create_guard_fixture(missing_tag_normalization=True)
        previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
        try:
            service = ControlledFileRegistrationService(ReadOnlySQLite(db_path), config=None)
            result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                )
            )
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["database_written"])
            self.assertFalse(result["write_transaction_executed"])
            self.assertFalse(result["schema_compatible"])
            self.assertIn("needs_tag_normalization", result["missing_required_columns"])
        finally:
            if previous_config is None:
                os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
            else:
                os.environ["LIBRARY_MANAGER_CONFIG"] = previous_config
            tmp.cleanup()

    def test_schema_guard_blocks_incompatible_file_id_generation(self) -> None:
        tmp, db_path, _root, config_path = self._create_guard_fixture(bad_file_id=True)
        previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
        try:
            service = ControlledFileRegistrationService(ReadOnlySQLite(db_path), config=None)
            result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                )
            )
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["database_written"])
            self.assertFalse(result["write_transaction_executed"])
            self.assertFalse(result["schema_compatible"])
            self.assertFalse(result["file_id_generation_supported"])
            self.assertTrue(any(item.get("column") == "file_id" for item in result["incompatible_columns"]))
        finally:
            if previous_config is None:
                os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
            else:
                os.environ["LIBRARY_MANAGER_CONFIG"] = previous_config
            tmp.cleanup()

    def test_schema_guard_requires_true_file_id_rowid_alias(self) -> None:
        cases = (
            ("integer-primary-key-desc", "INTEGER PRIMARY KEY DESC", False),
            ("integer-affinity-primary-key", "INT PRIMARY KEY", False),
            ("without-rowid", "INTEGER PRIMARY KEY", True),
        )
        for label, declaration, without_rowid in cases:
            with self.subTest(label=label):
                tmp, db_path, _root, config_path = (
                    self._create_guard_fixture(
                        file_id_decl_override=declaration,
                        without_rowid=without_rowid,
                    )
                )
                previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
                os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
                try:
                    service = ControlledFileRegistrationService(
                        ReadOnlySQLite(db_path),
                        config=None,
                    )
                    result = service.register(
                        IngestionRegistrationRequest(
                            profile="fixture",
                            root_id="ingest_root",
                            relative_path="nested",
                            apply=True,
                            confirmation_token=self.tok,
                        )
                    )
                    self.assertEqual(result["status"], "blocked")
                    self.assertFalse(result["database_written"])
                    self.assertFalse(
                        result["write_transaction_executed"]
                    )
                    self.assertFalse(
                        result["file_id_generation_supported"]
                    )
                    self.assertTrue(
                        any(
                            item.get("column") == "file_id"
                            and "true rowid alias"
                            in str(item.get("reason"))
                            for item in result["incompatible_columns"]
                        )
                    )
                finally:
                    if previous_config is None:
                        os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
                    else:
                        os.environ[
                            "LIBRARY_MANAGER_CONFIG"
                        ] = previous_config
                    tmp.cleanup()

    def test_schema_guard_blocks_incompatible_default_behavior(self) -> None:
        tmp, db_path, _root, config_path = self._create_guard_fixture(bad_default_value=2)
        previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
        try:
            service = ControlledFileRegistrationService(ReadOnlySQLite(db_path), config=None)
            result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                )
            )
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["database_written"])
            self.assertFalse(result["write_transaction_executed"])
            self.assertFalse(result["schema_compatible"])
            self.assertTrue(result["incompatible_columns"])
        finally:
            if previous_config is None:
                os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
            else:
                os.environ["LIBRARY_MANAGER_CONFIG"] = previous_config
            tmp.cleanup()

    def test_schema_guard_handles_absent_files_table_structurally(self) -> None:
        tmp, db_path, _root, config_path = self._create_guard_fixture(include_files_table=False)
        previous_config = os.environ.get("LIBRARY_MANAGER_CONFIG")
        os.environ["LIBRARY_MANAGER_CONFIG"] = str(config_path)
        try:
            service = ControlledFileRegistrationService(ReadOnlySQLite(db_path), config=None)
            dry_run = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=False,
                )
            )
            apply_result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                )
            )
            self.assertFalse(dry_run["schema_compatible"])
            self.assertFalse(apply_result["schema_compatible"])
            self.assertFalse(apply_result["database_written"])
            self.assertEqual(apply_result["status"], "blocked")
            self.assertTrue(dry_run["missing_required_columns"])
            self.assertTrue(apply_result["missing_required_columns"])
            self.assertFalse(apply_result["file_id_generation_supported"])
        finally:
            if previous_config is None:
                os.environ.pop("LIBRARY_MANAGER_CONFIG", None)
            else:
                os.environ["LIBRARY_MANAGER_CONFIG"] = previous_config
            tmp.cleanup()

    def test_rolls_back_on_injected_failure(self) -> None:
        service = self._service()
        before = self.file_count_before
        original = service._shape_registration_row

        def flaky_shape(row, *, root, root_defaults, resolved_root_name):
            shaped = original(row, root=root, root_defaults=root_defaults, resolved_root_name=resolved_root_name)
            if shaped["filename"] == "nested_keep.jpg":
                shaped["path"] = None
            return shaped

        with mock.patch.object(service, "_shape_registration_row", side_effect=flaky_shape):
            with self.assertRaises(Exception):
                service.register(
                    IngestionRegistrationRequest(
                        profile="fixture",
                        root_id="ingest_root",
                        relative_path="nested",
                        apply=True,
                        confirmation_token=self.tok,
                    )
                )
        self.assertEqual(self._count("files"), before)

    def test_alias_root_id_uses_canonical_root_name(self) -> None:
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
                service = ControlledFileRegistrationService(ReadOnlySQLite(db_path), config=None)
                result = service.register(
                    IngestionRegistrationRequest(profile="fixture", root_id="ingest_alias", apply=False)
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
        finally:
            tmp.cleanup()

    def test_timing_and_query_diagnostics_are_returned(self) -> None:
        result = self._service().register(
            IngestionRegistrationRequest(profile="fixture", root_id="ingest_root", apply=False)
        )
        for key in ["total", "discovery", "database_lookup", "transaction"]:
            self.assertIn(key, result["timing_ms"])
        for key in [
            "preflight_path_lookup",
            "preflight_name_size_lookup",
            "preflight_hash_lookup",
            "preflight_missing_file",
            "preflight_total",
            "transaction_lookup",
            "transaction_insert",
            "transaction_total",
            "total",
        ]:
            self.assertIn(key, result["query_counts"])

    def test_absolute_paths_and_traversal_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            IngestionRegistrationRequest(profile="fixture", root_id="ingest_root", relative_path=r"C:\escape").normalized()
        with self.assertRaises(ValueError):
            IngestionRegistrationRequest(profile="fixture", root_id="ingest_root", relative_path="..\\escape").normalized()
        with self.assertRaises(ValueError):
            IngestionRegistrationRequest(profile="fixture", root_id="ingest_root", relative_path=r"\\server\share").normalized()

    def test_unconfigured_root_is_blocked(self) -> None:
        result = self._service().register(IngestionRegistrationRequest(profile="fixture", root_id="missing-root"))
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(any("not configured" in reason for reason in result["blocked_reasons"]))

    def test_unresolved_root_does_not_reach_registration_writer(self) -> None:
        config = AppConfig.from_dict(
            {
                "database": {"production_path": str(self.db_path), "fixture_path": str(self.db_path)},
                "library_roots": [
                    {
                        "root_id": "unmapped",
                        "name": "Unmapped",
                        "database_root_name": "ingest_rooot",
                        "path": str(self.repo_root / "unmapped"),
                        "enabled": True,
                    }
                ],
            }
        )
        service = ControlledFileRegistrationService(ReadOnlySQLite(self.db_path), config=config)
        with mock.patch.object(
            IngestionPreflightService,
            "_iter_discovered_files",
            side_effect=AssertionError("unproven root reached filesystem discovery"),
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError("unproven root reached registration writer"),
        ):
            result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="unmapped",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["validation_errors"][0]["code"], "unproven_database_root")
        self.assertFalse(result["database_written"])

    def test_filesystem_instability_blocks_apply_before_registration_writer(self) -> None:
        nested = self.root / "nested"
        moved = self.root / "nested_original"
        replaced = False

        def replace_scoped_root_before_open(
            _preflight_service: IngestionPreflightService,
            path: Path,
        ) -> None:
            nonlocal replaced
            if os.path.samefile(path, nested) and not replaced:
                replaced = True
                nested.rename(moved)
                nested.mkdir()
                (nested / "intruder.jpg").write_bytes(b"replacement-directory-content")

        with mock.patch.object(
            IngestionPreflightService,
            "_before_directory_open",
            new=replace_scoped_root_before_open,
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError("incomplete preflight reached registration writer"),
        ):
            result = self._service().register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                )
            )

        self.assertTrue(replaced)
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        self.assertFalse(result["discovery_complete"])
        self.assertTrue(
            any("lower bound" in reason.lower() for reason in result["blocked_reasons"])
        )

    def _service(self) -> ControlledFileRegistrationService:
        return ControlledFileRegistrationService(ReadOnlySQLite(self.db_path), config=self._config())

    def _config(self):
        payload = {
            "database": {"production_path": str(self.db_path), "fixture_path": str(self.db_path)},
            "paths": {"reports_dir": str(self.repo_root / "reports")},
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
        from library_manager.config import AppConfig

        return AppConfig.from_dict(payload)

    def _seed_db(self) -> None:
        keep_path = self.root / "keep.jpg"
        changed_path = self.root / "changed.jpg"
        unicode_path = self.root / "unicode_ñ.jpg"
        keep_stat = keep_path.stat()
        changed_stat = changed_path.stat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute(
                """
                INSERT OR REPLACE INTO roots (
                    root_name, path, role, priority, enabled, face_default,
                    build_identity_centroids, read_exif_tags, last_config_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("ingest_root", str(self.root), "identity_registry", 1, 1, 1, 1, 1, "2026-07-13T00:00:00Z"),
            )
            self._insert_file(
                conn,
                file_id=9001,
                path=keep_path,
                relative_path="keep.jpg",
                size_bytes=keep_stat.st_size,
                mtime_ns=keep_stat.st_mtime_ns,
                image_pixels=1_000,
                missing=False,
                filename="keep.jpg",
                role="identity_registry",
                phase="unknown",
            )
            self._insert_file(
                conn,
                file_id=9002,
                path=changed_path,
                relative_path="changed.jpg",
                size_bytes=max(1, changed_stat.st_size - 1),
                mtime_ns=max(1, changed_stat.st_mtime_ns - 1_000),
                image_pixels=1_000,
                missing=False,
                filename="changed.jpg",
                role="identity_registry",
                phase="unknown",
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
                    assignment_source="synthetic_registration_test_backfill",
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
        role: str,
        phase: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO files (
                file_id, path, root_name, role, priority, phase, relative_path, parent_folder, top_folder,
                filename, stem, extension, size_bytes, mtime_ns, width, height, image_pixels, ig_timestamp_ms,
                first_seen, last_seen, last_changed, missing, needs_metadata, needs_face_embedding,
                needs_image_embedding, needs_tag_normalization, read_error, face_status, face_count,
                primary_face_score, primary_face_area_ratio, primary_face_center_score, extra_face_count,
                face_processed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_id,
                str(path),
                "ingest_root",
                role,
                1,
                phase,
                relative_path,
                relative_path.rsplit("\\", 1)[0] if "\\" in relative_path else "ingest_root",
                relative_path.split("\\", 1)[0] if "\\" in relative_path else "_root",
                filename,
                Path(filename).stem,
                Path(filename).suffix.lower(),
                size_bytes,
                mtime_ns,
                None,
                None,
                image_pixels,
                None,
                "2026-07-13T00:00:00Z",
                "2026-07-13T00:00:00Z",
                "2026-07-13T00:00:00Z",
                int(missing),
                1,
                0,
                0,
                1,
                None,
                "face_found" if not missing else None,
                1 if not missing else None,
                None,
                None,
                None,
                0,
                None,
            ),
        )

    def _write_bytes(self, relative: str, payload: bytes) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    def _count(self, table: str) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def _count_where(self, table: str, predicate: str) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {predicate}").fetchone()[0])

    def _file_stat(self, relative: str):
        return (self.root / relative).stat()

    def _create_guard_fixture(
        self,
        *,
        include_files_table: bool = True,
        missing_tag_normalization: bool = False,
        bad_file_id: bool = False,
        bad_default_value: int | None = None,
        file_id_decl_override: str | None = None,
        without_rowid: bool = False,
    ):
        tmp = tempfile.TemporaryDirectory()
        repo_root = Path(tmp.name)
        root = repo_root / "ingest_root"
        (root / "nested").mkdir(parents=True)
        (root / "nested" / "new_only.jpg").write_bytes(b"guard-image-bytes")
        db_path = repo_root / "guard.sqlite"
        file_id_decl = (
            file_id_decl_override
            if file_id_decl_override is not None
            else (
                "TEXT PRIMARY KEY"
                if bad_file_id
                else "INTEGER PRIMARY KEY"
            )
        )
        files_table_suffix = " WITHOUT ROWID" if without_rowid else ""
        needs_metadata_default = bad_default_value if bad_default_value is not None else 0
        needs_tag_default = bad_default_value if bad_default_value is not None else 0
        needs_tag_column = "" if missing_tag_normalization else f", needs_tag_normalization INTEGER DEFAULT {needs_tag_default}"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE roots (
                    root_name TEXT PRIMARY KEY,
                    path TEXT,
                    role TEXT,
                    priority INTEGER,
                    enabled INTEGER,
                    face_default INTEGER,
                    build_identity_centroids INTEGER,
                    read_exif_tags INTEGER,
                    last_config_seen TEXT
                )
                """
            )
            if include_files_table:
                conn.execute(
                    f"""
                    CREATE TABLE files (
                        file_id {file_id_decl},
                        path TEXT NOT NULL,
                        root_name TEXT,
                        role TEXT,
                        priority INTEGER,
                        phase TEXT,
                        relative_path TEXT,
                        parent_folder TEXT,
                        top_folder TEXT,
                        filename TEXT,
                        stem TEXT,
                        extension TEXT,
                        size_bytes INTEGER,
                        mtime_ns INTEGER,
                        missing INTEGER DEFAULT 0,
                        needs_metadata INTEGER DEFAULT {needs_metadata_default},
                        needs_face_embedding INTEGER DEFAULT 0,
                        needs_image_embedding INTEGER DEFAULT 0
                        {needs_tag_column},
                        read_error TEXT,
                        face_status TEXT,
                        face_count INTEGER,
                        primary_face_score REAL,
                        primary_face_area_ratio REAL,
                        primary_face_center_score REAL,
                        extra_face_count INTEGER,
                        face_processed_at TEXT
                    ){files_table_suffix}
                    """
                )
            conn.execute(
                """
                INSERT INTO roots (
                    root_name, path, role, priority, enabled, face_default,
                    build_identity_centroids, read_exif_tags, last_config_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("ingest_root", str(root), "library", 0, 1, 1, 1, 1, "2026-07-13T00:00:00Z"),
            )
            conn.commit()
        config_path = repo_root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "database": {"production_path": str(db_path), "fixture_path": str(db_path)},
                    "paths": {"reports_dir": str(repo_root / "reports")},
                    "library_roots": [
                        {
                            "root_id": "ingest_root",
                            "name": "ingest_root",
                            "path": str(root),
                            "role": "library",
                            "enabled": True,
                            "order": 0,
                        }
                    ],
                    "providers": [],
                }
            ),
            encoding="utf-8",
        )
        return tmp, db_path, root, config_path


if __name__ == "__main__":
    unittest.main()
