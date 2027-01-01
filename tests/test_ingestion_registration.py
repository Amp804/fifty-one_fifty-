from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import copy
from dataclasses import replace
import io
import json
import os
import subprocess
import shutil
import sqlite3
import tempfile
import unittest
import unicodedata
from pathlib import Path
import sys
from time import perf_counter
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
from library_manager.db.controlled_writer import (
    ControlledSQLiteWriter,
    RegistrationDeadlineExceededError,
)
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.ingestion_preflight import (
    IngestionPreflightDeadlineExceededError,
    IngestionPreflightService,
)
from library_manager.path_identity import (
    canonical_absolute_path_key,
    canonicalize_relative_path,
)
from library_manager.ingestion_registration import (
    REGISTRATION_CONFIRMATION_TOKEN,
    REGISTRATION_OPERATION_ID_MAX_UTF8_BYTES,
    REGISTRATION_PREVIEW_DESCRIPTOR_VERSION,
    REGISTRATION_REASON_MAX_UTF8_BYTES,
    REGISTRATION_REPORT_FAILURE_EXIT_CODE,
    REGISTRATION_REQUESTED_BY_MAX_UTF8_BYTES,
    ControlledFileRegistrationService,
    IngestionRegistrationRequest,
    RegistrationReportPublicationError,
    discard_registration_report_reservation,
    preflight_registration_report,
    render_markdown,
    write_registration_report,
)
from library_manager.workflow_policy import WorkflowPolicyResolver


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "synthetic_library_fixture.sqlite"


class IngestionRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.tmp.name).resolve()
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
        self._ensure_asset_hashes_table()
        self.config_path = self.repo_root / "config.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "database": {
                        "production_path": str(
                            self.repo_root / "synthetic-production.sqlite"
                        ),
                        "fixture_path": str(self.db_path),
                    },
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
                "--preview-digest",
                "0" * 64,
                "--operation-id",
                "missing-scope-cli",
                "--requested-by",
                "test_operator",
                "--reason",
                "Verify missing scope blocks before writer.",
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
                operation_id="wrong-token-test",
                requested_by="test_operator",
                reason="Verify exact confirmation token.",
            )
        )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["confirmation_valid"])
        self.assertFalse(result["database_written"])
        self.assertTrue(any("Confirmation token" in reason for reason in result["blocked_reasons"]))
        self.assertEqual(self._count("files"), self.file_count_before)

    def test_preview_digest_is_required_and_must_match_before_writer(
        self,
    ) -> None:
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            operation_id="preview-binding-registration",
            requested_by="test_operator",
            reason="Verify preview-bound apply authorization.",
        )
        preview = self._service().register(request)
        self.assertEqual(len(preview["registration_preview_digest"]), 64)
        for digest in (None, "0" * 64):
            with self.subTest(digest=digest), mock.patch.object(
                ControlledSQLiteWriter,
                "apply_new_files",
                side_effect=AssertionError(
                    "unbound preview reached the writer"
                ),
            ):
                result = self._service().register(
                    replace(
                        request,
                        apply=True,
                        confirmation_token=self.tok,
                        preview_digest=digest,
                    )
                )
            self.assertEqual(result["status"], "blocked")
            self.assertTrue(result["confirmation_valid"])
            self.assertFalse(result["preview_digest_valid"])
            self.assertFalse(result["write_transaction_executed"])
            self.assertEqual(self._count("files"), self.file_count_before)

    def test_apply_requires_complete_operator_provenance_before_writer(
        self,
    ) -> None:
        complete = {
            "operation_id": "provenance-registration",
            "requested_by": "test_operator",
            "reason": "Verify mandatory apply provenance.",
        }
        for missing_field in complete:
            values = dict(complete)
            values[missing_field] = "   "
            with self.subTest(missing_field=missing_field), mock.patch.object(
                ControlledSQLiteWriter,
                "apply_new_files",
                side_effect=AssertionError(
                    "incomplete provenance reached the writer"
                ),
            ), self.assertRaisesRegex(
                ValueError,
                f"{missing_field} must not be empty or whitespace-only",
            ):
                self._service().register(
                    IngestionRegistrationRequest(
                        profile="fixture",
                        root_id="ingest_root",
                        relative_path="nested",
                        apply=True,
                        confirmation_token=self.tok,
                        **values,
                    )
                )
        dry_run = self._service().register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
            )
        )
        self.assertFalse(dry_run["apply_requested"])
        self.assertFalse(dry_run["apply_provenance_valid"])
        self.assertFalse(dry_run["database_written"])

    def test_every_complete_discovery_gate_blocks_before_writer(
        self,
    ) -> None:
        service = self._service()
        base_inspection = service._inspect_scope(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
            ).to_preflight_request()
        )
        mutations = {
            "scan_capped": {"scan_capped": True},
            "lower_bound": {"discovered_count_is_lower_bound": True},
            "threshold": {"would_exceed_threshold": True},
            "missing_assessment": {"missing_assessment_complete": False},
            "path_conflict": {"conflict_count": 1},
        }
        for label, changes in mutations.items():
            inspection = copy.deepcopy(base_inspection)
            inspection["public_result"].update(changes)
            with self.subTest(label=label), mock.patch.object(
                service,
                "_inspect_scope",
                return_value=inspection,
            ), mock.patch.object(
                ControlledSQLiteWriter,
                "apply_new_files",
                side_effect=AssertionError(
                    f"{label} gate reached the writer"
                ),
            ):
                result = service.register(
                    IngestionRegistrationRequest(
                        profile="fixture",
                        root_id="ingest_root",
                        relative_path="nested",
                        apply=True,
                        confirmation_token=self.tok,
                        operation_id=f"{label}-registration",
                        requested_by="test_operator",
                        reason=f"Verify {label} fail-closed gate.",
                    )
                )
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["write_transaction_executed"])
            self.assertFalse(result["database_written"])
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

    def test_canonical_unicode_database_alias_blocks_before_writer(
        self,
    ) -> None:
        self._write_bytes(
            "canonical/Caf\u00e9.jpg",
            b"canonical-unicode-candidate",
        )
        candidate = self.root / "canonical" / "Caf\u00e9.jpg"
        legacy_relative = (
            "canonical\\"
            + unicodedata.normalize("NFD", "Caf\u00e9.jpg")
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            self._insert_file(
                conn,
                file_id=9100,
                path=self.root / "legacy" / "decomposed.jpg",
                relative_path=legacy_relative,
                size_bytes=candidate.stat().st_size + 1,
                mtime_ns=candidate.stat().st_mtime_ns,
                image_pixels=1,
                missing=True,
                filename=unicodedata.normalize("NFD", "Caf\u00e9.jpg"),
                role="library",
                phase="unknown",
            )
            insert_asset_identity(
                conn,
                9100,
                assignment_source="canonical_alias_fixture",
            )
            conn.commit()

        with mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError(
                "canonical database alias reached the writer"
            ),
        ):
            result = self._register_preview_bound(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="canonical",
                    apply=True,
                    confirmation_token=self.tok,
                    operation_id="canonical-alias-registration",
                    requested_by="test_operator",
                    reason="Verify canonical path conflict enforcement.",
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["registration_conflict_count"], 1)
        self.assertEqual(result["proposed_insert_count"], 0)
        self.assertFalse(result["write_transaction_executed"])
        self.assertFalse(result["database_written"])
        self.assertEqual(
            self._count_where(
                "files",
                "relative_path = 'canonical\\Café.jpg'",
            ),
            0,
        )
        noncanonical_scope = unicodedata.normalize("NFD", "Caf\u00e9")
        with self.assertRaises(ValueError):
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path=noncanonical_scope,
            ).normalized()

    def test_unresolved_classification_blocks_complete_mixed_batch(
        self,
    ) -> None:
        self._write_bytes("ambiguous/safe.jpg", b"safe-new")
        self._write_bytes("ambiguous/twin.jpg", b"same-size")
        twin = self.root / "ambiguous" / "twin.jpg"
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            self._insert_file(
                conn,
                file_id=9101,
                path=self.root / "elsewhere" / "twin.jpg",
                relative_path="elsewhere\\twin.jpg",
                size_bytes=twin.stat().st_size,
                mtime_ns=twin.stat().st_mtime_ns,
                image_pixels=1,
                missing=False,
                filename="twin.jpg",
                role="library",
                phase="unknown",
            )
            insert_asset_identity(
                conn,
                9101,
                assignment_source="ambiguous_name_size_fixture",
            )
            conn.commit()

        with mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError(
                "unresolved classification reached the writer"
            ),
        ):
            result = self._service().register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="ambiguous",
                    apply=True,
                    confirmation_token=self.tok,
                    operation_id="unresolved-registration",
                    requested_by="test_operator",
                    reason="Verify unresolved classifications block the batch.",
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(
            result["registration_unresolved_classification_counts"],
            {"requires_hash_for_classification": 1},
        )
        self.assertEqual(result["proposed_insert_count"], 1)
        self.assertEqual(result["inserted_count"], 0)
        self.assertFalse(result["write_transaction_executed"])
        self.assertEqual(
            self._count_where(
                "files",
                "relative_path = 'ambiguous\\safe.jpg'",
            ),
            0,
        )

    def test_every_unresolved_classification_blocks_a_mixed_batch(
        self,
    ) -> None:
        self._write_bytes("classification/first.jpg", b"first")
        self._write_bytes("classification/second.jpg", b"second")
        service = self._service()
        inspection = service._inspect_scope(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="classification",
            ).to_preflight_request()
        )
        self.assertEqual(len(inspection["retained_rows"]), 2)
        for classification in (
            "changed_at_existing_path",
            "path_conflict",
            "possible_replacement",
            "requires_hash_for_classification",
            "unreadable",
        ):
            classified = copy.deepcopy(inspection)
            classified["retained_rows"][1]["classification"] = (
                classification
            )
            classified["retained_rows"][1]["reason"] = (
                f"Synthetic {classification} gate fixture."
            )
            with self.subTest(classification=classification), mock.patch.object(
                service,
                "_inspect_scope",
                return_value=classified,
            ), mock.patch.object(
                ControlledSQLiteWriter,
                "apply_new_files",
                side_effect=AssertionError(
                    "unresolved mixed batch reached the writer"
                ),
            ):
                result = service.register(
                    IngestionRegistrationRequest(
                        profile="fixture",
                        root_id="ingest_root",
                        relative_path="classification",
                        apply=True,
                        confirmation_token=self.tok,
                        operation_id=f"{classification}-gate",
                        requested_by="test_operator",
                        reason="Verify every unresolved classification gate.",
                    )
                )
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["inserted_count"], 0)
            self.assertFalse(result["write_transaction_executed"])
            self.assertEqual(
                result[
                    "registration_unresolved_classification_counts"
                ],
                {classification: 1},
            )
        self.assertEqual(
            self._count_where(
                "files",
                "relative_path LIKE 'classification\\%'",
            ),
            0,
        )

    def test_mixed_post_preflight_change_blocks_every_candidate(
        self,
    ) -> None:
        self._write_bytes("unstable/safe.jpg", b"stable-candidate")
        self._write_bytes("unstable/changed.jpg", b"change-candidate")
        service = self._service()
        inspection = service._inspect_scope(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="unstable",
            ).to_preflight_request()
        )
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="unstable",
            apply=True,
            confirmation_token=self.tok,
            operation_id="unstable-registration",
            requested_by="test_operator",
            reason="Verify all-or-nothing filesystem revalidation.",
        )
        with mock.patch.object(service, "_inspect_scope", return_value=inspection):
            preview = service.register(
                replace(request, apply=False, confirmation_token=None)
            )
        (self.root / "unstable" / "changed.jpg").write_bytes(
            b"changed-after-complete-preflight"
        )
        with mock.patch.object(
            service,
            "_inspect_scope",
            return_value=inspection,
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError(
                "partially stable batch reached the writer"
            ),
        ):
            result = service.register(
                replace(
                    request,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["skipped_changed_count"], 1)
        self.assertEqual(result["inserted_count"], 0)
        self.assertFalse(result["write_transaction_executed"])
        self.assertFalse(result["applied_noop"])
        self.assertEqual(
            self._count_where(
                "files",
                "relative_path LIKE 'unstable\\%'",
            ),
            0,
        )

    def test_operator_evidence_reports_exact_ids_beyond_row_sample(
        self,
    ) -> None:
        for index in range(3):
            self._write_bytes(
                f"evidence/image_{index}.jpg",
                f"evidence-{index}".encode("ascii"),
            )
        result = self._register_preview_bound(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="evidence",
                apply=True,
                confirmation_token=self.tok,
                operation_id="evidence-registration",
                requested_by="test_operator",
                reason="Verify exact operator-retained evidence.",
                sample_limit=1,
            )
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["inserted_count"], 3)
        self.assertEqual(len(result["inserted_rows"]), 1)
        self.assertEqual(len(result["inserted_file_ids"]), 3)
        self.assertEqual(len(result["inserted_asset_ids"]), 3)
        self.assertEqual(result["asset_identity_row_count"], 3)
        self.assertEqual(len(result["asset_identity_rows"]), 1)
        self.assertTrue(result["asset_identity_rows_truncated"])
        with closing(sqlite3.connect(self.db_path)) as conn:
            persisted_pairs = conn.execute(
                """
                SELECT file_id, asset_id
                FROM asset_identities
                WHERE file_id IN (?, ?, ?)
                ORDER BY file_id
                """,
                tuple(result["inserted_file_ids"]),
            ).fetchall()
        self.assertEqual(
            persisted_pairs,
            list(
                zip(
                    result["inserted_file_ids"],
                    result["inserted_asset_ids"],
                    strict=True,
                )
            ),
        )
        self.assertEqual(result["audit_status"], "unavailable")
        self.assertIsNone(result["audit_record_id"])
        self._assert_no_private_keys(result)
        markdown = render_markdown(result)
        self.assertIn(
            f"inserted_file_ids: `{json.dumps(result['inserted_file_ids'])}`",
            markdown,
        )
        self.assertIn(
            f"inserted_asset_ids: `{json.dumps(result['inserted_asset_ids'])}`",
            markdown,
        )
        self.assertIn("audit_status: `unavailable`", markdown)
        self.assertIn("audit_record_id: `null`", markdown)
        for field_name in (
            "scan_capped",
            "discovered_count_is_lower_bound",
            "would_exceed_threshold",
            "missing_assessment_complete",
            "registration_unresolved_classification_count",
            "registration_path_identity.conflict_count",
        ):
            self.assertIn(f"- {field_name}: `", markdown)

    def test_registration_report_is_exclusive_and_reports_root_scoped(
        self,
    ) -> None:
        result = {
            "audit_record_id": None,
            "audit_status": "unavailable",
        }
        database_before = self.db_path.read_bytes()
        with self.assertRaises(ValueError):
            write_registration_report(
                result,
                self.db_path,
                "json",
            )
        self.assertEqual(self.db_path.read_bytes(), database_before)

        protected_source = self.root / "operator-report.json"
        protected_source.write_bytes(b"source-file")
        with self.assertRaises(ValueError):
            write_registration_report(
                result,
                protected_source,
                "json",
            )
        self.assertEqual(protected_source.read_bytes(), b"source-file")

        target = self.repo_root / "reports" / "registration" / "pilot.json"
        target.parent.mkdir(parents=True)
        rewritten_target = (
            str(target.parent) + "\\.\\silently-rewritten.json"
        )
        with self.assertRaises(ValueError):
            write_registration_report(
                result,
                rewritten_target,
                "json",
            )
        self.assertFalse(
            (target.parent / "silently-rewritten.json").exists()
        )
        written = write_registration_report(result, target, "json")
        self.assertEqual(written, target)
        self.assertTrue(target.is_file())
        with self.assertRaises(FileExistsError):
            write_registration_report(result, target, "json")

        alternate_stream = target.parent / "host:secret.json"
        with self.assertRaises(ValueError):
            write_registration_report(
                result,
                alternate_stream,
                "json",
            )
        self.assertFalse(os.path.lexists(alternate_stream))

    @unittest.skipUnless(os.name == "nt", "Windows junction behavior only")
    def test_registration_report_rejects_junction_before_any_write(
        self,
    ) -> None:
        reports_root = self.repo_root / "reports"
        reports_root.mkdir()
        redirect = reports_root / "redirect"
        completed = subprocess.run(
            [
                "cmd",
                "/c",
                "mklink",
                "/J",
                str(redirect),
                str(self.root),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            self.skipTest("Temporary Windows junction creation unavailable")
        escaped_parent = self.root / "created-by-report"
        try:
            with self.assertRaises(ValueError):
                write_registration_report(
                    {"audit_status": "unavailable"},
                    redirect / "evidence.json",
                    "json",
                )
            self.assertFalse((self.root / "evidence.json").exists())
            with self.assertRaises(ValueError):
                write_registration_report(
                    {"audit_status": "unavailable"},
                    redirect / "created-by-report" / "evidence.json",
                    "json",
                )
            self.assertFalse(escaped_parent.exists())
        finally:
            os.rmdir(redirect)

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

        applied = self._register_preview_bound(
            IngestionRegistrationRequest(
                **{
                    **request.__dict__,
                    "apply": True,
                    "confirmation_token": self.tok,
                    "operation_id": "literal-scope-registration",
                    "requested_by": "test_operator",
                    "reason": "Verify literal scoped registration.",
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
        before_existing = self._existing_registration_snapshot()
        result = self._register_preview_bound(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                apply=True,
                confirmation_token=self.tok,
                operation_id="new-only-registration",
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
        self.assertEqual(
            self._existing_registration_snapshot(),
            before_existing,
        )
        self.assertTrue(any(row["filename"] == "nested_keep.jpg" for row in result["inserted_rows"]))
        self.assertTrue(result["processing_gap_rows"])
        self.assertTrue(all("search_processing_status" in row for row in result["processing_gap_rows"]))
        self.assertTrue(all(row.get("needs_metadata") == 1 for row in result["processing_gap_rows"]))
        self.assertTrue(all("needs_face_embedding" in row and "needs_image_embedding" in row for row in result["processing_gap_rows"]))

    def test_post_commit_enrichment_failure_returns_authoritative_pairs(self) -> None:
        for index in range(3):
            self._write_bytes(
                f"enrichment/direct-{index}.jpg",
                f"direct-enrichment-{index}".encode(),
            )
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="enrichment",
            apply=True,
            confirmation_token=self.tok,
            operation_id="direct-enrichment-failure",
            requested_by="test_operator",
            reason="Preserve committed direct-service result.",
            sample_limit=1,
        )
        service = self._service()
        preview = service.register(replace(request, apply=False))
        with mock.patch.object(
            service,
            "_processing_gap_rows",
            side_effect=RuntimeError("sensitive injected detail"),
        ):
            result = service.register(
                replace(
                    request,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertTrue(result["database_written"])
        self.assertEqual(result["status"], "committed_with_enrichment_failure")
        self.assertEqual(result["enrichment_status"], "failed")
        self.assertEqual(
            result["enrichment_failure"]["code"],
            "post_commit_enrichment_failed",
        )
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertEqual(len(result["inserted_id_pairs"]), 3)
        self.assertEqual(
            [pair["file_id"] for pair in result["inserted_id_pairs"]],
            result["inserted_file_ids"],
        )
        self.assertEqual(
            [pair["asset_id"] for pair in result["inserted_id_pairs"]],
            result["inserted_asset_ids"],
        )
        self.assertEqual(result["rollback_status"], "not_applicable_after_commit")
        self.assertEqual(
            self._count_where("files", "relative_path LIKE 'enrichment\\direct-%'"),
            3,
        )

    def test_post_commit_summary_failure_still_returns_complete_pairs(self) -> None:
        self._write_bytes("summary-failure/new.jpg", b"summary-failure")
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="summary-failure",
            apply=True,
            confirmation_token=self.tok,
            operation_id="summary-enrichment-failure",
            requested_by="test_operator",
            reason="Preserve commit when summary construction fails.",
        )
        preview = self._service().register(replace(request, apply=False))
        service = self._service()
        with mock.patch.object(
            service,
            "_result_payload",
            side_effect=RuntimeError("sensitive summary detail"),
        ):
            result = service.register(
                replace(
                    request,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertTrue(result["database_written"])
        self.assertEqual(result["enrichment_status"], "failed")
        self.assertEqual(len(result["inserted_id_pairs"]), 1)
        self.assertNotIn("sensitive", json.dumps(result))

    def test_api_preserves_committed_result_after_enrichment_failure(self) -> None:
        for index in range(3):
            self._write_bytes(
                f"api-enrichment/new-{index}.jpg",
                f"api-enrichment-{index}".encode(),
            )
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="api-enrichment",
            operation_id="api-enrichment-failure",
            requested_by="api_operator",
            reason="Preserve committed API result.",
        )
        client = TestClient(create_app())
        request_payload = {
            "root_id": "ingest_root",
            "relative_path": "api-enrichment",
            "operation_id": request.operation_id,
            "requested_by": request.requested_by,
            "reason": request.reason,
            "sample_limit": 1,
        }
        with mock.patch.dict(
            os.environ,
            {ACKNOWLEDGEMENT_ENV_VAR: ACKNOWLEDGEMENT_VALUE},
        ):
            preview_response = client.post(
                "/ingestion/register?profile=fixture", json=request_payload
            )
        self.assertEqual(preview_response.status_code, 200)
        preview = preview_response.json()["data"]
        with mock.patch.dict(
            os.environ,
            {ACKNOWLEDGEMENT_ENV_VAR: ACKNOWLEDGEMENT_VALUE},
        ), mock.patch.object(
            ControlledFileRegistrationService,
            "_processing_gap_rows",
            side_effect=RuntimeError("sensitive api detail"),
        ):
            response = client.post(
                "/ingestion/register?profile=fixture",
                json={
                    **request_payload,
                    "apply": True,
                    "confirmation_token": self.tok,
                    "preview_digest": preview[
                        "registration_preview_digest"
                    ],
                },
            )
        self.assertEqual(response.status_code, 200)
        result = response.json()["data"]
        self.assertTrue(result["database_written"])
        self.assertEqual(result["enrichment_status"], "failed")
        self.assertEqual(len(result["inserted_id_pairs"]), 3)
        self.assertEqual(
            [pair["file_id"] for pair in result["inserted_id_pairs"]],
            result["inserted_file_ids"],
        )
        self.assertEqual(
            [pair["asset_id"] for pair in result["inserted_id_pairs"]],
            result["inserted_asset_ids"],
        )
        self.assertNotIn("sensitive", response.text)

    def test_rerunning_same_registration_inserts_zero_duplicates(self) -> None:
        first = self._register_preview_bound(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                apply=True,
                confirmation_token=self.tok,
                operation_id="rerun-registration",
                requested_by="test_operator",
                reason="Verify idempotent registration rerun.",
                sample_limit=10,
            )
        )
        second = self._register_preview_bound(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                apply=True,
                confirmation_token=self.tok,
                operation_id="rerun-registration",
                requested_by="test_operator",
                reason="Verify idempotent registration rerun.",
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
            result = self._register_preview_bound(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                    operation_id="temp-trigger-registration",
                    requested_by="test_operator",
                    reason="Verify caller-local TEMP trigger guard.",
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

    def test_legacy_preview_cannot_authorize_later_configured_policy(self) -> None:
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            operation_id="workflow-policy-change",
            requested_by="test_operator",
            reason="Bind complete workflow authorization state.",
        )
        legacy = self._service().register(request)
        payload = self._config().to_dict()
        payload["workflow_stages"] = [
            {
                "stage_key": "managed",
                "label": "Managed",
                "ownership": [
                    {"root_id": "ingest_root", "precedence": 10}
                ],
                "management_policy": "managed",
                "registration_policy": "discovery",
                "human_review_required": False,
                "allowed_destination_stages": [],
            }
        ]
        configured_service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path), config=AppConfig.from_dict(payload)
        )
        configured = configured_service.register(request)
        self.assertTrue(
            configured["workflow_policy"]["explicit_registration_allowed"]
        )
        self.assertNotEqual(
            legacy["registration_preview_digest"],
            configured["registration_preview_digest"],
        )
        self.assertNotIn("registration_preview_descriptor", configured)
        with mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError("stale workflow preview reached writer"),
        ):
            result = configured_service.register(
                replace(
                    request,
                    apply=True,
                    confirmation_token=self.tok,
                    preview_digest=legacy["registration_preview_digest"],
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["write_transaction_executed"])

    def test_workflow_policy_fingerprint_is_order_canonical(self) -> None:
        payload = self._config().to_dict()
        stage = {
            "stage_key": "managed",
            "label": "Managed",
            "ownership": [
                {
                    "root_id": "ingest_root",
                    "path_prefix": "nested",
                    "precedence": 20,
                },
                {"root_id": "ingest_root", "precedence": 10},
            ],
            "management_policy": "managed",
            "registration_policy": "discovery",
            "human_review_required": False,
            "allowed_destination_stages": [],
        }
        payload["workflow_stages"] = [stage]
        reversed_payload = copy.deepcopy(payload)
        reversed_payload["workflow_stages"][0]["ownership"].reverse()
        first = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path), config=AppConfig.from_dict(payload)
        )._normalized_workflow_policy_descriptor()
        second = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=AppConfig.from_dict(reversed_payload),
        )._normalized_workflow_policy_descriptor()
        self.assertEqual(first, second)

    def test_automatic_policy_and_root_default_changes_invalidate_digest(self) -> None:
        payload = self._config().to_dict()
        payload["workflow_stages"] = [
            {
                "stage_key": "managed",
                "label": "Managed",
                "ownership": [
                    {"root_id": "ingest_root", "precedence": 10}
                ],
                "management_policy": "managed",
                "registration_policy": "explicit_promotion",
                "human_review_required": True,
                "allowed_destination_stages": [],
            }
        ]
        explicit_service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path), config=AppConfig.from_dict(payload)
        )
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            operation_id="automatic-policy-change",
            requested_by="test_operator",
            reason="Bind automatic policy and root defaults.",
        )
        explicit = explicit_service.register(request)
        discovery_payload = copy.deepcopy(payload)
        discovery_payload["workflow_stages"][0][
            "registration_policy"
        ] = "discovery"
        discovery_payload["workflow_stages"][0][
            "human_review_required"
        ] = False
        discovery_service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=AppConfig.from_dict(discovery_payload),
        )
        discovery = discovery_service.register(request)
        self.assertTrue(
            explicit["workflow_policy"]["explicit_registration_allowed"]
        )
        self.assertFalse(
            explicit["workflow_policy"]["automatic_discovery_allowed"]
        )
        self.assertTrue(
            discovery["workflow_policy"]["explicit_registration_allowed"]
        )
        self.assertTrue(
            discovery["workflow_policy"]["automatic_discovery_allowed"]
        )
        self.assertNotEqual(
            explicit["registration_preview_digest"],
            discovery["registration_preview_digest"],
        )

        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE files SET role='changed_default', phase='review', "
                "priority=77 WHERE root_name='ingest_root'"
            )
            conn.commit()
        changed_defaults = discovery_service.register(request)
        self.assertNotEqual(
            discovery["registration_preview_digest"],
            changed_defaults["registration_preview_digest"],
        )
        with mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError("changed defaults reached writer"),
        ):
            blocked = discovery_service.register(
                replace(
                    request,
                    apply=True,
                    confirmation_token=self.tok,
                    preview_digest=discovery[
                        "registration_preview_digest"
                    ],
                )
            )
        self.assertEqual(blocked["status"], "blocked")
        self.assertFalse(blocked["write_transaction_executed"])

    def test_one_complete_workflow_resolution_change_invalidates_digest_with_same_aggregates(
        self,
    ) -> None:
        self._write_bytes("workflow-evidence/first.jpg", b"first")
        self._write_bytes("workflow-evidence/second.jpg", b"second")
        payload = self._config().to_dict()
        payload["workflow_stages"] = [
            {
                "stage_key": "managed",
                "label": "Managed",
                "ownership": [
                    {"root_id": "ingest_root", "precedence": 10}
                ],
                "management_policy": "managed",
                "registration_policy": "explicit_promotion",
                "human_review_required": True,
                "allowed_destination_stages": [],
            }
        ]
        service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=AppConfig.from_dict(payload),
        )
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="workflow-evidence",
            operation_id="workflow-resolution-evidence",
            requested_by="test_operator",
            reason="Bind every candidate workflow resolution.",
        )
        preview = service.register(request)
        self.assertTrue(
            preview["workflow_policy"]["explicit_registration_allowed"]
        )
        self.assertEqual(preview["workflow_policy"]["blocked_count"], 0)
        original_resolve = WorkflowPolicyResolver.resolve

        def changed_resolution(resolver, root_id, relative_path):
            resolution = original_resolve(resolver, root_id, relative_path)
            if str(relative_path).endswith("second.jpg"):
                return replace(resolution, label="Changed resolution evidence")
            return resolution

        with mock.patch.object(
            WorkflowPolicyResolver,
            "resolve",
            new=changed_resolution,
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "__init__",
            side_effect=AssertionError("stale workflow evidence opened writer"),
        ):
            result = service.register(
                replace(
                    request,
                    apply=True,
                    confirmation_token=self.tok,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertTrue(
            result["workflow_policy"]["explicit_registration_allowed"]
        )
        self.assertEqual(result["workflow_policy"]["blocked_count"], 0)
        self.assertFalse(result["preview_digest_valid"])
        self.assertFalse(result["write_transaction_executed"])


    def test_toctou_recheck_skips_rows_that_appeared_since_preview(self) -> None:
        service = self._service()
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            apply=True,
            confirmation_token=self.tok,
            operation_id="database-toctou-registration",
            requested_by="test_operator",
            reason="Verify transaction-time database recheck.",
            sample_limit=5,
        )
        preview = service.register(
            replace(request, apply=False, confirmation_token=None)
        )
        writer = ControlledSQLiteWriter(self.db_path)
        original_lookup = writer._lookup_existing_registration_paths
        reached_transaction = False

        def transaction_lookup(
            conn,
            root_name,
            rows,
            *,
            enforce_path_readiness,
            deadline=None,
        ):
            nonlocal reached_transaction
            reached_transaction = bool(conn.in_transaction)
            by_path, by_relative, conflicts, queries = original_lookup(
                conn,
                root_name,
                rows,
                enforce_path_readiness=enforce_path_readiness,
                deadline=deadline,
            )
            candidate = rows[0]
            existing = {
                "file_id": 987654,
                "asset_id": "94e964cb-c00d-46c7-96a0-402800bf3f64",
                "path": candidate["path"],
                "root_name": root_name,
                "relative_path": candidate["relative_path"],
            }
            by_path[canonical_absolute_path_key(candidate["path"])] = [existing]
            by_relative[
                canonicalize_relative_path(candidate["relative_path"]).identity_key
            ] = [existing]
            return by_path, by_relative, conflicts, queries

        with mock.patch.object(
            writer,
            "_lookup_existing_registration_paths",
            side_effect=transaction_lookup,
        ), mock.patch(
            "library_manager.ingestion_registration.ControlledSQLiteWriter",
            return_value=writer,
        ):
            result = service.register(
                replace(
                    request,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertTrue(reached_transaction)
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
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            apply=True,
            confirmation_token=self.tok,
            operation_id="changed-file-registration",
            requested_by="test_operator",
            reason="Verify changed file blocks the batch.",
            sample_limit=5,
        )
        with unittest.mock.patch.object(service, "_inspect_scope", return_value=inspection):
            preview = service.register(
                replace(request, apply=False, confirmation_token=None)
            )
        target = self.root / "nested" / "nested_keep.jpg"
        target.write_bytes(b"changed-after-preflight")
        with unittest.mock.patch.object(service, "_inspect_scope", return_value=inspection):
            result = service.register(
                replace(request, preview_digest=preview["registration_preview_digest"])
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["skipped_changed_count"], 1)
        self.assertEqual(result["skipped_missing_count"], 0)
        self.assertEqual(result["inserted_count"], 0)
        self.assertFalse(result["write_transaction_executed"])
        self.assertFalse(result["database_written"])
        self.assertFalse(result["dry_run"])
        self.assertFalse(result["applied_noop"])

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
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            apply=True,
            confirmation_token=self.tok,
            operation_id="missing-file-registration",
            requested_by="test_operator",
            reason="Verify missing file blocks the batch.",
            sample_limit=5,
        )
        with unittest.mock.patch.object(service, "_inspect_scope", return_value=inspection):
            preview = service.register(
                replace(request, apply=False, confirmation_token=None)
            )
        target = self.root / "nested" / "nested_keep.jpg"
        target.unlink()
        with unittest.mock.patch.object(service, "_inspect_scope", return_value=inspection):
            result = service.register(
                replace(request, preview_digest=preview["registration_preview_digest"])
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["skipped_missing_count"], 1)
        self.assertEqual(result["skipped_changed_count"], 0)
        self.assertEqual(result["inserted_count"], 0)
        self.assertFalse(result["write_transaction_executed"])
        self.assertFalse(result["database_written"])
        self.assertFalse(result["dry_run"])
        self.assertFalse(result["applied_noop"])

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

    def test_injected_invalid_writer_path_blocks_without_mutation(self) -> None:
        service = self._service()
        before = self.file_count_before
        original = service._shape_registration_row

        def flaky_shape(
            row,
            *,
            root,
            root_path,
            root_defaults,
            resolved_root_name,
        ):
            shaped = original(
                row,
                root=root,
                root_path=root_path,
                root_defaults=root_defaults,
                resolved_root_name=resolved_root_name,
            )
            if shaped["filename"] == "nested_keep.jpg":
                shaped["path"] = None
            return shaped

        with mock.patch.object(service, "_shape_registration_row", side_effect=flaky_shape):
            result = self._register_preview_bound(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                    operation_id="injected-failure-registration",
                    requested_by="test_operator",
                    reason="Verify injected writer failure rollback.",
                ),
                service=service,
            )
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["registration_conflict_count"], 1)
        self.assertFalse(result["database_written"])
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
                        "database": {
                            "production_path": str(Path(tmp.name) / "synthetic-production.sqlite"),
                            "fixture_path": str(db_path),
                        },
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

    def test_registration_scope_is_never_silently_rewritten(self) -> None:
        preserved = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path=" leading.jpg",
        ).normalized()
        self.assertEqual(preserved.relative_path, " leading.jpg")
        for supplied in (
            "trailing.jpg ",
            "folder\\.\\name.jpg",
            "folder\\\\name.jpg",
            "folder/name.jpg",
        ):
            with self.subTest(supplied=supplied), self.assertRaises(
                ValueError
            ):
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path=supplied,
                ).normalized()

    def test_registration_boolean_controls_require_actual_booleans(
        self,
    ) -> None:
        for field_name in (
            "apply",
            "recursive",
            "compute_hashes",
            "allow_large_scan",
        ):
            with self.subTest(field_name=field_name), self.assertRaises(
                ValueError
            ):
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    **{field_name: "false"},
                ).normalized()

    @unittest.skipUnless(os.name == "nt", "Windows short-path aliases only")
    def test_short_root_alias_uses_proven_resolved_root_for_apply(
        self,
    ) -> None:
        import ctypes

        get_short_path = ctypes.WinDLL(
            "kernel32",
            use_last_error=True,
        ).GetShortPathNameW
        get_short_path.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
        ]
        get_short_path.restype = ctypes.c_uint
        required = get_short_path(str(self.root), None, 0)
        if required <= 0:
            self.skipTest("Win32 short-path alias is unavailable")
        buffer = ctypes.create_unicode_buffer(required)
        written = get_short_path(str(self.root), buffer, required)
        if written <= 0 or written >= required:
            self.skipTest("Win32 short-path alias could not be retained")
        short_root = Path(buffer.value)
        if os.path.normcase(str(short_root)) == os.path.normcase(
            str(self.root)
        ):
            self.skipTest("8.3 aliases are disabled for the temporary root")

        config = AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(self.repo_root / "synthetic-production.sqlite"),
                    "fixture_path": str(self.db_path),
                },
                "paths": {
                    "reports_dir": str(self.repo_root / "reports"),
                },
                "library_roots": [
                    {
                        "root_id": "ingest_root",
                        "name": "ingest_root",
                        "database_root_name": "ingest_root",
                        "path": str(short_root),
                        "role": "library",
                        "enabled": True,
                        "order": 0,
                    }
                ],
                "providers": [],
            }
        )
        short_alias_service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=config,
        )
        result = self._register_preview_bound(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
                apply=True,
                confirmation_token=self.tok,
                operation_id="short-root-alias-registration",
                requested_by="test_operator",
                reason="Verify the proven resolved root is retained.",
            ),
            service=short_alias_service,
            preview_service=short_alias_service,
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["inserted_count"], 1)
        with closing(sqlite3.connect(self.db_path)) as conn:
            inserted_path = conn.execute(
                """
                SELECT path
                FROM files
                WHERE file_id = ?
                """,
                (result["inserted_file_ids"][0],),
            ).fetchone()[0]
        self.assertEqual(
            os.path.normcase(inserted_path),
            os.path.normcase(
                str(self.root.resolve() / "nested" / "nested_keep.jpg")
            ),
        )

    def test_unconfigured_root_is_blocked(self) -> None:
        result = self._service().register(IngestionRegistrationRequest(profile="fixture", root_id="missing-root"))
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(any("not configured" in reason for reason in result["blocked_reasons"]))

    def test_missing_configured_root_returns_block_without_writer(
        self,
    ) -> None:
        missing_root = self.repo_root / "missing-configured-root"
        config = AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(self.repo_root / "synthetic-production.sqlite"),
                    "fixture_path": str(self.db_path),
                },
                "paths": {
                    "reports_dir": str(self.repo_root / "reports"),
                },
                "library_roots": [
                    {
                        "root_id": "ingest_root",
                        "name": "ingest_root",
                        "database_root_name": "ingest_root",
                        "path": str(missing_root),
                        "role": "library",
                        "enabled": True,
                        "order": 0,
                    }
                ],
                "providers": [],
            }
        )
        with mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError(
                "missing configured root reached the writer"
            ),
        ):
            result = ControlledFileRegistrationService(
                ReadOnlySQLite(self.db_path),
                config=config,
            ).register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    apply=True,
                    confirmation_token=self.tok,
                    operation_id="missing-root-registration",
                    requested_by="test_operator",
                    reason="Verify missing roots fail closed.",
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["database_written"])
        self.assertFalse(result["write_transaction_executed"])
        self.assertTrue(
            any(
                "root" in reason.lower()
                for reason in result["blocked_reasons"]
            )
        )

    def test_unresolved_root_does_not_reach_registration_writer(self) -> None:
        config = AppConfig.from_dict(
            {
                "database": {
                    "production_path": str(self.repo_root / "synthetic-production.sqlite"),
                    "fixture_path": str(self.db_path),
                },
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

    def test_preview_descriptor_binds_each_request_option_and_provenance_field(
        self,
    ) -> None:
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            recursive=True,
            source_type="manual",
            source_reference="batch-a",
            compute_hashes=False,
            max_files=100,
            large_scan_threshold=100,
            allow_large_scan=False,
            sample_limit=5,
            operation_id="bound-operation",
            requested_by="operator-a",
            reason="Review one complete registration descriptor.",
        )
        preview = self._service().register(request)
        self.assertEqual(
            preview["registration_preview_descriptor_version"],
            REGISTRATION_PREVIEW_DESCRIPTOR_VERSION,
        )
        changes = {
            "profile": "production",
            "root_id": "missing-root",
            "relative_path": "missing-scope",
            "recursive": False,
            "source_type": "other",
            "source_reference": "batch-b",
            "compute_hashes": True,
            "max_files": 101,
            "large_scan_threshold": 101,
            "allow_large_scan": True,
            "sample_limit": 6,
            "operation_id": "bound-operation-b",
            "requested_by": "operator-b",
            "reason": "A different reviewed reason.",
        }
        for field_name, changed_value in changes.items():
            with self.subTest(field_name=field_name), mock.patch.object(
                ControlledSQLiteWriter,
                "apply_new_files",
                side_effect=AssertionError("changed descriptor reached writer"),
            ):
                result = self._service().register(
                    replace(
                        request,
                        apply=True,
                        confirmation_token=self.tok,
                        preview_digest=preview[
                            "registration_preview_digest"
                        ],
                        **{field_name: changed_value},
                    )
                )
            self.assertEqual(result["status"], "blocked")
            if field_name == "profile":
                self.assertEqual(
                    result["failure_code"],
                    "profile_database_mismatch",
                )
                continue
            self.assertFalse(result["preview_digest_valid"])
            self.assertTrue(
                any(
                    "preview digest" in reason.lower()
                    for reason in result["blocked_reasons"]
                )
            )

    def test_candidate_addition_and_removal_invalidate_preview(self) -> None:
        for mutation in ("addition", "removal"):
            with self.subTest(mutation=mutation):
                folder = f"candidate-{mutation}"
                first = self._write_bytes(f"{folder}/first.jpg", b"first")
                second = self._write_bytes(f"{folder}/second.jpg", b"second")
                request = IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path=folder,
                    operation_id=f"candidate-{mutation}",
                    requested_by="test_operator",
                    reason=f"Verify candidate {mutation} invalidation.",
                )
                preview = self._service().register(request)
                if mutation == "addition":
                    self._write_bytes(f"{folder}/third.jpg", b"third")
                else:
                    second.unlink()
                with mock.patch.object(
                    ControlledSQLiteWriter,
                    "apply_new_files",
                    side_effect=AssertionError("changed scope reached writer"),
                ):
                    result = self._service().register(
                        replace(
                            request,
                            apply=True,
                            confirmation_token=self.tok,
                            preview_digest=preview[
                                "registration_preview_digest"
                            ],
                        )
                    )
                self.assertEqual(result["status"], "blocked")
                self.assertFalse(result["preview_digest_valid"])
                self.assertTrue(first.exists())

    def test_candidate_file_replacement_invalidates_preview(self) -> None:
        path = self._write_bytes("replacement/image.jpg", b"original")
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="replacement",
            operation_id="candidate-replacement",
            requested_by="test_operator",
            reason="Verify candidate replacement invalidation.",
        )
        preview = self._service().register(request)
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(b"replaced")
        os.replace(replacement, path)
        with mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError("replaced candidate reached writer"),
        ):
            result = self._service().register(
                replace(
                    request,
                    apply=True,
                    confirmation_token=self.tok,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["preview_digest_valid"])

    def test_candidate_reordering_and_duplication_fail_closed(self) -> None:
        self._write_bytes("ordered/first.jpg", b"first")
        self._write_bytes("ordered/second.jpg", b"second")
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="ordered",
            operation_id="ordered-candidates",
            requested_by="test_operator",
            reason="Verify complete ordered candidate binding.",
        )
        service = self._service()
        preview = service.register(request)
        inspection = service._inspect_scope(request.to_preflight_request())
        variants = {}
        reordered = copy.deepcopy(inspection)
        reordered["retained_rows"].reverse()
        variants["reordered"] = reordered
        duplicated = copy.deepcopy(inspection)
        duplicated["retained_rows"].append(
            copy.deepcopy(duplicated["retained_rows"][0])
        )
        variants["duplicated"] = duplicated
        for variant_name, changed_inspection in variants.items():
            with self.subTest(variant_name=variant_name), mock.patch.object(
                service,
                "_inspect_scope",
                return_value=changed_inspection,
            ), mock.patch.object(
                ControlledSQLiteWriter,
                "apply_new_files",
                side_effect=AssertionError("changed candidate order reached writer"),
            ):
                result = service.register(
                    replace(
                        request,
                        apply=True,
                        confirmation_token=self.tok,
                        preview_digest=preview[
                            "registration_preview_digest"
                        ],
                    )
                )
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["preview_digest_valid"])

    def test_root_configuration_and_schema_readiness_changes_invalidate_preview(
        self,
    ) -> None:
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            operation_id="root-schema-binding",
            requested_by="test_operator",
            reason="Verify root and schema readiness binding.",
        )
        preview = self._service().register(request)
        payload = self._config().to_dict()
        payload["library_roots"][0]["order"] = 17
        changed_config_service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=AppConfig.from_dict(payload),
        )
        root_changed = changed_config_service.register(
            replace(
                request,
                apply=True,
                confirmation_token=self.tok,
                preview_digest=preview["registration_preview_digest"],
            )
        )
        self.assertFalse(root_changed["preview_digest_valid"])
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("CREATE TABLE preview_readiness_change (value INTEGER)")
            conn.commit()
        schema_changed = self._service().register(
            replace(
                request,
                apply=True,
                confirmation_token=self.tok,
                preview_digest=preview["registration_preview_digest"],
            )
        )
        self.assertEqual(schema_changed["status"], "blocked")
        self.assertFalse(schema_changed["preview_digest_valid"])

    def test_compatible_database_replacement_invalidates_preview_without_mutation(
        self,
    ) -> None:
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            operation_id="database-replacement",
            requested_by="test_operator",
            reason="Verify compatible database replacement detection.",
        )
        preview = self._service().register(request)
        replacement = self.repo_root / "compatible-replacement.sqlite"
        shutil.copy2(self.db_path, replacement)
        os.replace(replacement, self.db_path)
        before = self._count("files")
        with mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError("replaced database reached writer"),
        ):
            result = self._service().register(
                replace(
                    request,
                    apply=True,
                    confirmation_token=self.tok,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["preview_digest_valid"])
        self.assertEqual(self._count("files"), before)

    def test_case_variant_wal_sequence_change_rejects_stale_preview_end_to_end(
        self,
    ) -> None:
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            operation_id="wal-case-sequence",
            requested_by="test_operator",
            reason="Bind WAL-visible allocator evidence.",
        )
        preview = self._service().register(request)
        before = self._count("files")
        persistent = sqlite3.connect(self.db_path)
        try:
            persistent.execute("PRAGMA journal_mode=WAL")
            persistent.execute(
                "INSERT INTO sqlite_sequence(name, seq) VALUES ('FILES', 90000)"
            )
            persistent.commit()
            with mock.patch.object(
                ControlledSQLiteWriter,
                "__init__",
                side_effect=AssertionError("stale WAL preview opened writer"),
            ):
                result = self._service().register(
                    replace(
                        request,
                        apply=True,
                        confirmation_token=self.tok,
                        preview_digest=preview[
                            "registration_preview_digest"
                        ],
                    )
                )
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["preview_digest_valid"])
            self.assertFalse(result["write_transaction_executed"])
            self.assertEqual(result["inserted_file_ids"], [])
            self.assertEqual(result["inserted_asset_ids"], [])
            self.assertEqual(self._count("files"), before)
        finally:
            persistent.close()

    def test_hash_and_no_hash_same_stat_content_semantics_are_truthful(self) -> None:
        path = self._write_bytes("same-stat/image.jpg", b"AAAA")
        base_request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="same-stat",
            operation_id="same-stat-content",
            requested_by="test_operator",
            reason="Verify hash and no-hash content guarantees.",
        )
        no_hash_before = self._service().register(base_request)
        hash_before = self._service().register(
            replace(base_request, compute_hashes=True)
        )
        before = path.stat()
        path.write_bytes(b"BBBB")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        if (
            before.st_ino != after.st_ino
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            self.skipTest("filesystem cannot reproduce a same-stat in-place mutation")
        no_hash_after = self._service().register(base_request)
        hash_after = self._service().register(
            replace(base_request, compute_hashes=True)
        )
        self.assertEqual(
            no_hash_before["registration_preview_digest"],
            no_hash_after["registration_preview_digest"],
        )
        self.assertNotEqual(
            hash_before["registration_preview_digest"],
            hash_after["registration_preview_digest"],
        )
        self.assertNotIn("registration_preview_descriptor", hash_before)
        self.assertIn("registration_preview_descriptor_summary", hash_before)
        hash_apply = self._service().register(
            replace(
                base_request,
                compute_hashes=True,
                apply=True,
                confirmation_token=self.tok,
                preview_digest=hash_before["registration_preview_digest"],
            )
        )
        self.assertEqual(hash_apply["status"], "blocked")
        self.assertFalse(hash_apply["preview_digest_valid"])

    def test_provenance_types_controls_and_utf8_byte_limits(self) -> None:
        fields = {
            "operation_id": REGISTRATION_OPERATION_ID_MAX_UTF8_BYTES,
            "requested_by": REGISTRATION_REQUESTED_BY_MAX_UTF8_BYTES,
            "reason": REGISTRATION_REASON_MAX_UTF8_BYTES,
        }
        for field_name, limit in fields.items():
            for invalid in (
                123,
                "",
                "   ",
                "bad\x00value",
                "bad\nvalue",
                "\nbad",
                "bad\n",
                "\tbad",
                "bad\t",
                "\rbad",
                "bad\r",
                "bad\u0085value",
                "bad\u2028value",
                "bad\u2029value",
                "bad\u200bvalue",
                "bad\ufeffvalue",
            ):
                with self.subTest(field=field_name, invalid=invalid), self.assertRaises(ValueError):
                    IngestionRegistrationRequest(
                        **{field_name: invalid}
                    ).normalized()
            accepted = IngestionRegistrationRequest(
                **{field_name: "é" * (limit // 2)}
            ).normalized()
            self.assertEqual(
                len(getattr(accepted, field_name).encode("utf-8")),
                limit,
            )
            with self.assertRaises(ValueError):
                IngestionRegistrationRequest(
                    **{field_name: "é" * (limit // 2 + 1)}
                ).normalized()
        normalized = IngestionRegistrationRequest(
            operation_id="  cafe\u0301  "
        ).normalized()
        self.assertEqual(normalized.operation_id, "café")

    def test_database_target_classification_rejects_mismatches_and_aliases(
        self,
    ) -> None:
        fixture_count = self._count("files")
        base_payload = self._config().to_dict()
        base_payload["database"] = {
            "production_path": str(self.db_path),
            "fixture_path": str(
                self.repo_root / "synthetic-fixture-other.sqlite"
            ),
        }
        production_config = AppConfig.from_dict(base_payload)

        cases: list[tuple[str, Path, AppConfig]] = [
            ("exact", self.db_path, production_config),
        ]
        case_alias_payload = copy.deepcopy(base_payload)
        case_alias_payload["database"]["production_path"] = str(
            self.db_path
        ).upper().replace("\\", "/")
        cases.append(
            (
                "case_separator_alias",
                self.db_path,
                AppConfig.from_dict(case_alias_payload),
            )
        )
        filesystem_alias = self.repo_root / "production-hardlink.sqlite"
        try:
            os.link(self.db_path, filesystem_alias)
        except OSError:
            filesystem_alias = None
        if filesystem_alias is not None:
            cases.append(
                (
                    "filesystem_alias",
                    filesystem_alias,
                    production_config,
                )
            )

        for case_name, selected_path, config in cases:
            with self.subTest(case=case_name), mock.patch.object(
                ControlledSQLiteWriter,
                "__init__",
                side_effect=AssertionError("mismatch opened writer"),
            ), mock.patch.object(
                ControlledFileRegistrationService,
                "_schema_guard_snapshot",
                side_effect=AssertionError("mismatch scanned database schema"),
            ):
                result = ControlledFileRegistrationService(
                    ReadOnlySQLite(selected_path),
                    config=config,
                ).register(
                    IngestionRegistrationRequest(
                        profile="fixture",
                        root_id="ingest_root",
                    )
                )
            self.assertEqual(result["failure_code"], "profile_database_mismatch")
            self.assertFalse(result["database_written"])
            self.assertEqual(result["inserted_file_ids"], [])
            self.assertEqual(result["inserted_asset_ids"], [])
            self.assertEqual(self._count("files"), fixture_count)

        other_target = self._service().register(
            IngestionRegistrationRequest(
                profile="production",
                root_id="ingest_root",
            )
        )
        self.assertEqual(
            other_target["failure_code"],
            "profile_database_mismatch",
        )
        with self.assertRaises(ValueError):
            self._service().register(
                IngestionRegistrationRequest(
                    profile="development",
                    root_id="ingest_root",
                )
            )

        valid_fixture = self._service().register(
            IngestionRegistrationRequest(
                profile="fixture",
                root_id="ingest_root",
                relative_path="nested",
            )
        )
        self.assertIn("registration_preview_digest", valid_fixture)
        valid_production = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=production_config,
        ).register(
            IngestionRegistrationRequest(
                profile="production",
                root_id="ingest_root",
                relative_path="nested",
                compute_hashes=True,
            )
        )
        self.assertIn("registration_preview_digest", valid_production)
        self.assertTrue(
            valid_production["registration_database_target"][
                "is_production_target"
            ]
        )

    def test_resolved_production_database_symlink_is_rejected_before_scope_and_redacted(
        self,
    ) -> None:
        alias = self.repo_root / "resolved-production-alias.sqlite"
        try:
            alias.symlink_to(self.db_path)
        except OSError as exc:
            if os.name != "nt":
                self.skipTest(
                    "Temporary file symlink creation is unavailable on this "
                    f"platform: {exc}"
                )
            junction = self.repo_root.parent / (
                self.repo_root.name + "-database-alias-junction"
            )
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction), str(self.repo_root)],
                capture_output=True,
                text=True,
                check=False,
            )
            if completed.returncode != 0:
                self.skipTest(
                    "Temporary file symlink and directory junction creation "
                    "are unavailable on this platform."
                )
            self.addCleanup(
                lambda: os.rmdir(junction)
                if os.path.lexists(junction)
                else None
            )
            alias = junction / self.db_path.name
        self.assertEqual(
            alias.resolve(strict=True),
            self.db_path.resolve(strict=True),
        )
        payload = self._config().to_dict()
        payload["database"] = {
            "production_path": str(self.db_path),
            "fixture_path": str(self.repo_root / "other-fixture.sqlite"),
        }
        before = self._count("files")
        service = ControlledFileRegistrationService(
            ReadOnlySQLite(alias),
            config=AppConfig.from_dict(payload),
        )
        with mock.patch.object(
            service,
            "_inspect_scope",
            side_effect=AssertionError("resolved alias reached scope inspection"),
        ), mock.patch.object(
            IngestionPreflightService,
            "_hash_stable_file",
            side_effect=AssertionError("resolved alias reached hashing"),
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "__init__",
            side_effect=AssertionError("resolved alias opened writer"),
        ):
            result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    compute_hashes=True,
                )
            )
        self.assertEqual(result["failure_code"], "profile_database_mismatch")
        self.assertEqual(
            result["preview"]["registration_database_target"],
            {
                "classification_version": "registration-database-target.v1",
                "requested_profile": "fixture",
                "target_kind": "production",
                "is_production_target": True,
                "profile_database_match": False,
                "match_basis": "canonical_path",
            },
        )
        self.assertEqual(result["inserted_file_ids"], [])
        self.assertEqual(result["inserted_asset_ids"], [])
        self.assertEqual(self._count("files"), before)
        public_text = repr(result)
        self.assertNotIn(str(self.db_path), public_text)
        self.assertNotIn(str(alias), public_text)

    def test_cli_and_api_reject_profile_database_mismatch(self) -> None:
        import tools.register_ingestion as register_cli

        payload = self._config().to_dict()
        payload["database"] = {
            "production_path": str(self.db_path),
            "fixture_path": str(self.db_path),
        }
        mismatched_config = AppConfig.from_dict(payload)
        stdout = io.StringIO()
        with mock.patch.object(
            register_cli,
            "load_config",
            return_value=mismatched_config,
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "__init__",
            side_effect=AssertionError("CLI mismatch opened writer"),
        ), redirect_stdout(stdout):
            exit_code = register_cli.main(
                [
                    "--profile",
                    "fixture",
                    "--db-path",
                    str(self.db_path),
                    "--root-id",
                    "ingest_root",
                ]
            )
        self.assertEqual(exit_code, 0)
        self.assertEqual(
            json.loads(stdout.getvalue())["failure_code"],
            "profile_database_mismatch",
        )

        client = TestClient(create_app())
        with mock.patch(
            "library_manager.api.ingestion.load_config",
            return_value=mismatched_config,
        ), mock.patch(
            "library_manager.api.ingestion.get_db",
            return_value=ReadOnlySQLite(self.db_path),
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "__init__",
            side_effect=AssertionError("API mismatch opened writer"),
        ), mock.patch.dict(
            os.environ,
            {ACKNOWLEDGEMENT_ENV_VAR: ACKNOWLEDGEMENT_VALUE},
        ):
            response = client.post(
                "/ingestion/register?profile=fixture",
                json={"root_id": "ingest_root"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["data"]["failure_code"],
            "profile_database_mismatch",
        )

    def test_registration_deadline_stage_failures_are_structured_before_writer(
        self,
    ) -> None:
        self._write_bytes("deadline-preflight/new.jpg", b"deadline")
        before = self._count("files")
        preflight_stages = (
            ("discovery_entry", False),
            ("filesystem_stat_iteration", False),
            ("preflight_path_database_batch", False),
            ("preflight_hash_chunk", True),
        )
        for stage, compute_hashes in preflight_stages:
            def hook(_service, observed_stage: str) -> None:
                if observed_stage == stage:
                    raise IngestionPreflightDeadlineExceededError(stage)

            with self.subTest(stage=stage), mock.patch.object(
                IngestionPreflightService,
                "_deadline_check_hook",
                new=hook,
            ), mock.patch.object(
                ControlledSQLiteWriter,
                "__init__",
                side_effect=AssertionError("preflight timeout opened writer"),
            ):
                result = self._service().register(
                    IngestionRegistrationRequest(
                        profile="fixture",
                        root_id="ingest_root",
                        relative_path="deadline-preflight",
                        compute_hashes=compute_hashes,
                        apply=True,
                    )
                )
            self.assertIn("failure_stage", result, stage)
            self.assertEqual(result["failure_stage"], stage)
            self.assertFalse(result["write_transaction_executed"])
            self.assertEqual(result["inserted_file_ids"], [])
            self.assertEqual(result["inserted_asset_ids"], [])
            self.assertEqual(self._count("files"), before)

        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            operation_id="deadline-stage-matrix",
            requested_by="test_operator",
            reason="Exercise bounded registration stage timeouts.",
        )
        preview = self._service().register(request)
        for stage in ("workflow_resolution", "preview_descriptor"):
            service = self._service()

            def deadline_check(_deadline, observed_stage: str) -> None:
                if observed_stage == stage:
                    raise RegistrationDeadlineExceededError(stage)

            with self.subTest(stage=stage), mock.patch.object(
                service,
                "_assert_apply_deadline",
                side_effect=deadline_check,
            ), mock.patch.object(
                ControlledSQLiteWriter,
                "__init__",
                side_effect=AssertionError("registration timeout opened writer"),
            ):
                result = service.register(request)
            self.assertEqual(result["failure_stage"], stage)
            self.assertEqual(result["inserted_file_ids"], [])
            self.assertEqual(result["inserted_asset_ids"], [])
            self.assertEqual(self._count("files"), before)

        hash_service = self._service()

        def hash_deadline(_deadline, observed_stage: str) -> None:
            if observed_stage == "preview_hash_read":
                raise RegistrationDeadlineExceededError(observed_stage)

        with mock.patch.object(
            hash_service,
            "_assert_apply_deadline",
            side_effect=hash_deadline,
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "__init__",
            side_effect=AssertionError("preview hash timeout opened writer"),
        ):
            hash_result = hash_service.register(
                replace(
                    request,
                    relative_path="deadline-preflight",
                    compute_hashes=True,
                )
            )
        self.assertEqual(hash_result["failure_stage"], "preview_hash_read")
        self.assertEqual(hash_result["inserted_file_ids"], [])
        self.assertEqual(hash_result["inserted_asset_ids"], [])
        self.assertEqual(self._count("files"), before)

        service = self._service()

        def final_deadline(_deadline, observed_stage: str) -> None:
            if observed_stage == "final_revalidation":
                raise RegistrationDeadlineExceededError(observed_stage)

        with mock.patch.object(
            service,
            "_assert_apply_deadline",
            side_effect=final_deadline,
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "__init__",
            side_effect=AssertionError("final timeout opened writer"),
        ):
            final_result = service.register(
                replace(
                    request,
                    apply=True,
                    confirmation_token=self.tok,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertEqual(final_result["failure_stage"], "final_revalidation")
        self.assertEqual(final_result["inserted_file_ids"], [])
        self.assertEqual(final_result["inserted_asset_ids"], [])
        self.assertEqual(self._count("files"), before)

    def test_real_directory_iterator_deadline_stops_bounded_prefix_before_io(
        self,
    ) -> None:
        clock_state = {"value": 0.0}
        discovered_root = self.root / "nested"

        class AdvancingScandir:
            def __init__(self, count: int):
                self.remaining = count
                self.consumed = 0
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
                    path=str(discovered_root / f"entry-{self.consumed}.jpg"),
                )

        iterator = AdvancingScandir(10)
        service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=self._config(),
            clock=lambda: clock_state["value"],
        )
        with mock.patch(
            "library_manager.ingestion_registration.REGISTRATION_APPLY_DEADLINE_SECONDS",
            3.0,
        ), mock.patch(
            "library_manager.ingestion_preflight.os.scandir",
            return_value=iterator,
        ), mock.patch.object(
            IngestionPreflightService,
            "_hash_stable_file",
            side_effect=AssertionError("expired enumeration reached hashing"),
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "__init__",
            side_effect=AssertionError("expired enumeration opened writer"),
        ):
            result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    compute_hashes=True,
                    apply=True,
                )
            )
        self.assertEqual(result["failure_stage"], "directory_enumeration")
        self.assertEqual(result["failure_code"], "registration_deadline_exceeded")
        self.assertEqual(result["inserted_file_ids"], [])
        self.assertEqual(result["inserted_asset_ids"], [])
        self.assertEqual(iterator.consumed, 3)
        self.assertEqual(iterator.remaining, 7)
        self.assertTrue(iterator.closed)

    def test_real_workload_iterator_deadline_stops_bounded_prefix_before_hashing(
        self,
    ) -> None:
        clock_state = {"value": 0.0}

        class AdvancingRows:
            def __init__(self, count: int):
                self.remaining = count
                self.consumed = 0

            def __iter__(self):
                return self

            def __next__(self):
                if self.remaining == 0:
                    raise StopIteration
                self.remaining -= 1
                self.consumed += 1
                clock_state["value"] += 1.0
                return {"classification": "new", "size_bytes": 1}

        rows = AdvancingRows(10)
        service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=self._config(),
            clock=lambda: clock_state["value"],
        )

        def inspect_scope(_request, *, deadline, pre_hash_guard):
            self.assertIsNotNone(deadline)
            self.assertIsNotNone(pre_hash_guard)
            pre_hash_guard(rows)
            raise AssertionError("expired workload iteration completed")

        with mock.patch(
            "library_manager.ingestion_registration.REGISTRATION_APPLY_DEADLINE_SECONDS",
            3.0,
        ), mock.patch.object(
            service,
            "_inspect_scope",
            side_effect=inspect_scope,
        ), mock.patch.object(
            IngestionPreflightService,
            "_hash_stable_file",
            side_effect=AssertionError("expired workload reached hashing"),
        ), mock.patch.object(
            ControlledSQLiteWriter,
            "__init__",
            side_effect=AssertionError("expired workload opened writer"),
        ):
            result = service.register(
                IngestionRegistrationRequest(
                    profile="fixture",
                    root_id="ingest_root",
                    relative_path="nested",
                    compute_hashes=True,
                    apply=True,
                )
            )
        self.assertEqual(result["failure_stage"], "workload_estimation")
        self.assertEqual(result["failure_code"], "registration_deadline_exceeded")
        self.assertEqual(result["inserted_file_ids"], [])
        self.assertEqual(result["inserted_asset_ids"], [])
        self.assertEqual(rows.consumed, 3)
        self.assertEqual(rows.remaining, 7)

    def test_real_writer_lock_deadline_returns_structured_zero_id_result(
        self,
    ) -> None:
        self._write_bytes("deadline-lock/new.jpg", b"deadline-lock")
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="deadline-lock",
            operation_id="real-writer-lock-deadline",
            requested_by="test_operator",
            reason="Prove real SQLite lock waiting is deadline bounded.",
        )
        before = self._count("files")
        blocker = sqlite3.connect(self.db_path)
        blocker.execute("BEGIN IMMEDIATE")
        try:
            with mock.patch(
                "library_manager.ingestion_registration.REGISTRATION_APPLY_DEADLINE_SECONDS",
                1.0,
            ):
                preview = self._service().register(request)
                started = perf_counter()
                result = self._service().register(
                    replace(
                        request,
                        apply=True,
                        confirmation_token=self.tok,
                        preview_digest=preview["registration_preview_digest"],
                    )
                )
                elapsed = perf_counter() - started
        finally:
            blocker.rollback()
            blocker.close()
        self.assertEqual(result["failure_code"], "registration_deadline_exceeded")
        self.assertEqual(result["failure_stage"], "writer_lock_wait")
        self.assertEqual(result["inserted_file_ids"], [])
        self.assertEqual(result["inserted_asset_ids"], [])
        self.assertFalse(result["database_written"])
        self.assertLess(elapsed, 2.0)
        self.assertEqual(self._count("files"), before)

    def test_apply_workload_limits_and_production_hash_requirement(self) -> None:
        service = self._service()
        request = IngestionRegistrationRequest(profile="fixture")
        at_limit = service._registration_apply_workload(
            request,
            [{"size_bytes": 10 * 1024 * 1024 * 1024}],
        )
        over_limit = service._registration_apply_workload(
            request,
            [{"size_bytes": 10 * 1024 * 1024 * 1024 + 1}],
        )
        self.assertTrue(at_limit["within_source_byte_limit"])
        self.assertFalse(over_limit["within_source_byte_limit"])
        candidate_limit = service._registration_apply_workload(
            request,
            [{"size_bytes": 0} for _ in range(1000)],
        )
        self.assertTrue(candidate_limit["within_candidate_limit"])
        self.assertEqual(candidate_limit["candidate_count"], 1000)
        self.assertEqual(
            set(candidate_limit),
            {
                "candidate_count",
                "aggregate_source_bytes",
                "hash_passes",
                "estimated_hash_bytes",
                "candidate_limit",
                "source_byte_limit",
                "deadline_seconds",
                "invalid_size_count",
                "within_candidate_limit",
                "within_source_byte_limit",
                "production_hash_requirement_satisfied",
            },
        )

        production = IngestionRegistrationRequest(
            profile="production",
            root_id="ingest_root",
            relative_path="nested",
            operation_id="production-hash-required",
            requested_by="test_operator",
            reason="Require exact hashes for production apply.",
        )
        production_config_payload = self._config().to_dict()
        production_config_payload["database"] = {
            "production_path": str(self.db_path),
            "fixture_path": str(
                self.repo_root / "synthetic-fixture-other.sqlite"
            ),
        }
        production_service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=AppConfig.from_dict(production_config_payload),
        )
        preview = production_service.register(production)
        with mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError("hashless production apply reached writer"),
        ):
            result = production_service.register(
                replace(
                    production,
                    apply=True,
                    confirmation_token=self.tok,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(
            any("compute_hashes=true" in reason for reason in result["blocked_reasons"])
        )

    def test_candidate_and_byte_bounds_block_before_writer(self) -> None:
        for index in range(1001):
            self._write_bytes(f"bounded/image_{index:04d}.jpg", b"x")
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="bounded",
            compute_hashes=True,
            operation_id="candidate-bound",
            requested_by="test_operator",
            reason="Verify candidate workload bound.",
        )
        with mock.patch.object(
            IngestionPreflightService,
            "_hash_stable_file",
            side_effect=AssertionError("over-limit scope was hashed"),
        ):
            preview = self._service().register(request)
        self.assertEqual(
            preview["registration_apply_workload"]["candidate_count"], 1001
        )
        with mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError("oversized candidate batch reached writer"),
        ):
            result = self._service().register(
                replace(
                    request,
                    apply=True,
                    confirmation_token=self.tok,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["write_transaction_executed"])

        stable_over_bytes = {
            **preview["registration_apply_workload"],
            "candidate_count": 1,
            "aggregate_source_bytes": 10 * 1024 * 1024 * 1024 + 1,
            "within_candidate_limit": True,
            "within_source_byte_limit": False,
        }
        byte_request = replace(request, relative_path="nested")
        byte_service = self._service()
        with mock.patch.object(
            byte_service,
            "_registration_apply_workload",
            return_value=stable_over_bytes,
        ):
            byte_preview = byte_service.register(byte_request)
            with mock.patch.object(
                ControlledSQLiteWriter,
                "apply_new_files",
                side_effect=AssertionError("oversized byte batch reached writer"),
            ):
                byte_result = byte_service.register(
                    replace(
                        byte_request,
                        apply=True,
                        confirmation_token=self.tok,
                        preview_digest=byte_preview[
                            "registration_preview_digest"
                        ],
                    )
                )
        self.assertEqual(byte_result["status"], "blocked")

    def test_deadline_expiry_before_writer_is_structured(self) -> None:
        request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="nested",
            operation_id="deadline-before-writer",
            requested_by="test_operator",
            reason="Verify pretransaction deadline.",
        )
        preview = self._service().register(request)
        clock_calls = 0

        def expired_clock():
            nonlocal clock_calls
            clock_calls += 1
            return 0.0 if clock_calls == 1 else 901.0

        service = ControlledFileRegistrationService(
            ReadOnlySQLite(self.db_path),
            config=self._config(),
            clock=expired_clock,
        )
        with mock.patch.object(
            ControlledSQLiteWriter,
            "apply_new_files",
            side_effect=AssertionError("expired apply reached writer"),
        ):
            result = service.register(
                replace(
                    request,
                    apply=True,
                    confirmation_token=self.tok,
                    preview_digest=preview["registration_preview_digest"],
                )
            )
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["write_transaction_executed"])
        self.assertEqual(result["failure_stage"], "preflight_start")
        self.assertTrue(
            any("15-minute" in reason for reason in result["blocked_reasons"])
        )

    def test_report_publication_is_atomic_retryable_and_no_overwrite(self) -> None:
        reports = self.repo_root / "reports"
        reports.mkdir()
        target = reports / "atomic.json"
        reservation = preflight_registration_report(
            target,
            "json",
            config=self._config(),
        )
        real_write = os.write
        writes = 0

        def partial_then_fail(descriptor, data):
            nonlocal writes
            writes += 1
            if writes == 1:
                return real_write(descriptor, data[: max(1, len(data) // 3)])
            raise OSError("injected later write failure")

        with mock.patch("os.write", side_effect=partial_then_fail):
            with self.assertRaises(RegistrationReportPublicationError) as failure:
                write_registration_report(
                    {"database_written": True, "inserted_file_ids": [1]},
                    target,
                    "json",
                    reservation=reservation,
                    config=self._config(),
                )
        self.assertEqual(failure.exception.classification, "temporary_write_failed")
        self.assertGreaterEqual(writes, 2)
        self.assertFalse(target.exists())
        self.assertFalse(reservation.temporary_path.exists())
        published = write_registration_report(
            {"database_written": True, "inserted_file_ids": [1]},
            target,
            "json",
            config=self._config(),
        )
        self.assertEqual(published, target)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["report_status"], "published")
        with self.assertRaises(FileExistsError):
            preflight_registration_report(target, "json", config=self._config())

        concurrent_target = reports / "concurrent.json"
        concurrent = preflight_registration_report(
            concurrent_target,
            "json",
            config=self._config(),
        )
        concurrent_target.write_text("other", encoding="utf-8")
        with self.assertRaises(RegistrationReportPublicationError) as race:
            write_registration_report(
                {},
                concurrent_target,
                "json",
                reservation=concurrent,
                config=self._config(),
            )
        self.assertEqual(race.exception.classification, "destination_created_concurrently")
        self.assertEqual(concurrent_target.read_text(encoding="utf-8"), "other")
        self.assertFalse(concurrent.temporary_path.exists())

    def test_report_parent_replacement_is_detected_before_publication(self) -> None:
        reports = self.repo_root / "reports"
        parent = reports / "parent"
        parent.mkdir(parents=True)
        target = parent / "result.json"
        reservation = preflight_registration_report(
            target,
            "json",
            config=self._config(),
        )
        moved_parent = reports / "parent-moved"
        parent.rename(moved_parent)
        parent.mkdir()
        moved_temporary = moved_parent / reservation.temporary_path.name
        try:
            with self.assertRaises(RegistrationReportPublicationError) as failure:
                write_registration_report(
                    {},
                    target,
                    "json",
                    reservation=reservation,
                    config=self._config(),
                )
            self.assertEqual(failure.exception.classification, "parent_replaced")
            self.assertFalse(target.exists())
            self.assertTrue(moved_temporary.exists())
        finally:
            moved_temporary.unlink(missing_ok=True)
        retry = write_registration_report(
            {},
            target,
            "json",
            config=self._config(),
        )
        self.assertEqual(retry, target)

    def test_cli_help_and_post_commit_report_failure_preserve_complete_ids(self) -> None:
        help_result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "tools" / "register_ingestion.py"),
                "--help",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("--preview-digest", help_result.stdout)
        self.assertIn("not idempotency", help_result.stdout)

        import tools.register_ingestion as register_cli

        for index in range(3):
            self._write_bytes(
                f"cli-report/new-{index}.jpg",
                f"real-cli-commit-{index}".encode(),
            )
        preview_request = IngestionRegistrationRequest(
            profile="fixture",
            root_id="ingest_root",
            relative_path="cli-report",
            operation_id="cli-report-failure",
            requested_by="test_operator",
            reason="Verify committed result survives report failure.",
            sample_limit=1,
        )
        preview = self._service().register(preview_request)
        reports = self.repo_root / "reports"
        reports.mkdir(exist_ok=True)

        def fail_report(*_args, reservation=None, **_kwargs):
            if reservation is not None:
                discard_registration_report_reservation(reservation)
            raise RegistrationReportPublicationError(
                "atomic_publication_failed",
                "injected publication failure",
            )

        stdout = io.StringIO()
        with mock.patch.object(register_cli, "load_config", return_value=self._config()), mock.patch.object(
            register_cli,
            "write_registration_report",
            side_effect=fail_report,
        ), redirect_stdout(stdout):
            exit_code = register_cli.main(
                [
                    "--root-id",
                    "ingest_root",
                    "--profile",
                    "fixture",
                    "--relative-path",
                    "cli-report",
                    "--apply",
                    "--confirmation-token",
                    self.tok,
                    "--preview-digest",
                    preview["registration_preview_digest"],
                    "--operation-id",
                    "cli-report-failure",
                    "--requested-by",
                    "test_operator",
                    "--reason",
                    "Verify committed result survives report failure.",
                    "--sample-limit",
                    "1",
                    "--output",
                    str(self.repo_root / "reports" / "failed.json"),
                ]
            )
        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, REGISTRATION_REPORT_FAILURE_EXIT_CODE)
        self.assertTrue(payload["database_written"])
        self.assertEqual(len(payload["inserted_rows"]), 1)
        self.assertEqual(len(payload["inserted_file_ids"]), 3)
        self.assertEqual(len(payload["inserted_asset_ids"]), 3)
        self.assertEqual(len(payload["inserted_id_pairs"]), 3)
        self.assertEqual(
            [pair["file_id"] for pair in payload["inserted_id_pairs"]],
            payload["inserted_file_ids"],
        )
        self.assertEqual(
            [pair["asset_id"] for pair in payload["inserted_id_pairs"]],
            payload["inserted_asset_ids"],
        )
        self.assertEqual(payload["report_status"], "failed")
        self.assertEqual(
            payload["report_failure"]["classification"],
            "atomic_publication_failed",
        )
        self.assertEqual(
            self._count_where("files", "relative_path LIKE 'cli-report\\new-%'"),
            3,
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            persisted_pair = conn.execute(
                "SELECT asset_id FROM asset_identities WHERE file_id = ?",
                (payload["inserted_file_ids"][0],),
            ).fetchone()
        self.assertEqual(
            persisted_pair[0], payload["inserted_asset_ids"][0]
        )
        self.assertEqual(
            payload["rollback_status"], "not_applicable_after_commit"
        )

    def test_cli_rejects_existing_report_destination_before_apply_service(self) -> None:
        import tools.register_ingestion as register_cli

        reports = self.repo_root / "reports"
        reports.mkdir()
        target = reports / "existing.json"
        target.write_text("existing", encoding="utf-8")
        fake_service = mock.Mock()
        stderr = io.StringIO()
        with mock.patch.object(register_cli, "load_config", return_value=self._config()), mock.patch.object(
            register_cli,
            "ControlledFileRegistrationService",
            return_value=fake_service,
        ), redirect_stderr(stderr), self.assertRaises(SystemExit) as failure:
            register_cli.main(
                [
                    "--root-id",
                    "ingest_root",
                    "--relative-path",
                    "nested",
                    "--apply",
                    "--confirmation-token",
                    self.tok,
                    "--preview-digest",
                    "0" * 64,
                    "--operation-id",
                    "existing-report",
                    "--requested-by",
                    "test_operator",
                    "--reason",
                    "Reject existing report before apply.",
                    "--output",
                    str(target),
                ]
            )
        self.assertEqual(failure.exception.code, 2)
        fake_service.register.assert_not_called()
        self.assertEqual(target.read_text(encoding="utf-8"), "existing")

    def _service(self) -> ControlledFileRegistrationService:
        return ControlledFileRegistrationService(ReadOnlySQLite(self.db_path), config=self._config())

    def _register_preview_bound(
        self,
        request: IngestionRegistrationRequest,
        *,
        service: ControlledFileRegistrationService | None = None,
        preview_service: ControlledFileRegistrationService | None = None,
    ) -> dict:
        self.assertTrue(request.apply)
        preview_request = replace(
            request,
            apply=False,
            confirmation_token=None,
            preview_digest=None,
        )
        preview = (preview_service or self._service()).register(preview_request)
        self.assertIn("registration_preview_digest", preview)
        return (service or self._service()).register(
            replace(
                request,
                preview_digest=preview["registration_preview_digest"],
            )
        )

    def _assert_no_private_keys(self, value) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                self.assertFalse(
                    str(key).startswith("_"),
                    f"private key leaked: {key}",
                )
                self._assert_no_private_keys(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                self._assert_no_private_keys(item)

    def _config(self):
        payload = {
            "database": {
                "production_path": str(self.repo_root / "synthetic-production.sqlite"),
                "fixture_path": str(self.db_path),
            },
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
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "ux_asset_hashes_file_algorithm "
                "ON asset_hashes(file_id, hash_algorithm)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_asset_hashes_lookup "
                "ON asset_hashes(hash_algorithm, content_hash, status)"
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

    def _write_bytes(self, relative: str, payload: bytes) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def _count(self, table: str) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def _count_where(self, table: str, predicate: str) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {predicate}").fetchone()[0])

    def _file_stat(self, relative: str):
        return (self.root / relative).stat()

    def _existing_registration_snapshot(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            files = tuple(
                tuple(row)
                for row in conn.execute(
                    """
                    SELECT *
                    FROM files
                    WHERE file_id IN (9001, 9002)
                    ORDER BY file_id
                    """
                ).fetchall()
            )
            identities = tuple(
                tuple(row)
                for row in conn.execute(
                    """
                    SELECT *
                    FROM asset_identities
                    WHERE file_id IN (9001, 9002)
                    ORDER BY file_id
                    """
                ).fetchall()
            )
        return files, identities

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
                    "database": {
                        "production_path": str(repo_root / "synthetic-production.sqlite"),
                        "fixture_path": str(db_path),
                    },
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
