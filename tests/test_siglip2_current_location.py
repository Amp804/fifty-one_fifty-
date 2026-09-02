from __future__ import annotations

from contextlib import closing
from dataclasses import replace
import hashlib
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest

from PIL import Image

from library_manager.asset_identity import insert_asset_identity, install_asset_identity_schema
from library_manager.config import AppConfig, DatabaseConfig, LibraryRootConfig, PathsConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import CurrentFileLocationError
from library_manager.model_input import CurrentModelInputAdapter, ModelInputBinding, ModelInputError
from library_manager.siglip2_current_location import (
    SIGLIP2_NO_NORMALIZATION_POLICY,
    SIGLIP2_PREPROCESSING_POLICY,
    SIGLIP2_WHOLE_IMAGE_DIMENSION,
    SIGLIP2_WHOLE_IMAGE_MODEL,
    SigLIP2CurrentLocationError,
    SigLIP2InferenceOutput,
    SigLIP2InferenceRequest,
    SigLIP2WholeImagePolicy,
    validate_siglip2_model_revision,
    validate_siglip2_processor_config_identity,
    run_verified_siglip2_whole_image,
)
from library_manager.siglip2_result_persistence import (
    SIGLIP2_CURRENT_RECEIPT_TABLE,
    SIGLIP2_PRODUCTION_CONFIRMATION,
    SigLIP2PersistenceError,
    SigLIP2ResultWriter,
    inspect_siglip2_current_receipt_schema,
    install_siglip2_current_receipt_schema,
    persist_verified_siglip2_whole_image_result,
)


class RecordingRunner:
    def __init__(self, *, values: list[float] | None = None) -> None:
        self.values = values or [0.25] * SIGLIP2_WHOLE_IMAGE_DIMENSION
        self.images: list[Image.Image] = []
        self.requests: list[SigLIP2InferenceRequest] = []

    def infer_whole_image(self, image: Image.Image, request: SigLIP2InferenceRequest) -> SigLIP2InferenceOutput:
        self.images.append(image.copy())
        self.requests.append(request)
        return SigLIP2InferenceOutput(
            model_identity=request.policy.model_identity,
            model_revision=request.policy.model_revision,
            preprocessing_identity=request.policy.preprocessing_identity,
            processor_config_identity=request.policy.processor_config_identity,
            normalization_policy=request.policy.normalization_policy,
            values=self.values,
        )


class MutatingRunner(RecordingRunner):
    def __init__(self, replacement: Path) -> None:
        super().__init__()
        self.replacement = replacement

    def infer_whole_image(self, image: Image.Image, request: SigLIP2InferenceRequest) -> SigLIP2InferenceOutput:
        self.replacement.write_bytes(b"changed while inference was active")
        return super().infer_whole_image(image, request)


class FailingReceiptWriter(SigLIP2ResultWriter):
    def _insert_receipt(self, conn: sqlite3.Connection, result: object) -> None:
        raise RuntimeError("fixture receipt insert failure")


class SigLIP2CurrentLocationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.legacy = self.base / "legacy"
        self.current = self.base / "current"
        self.legacy.mkdir()
        self.current.mkdir()
        self.relative = Path("folder") / "image.png"
        self.legacy_file = self.legacy / self.relative
        self.current_file = self.current / self.relative
        self.legacy_file.parent.mkdir(parents=True)
        self.current_file.parent.mkdir(parents=True)
        Image.new("RGB", (3, 2), (10, 20, 30)).save(self.current_file)
        Image.new("RGB", (3, 2), (200, 1, 2)).save(self.legacy_file)
        self.asset_id = "123e4567-e89b-42d3-a456-426614174000"
        self.db_path = self.base / "fixture.sqlite"
        self.config = AppConfig(
            database=DatabaseConfig(production_path=self.base / "not-production.sqlite", fixture_path=self.db_path),
            paths=PathsConfig(reports_dir=self.base / "reports"),
            library_roots=[LibraryRootConfig("ig-current", "Current IG", self.current, database_root_name="ig")],
        )
        self._create_fixture()
        self.db = ReadOnlySQLite(self.db_path)
        self.adapter = CurrentModelInputAdapter(self.db, self.config)
        self.policy = SigLIP2WholeImagePolicy(
            model_revision="a" * 40,
            preprocessing_identity=SIGLIP2_PREPROCESSING_POLICY,
            processor_config_identity="sha256:" + "b" * 64,
            normalization_policy=SIGLIP2_NO_NORMALIZATION_POLICY,
        )
        self.writer = SigLIP2ResultWriter(self.db_path, self.config)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_fixture(self) -> None:
        details = self.current_file.stat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(
                """
                CREATE TABLE roots (root_name TEXT PRIMARY KEY, path TEXT NOT NULL, role TEXT, enabled INTEGER);
                CREATE TABLE files (
                    file_id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE,
                    root_name TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    parent_folder TEXT,
                    filename TEXT,
                    extension TEXT,
                    size_bytes INTEGER,
                    mtime_ns INTEGER,
                    missing INTEGER DEFAULT 0,
                    read_error TEXT
                );
                CREATE TABLE image_embeddings (
                    file_id INTEGER, model TEXT, model_kind TEXT, embedding BLOB,
                    embedding_dim INTEGER, status TEXT, error TEXT, root_name TEXT,
                    path TEXT, width INTEGER, height INTEGER, image_pixels INTEGER, processed_at TEXT
                );
                """
            )
            conn.execute("INSERT INTO roots VALUES ('ig',?,'library',1)", (str(self.current),))
            conn.execute(
                """INSERT INTO files(file_id,path,root_name,relative_path,parent_folder,filename,extension,size_bytes,mtime_ns,missing,read_error)
                   VALUES (1,?,'ig',?,'folder','image.png','.png',?,?,0,NULL)""",
                (str(self.legacy_file), str(self.relative), details.st_size, details.st_mtime_ns),
            )
            conn.commit()
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(conn, 1, asset_id_factory=lambda: self.asset_id)
            conn.commit()
            install_siglip2_current_receipt_schema(conn, target_path=self.db_path, config=self.config)
            conn.commit()

    def binding(self, file_id: int = 1, asset_id: str | None = None, **overrides: object) -> ModelInputBinding:
        target = self.current_file if file_id == 1 else self.current / "folder" / "second.png"
        payload = target.read_bytes()
        values: dict[str, object] = {
            "file_id": file_id,
            "asset_id": asset_id or self.asset_id,
            "expected_content_sha256": hashlib.sha256(payload).hexdigest(),
            "expected_size_bytes": len(payload),
            "job_id": f"fixture-job-{file_id}",
            "model_identity": SIGLIP2_WHOLE_IMAGE_MODEL,
            "model_revision": self.policy.model_revision,
            "preprocessing_identity": self.policy.preprocessing_identity,
        }
        values.update(overrides)
        return ModelInputBinding(**values)  # type: ignore[arg-type]

    def run_pipeline(self, binding: ModelInputBinding | None = None, runner: RecordingRunner | None = None):
        return run_verified_siglip2_whole_image(binding or self.binding(), self.adapter, runner or RecordingRunner(), self.policy)

    def receipt_count(self) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {SIGLIP2_CURRENT_RECEIPT_TABLE}").fetchone()[0])

    def test_policy_rejects_mutable_model_revision_and_processor_identity(self) -> None:
        for value in ("", " ", "current", "latest", "main", "master", "feature/siglip", "v1.0"):
            with self.subTest(model_revision=value), self.assertRaises(SigLIP2CurrentLocationError):
                validate_siglip2_model_revision(value)
            with self.subTest(processor_config_identity=value), self.assertRaises(SigLIP2CurrentLocationError):
                validate_siglip2_processor_config_identity(value)
        with self.assertRaises(SigLIP2CurrentLocationError):
            SigLIP2WholeImagePolicy(
                model_revision="a" * 40,
                preprocessing_identity=SIGLIP2_PREPROCESSING_POLICY,
                processor_config_identity="sha256:" + "b" * 64,
                normalization_policy="main",
            )

    def test_policy_accepts_immutable_facts_and_processor_changes_identity(self) -> None:
        policy = SigLIP2WholeImagePolicy(
            model_revision="a" * 40,
            preprocessing_identity=SIGLIP2_PREPROCESSING_POLICY,
            processor_config_identity="sha256:" + "c" * 64,
            normalization_policy=SIGLIP2_NO_NORMALIZATION_POLICY,
        )
        self.assertEqual(policy.model_revision, "a" * 40)
        self.assertEqual(policy.processor_config_identity, "sha256:" + "c" * 64)
        result = self.run_pipeline()
        self.assertEqual(persist_verified_siglip2_whole_image_result(result, self.adapter, self.writer).status, "persisted")
        alternate = replace(result, policy=replace(result.policy, processor_config_identity="sha256:" + "d" * 64))
        self.assertEqual(persist_verified_siglip2_whole_image_result(alternate, self.adapter, self.writer).status, "persisted")
        self.assertEqual(self.receipt_count(), 2)

    def test_runner_receives_rgb_pixels_decoded_from_verified_descriptor(self) -> None:
        runner = RecordingRunner()
        result = self.run_pipeline(runner=runner)
        self.assertEqual(result.provenance.current_path_observation, str(self.current_file))
        self.assertEqual(runner.images[0].mode, "RGB")
        self.assertEqual(runner.images[0].getpixel((0, 0)), (10, 20, 30))
        self.assertNotIn("path", runner.requests[0].input_manifest)
        self.assertNotIn(str(self.current), str(runner.requests[0].input_manifest))

    def test_public_inference_call_has_no_caller_path_override(self) -> None:
        with self.assertRaises(TypeError):
            run_verified_siglip2_whole_image(self.binding(), self.adapter, RecordingRunner(), self.policy, path=self.legacy_file)  # type: ignore[call-arg]

    def test_stale_legacy_path_is_harmless(self) -> None:
        runner = RecordingRunner()
        self.run_pipeline(runner=runner)
        self.assertEqual(runner.images[0].getpixel((0, 0)), (10, 20, 30))

    def test_path_only_move_before_execution_remains_valid(self) -> None:
        binding = self.binding()
        moved = self.current / "renamed" / "moved.png"
        moved.parent.mkdir()
        self.current_file.rename(moved)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE files SET relative_path=?, filename=? WHERE file_id=1", ("renamed/moved.png", "moved.png"))
            conn.commit()
        runner = RecordingRunner()
        result = self.run_pipeline(binding, runner)
        self.assertEqual(result.provenance.canonical_relative_path, r"renamed\moved.png")
        self.assertEqual(runner.images[0].getpixel((0, 0)), (10, 20, 30))

    def test_replacement_before_execution_is_rejected_by_pr_a(self) -> None:
        binding = self.binding()
        Image.new("RGB", (3, 2), (99, 99, 99)).save(self.current_file)
        with self.assertRaises(ModelInputError) as caught:
            self.run_pipeline(binding)
        self.assertEqual(caught.exception.code, "stale_model_input")

    def test_mutation_during_inference_discards_output(self) -> None:
        with self.assertRaises((ModelInputError, CurrentFileLocationError)) as caught:
            self.run_pipeline(runner=MutatingRunner(self.current_file))
        self.assertIn(caught.exception.code, {"filesystem_identity_changed", "stale_model_input"})
        self.assertEqual(self.receipt_count(), 0)

    def test_correct_dimension_and_finite_values_are_encoded(self) -> None:
        result = self.run_pipeline(runner=RecordingRunner(values=[0.5] * SIGLIP2_WHOLE_IMAGE_DIMENSION))
        self.assertEqual(len(result.embedding), SIGLIP2_WHOLE_IMAGE_DIMENSION * 4)
        self.assertEqual(result.embedding_sha256, hashlib.sha256(result.embedding).hexdigest())

    def test_wrong_dimension_is_rejected(self) -> None:
        with self.assertRaises(SigLIP2CurrentLocationError) as caught:
            self.run_pipeline(runner=RecordingRunner(values=[1.0]))
        self.assertEqual(caught.exception.code, "wrong_embedding_dimension")

    def test_nan_and_inf_are_rejected(self) -> None:
        for value in (math.nan, math.inf, -math.inf):
            values = [0.0] * SIGLIP2_WHOLE_IMAGE_DIMENSION
            values[7] = value
            with self.subTest(value=value), self.assertRaises(SigLIP2CurrentLocationError) as caught:
                self.run_pipeline(runner=RecordingRunner(values=values))
            self.assertEqual(caught.exception.code, "non_finite_embedding")

    def test_corrupt_decode_is_rejected_without_runner_execution(self) -> None:
        self.current_file.write_bytes(b"not an image")
        binding = self.binding(expected_content_sha256=hashlib.sha256(b"not an image").hexdigest(), expected_size_bytes=12)
        runner = RecordingRunner()
        with self.assertRaises(SigLIP2CurrentLocationError) as caught:
            self.run_pipeline(binding, runner)
        self.assertEqual(caught.exception.code, "siglip2_decode_failed")
        self.assertEqual(runner.images, [])

    def test_runner_model_or_preprocess_mismatch_is_rejected(self) -> None:
        class WrongRunner(RecordingRunner):
            def infer_whole_image(self, image: Image.Image, request: SigLIP2InferenceRequest) -> SigLIP2InferenceOutput:
                output = super().infer_whole_image(image, request)
                return SigLIP2InferenceOutput(
                    "wrong-family",
                    output.model_revision,
                    output.preprocessing_identity,
                    output.processor_config_identity,
                    output.normalization_policy,
                    output.values,
                )

        with self.assertRaises(SigLIP2CurrentLocationError) as caught:
            self.run_pipeline(runner=WrongRunner())
        self.assertEqual(caught.exception.code, "runner_policy_mismatch")

    def test_new_result_persists_embedding_and_receipt_atomically(self) -> None:
        result = self.run_pipeline()
        persisted = persist_verified_siglip2_whole_image_result(result, self.adapter, self.writer)
        self.assertEqual(persisted.status, "persisted")
        self.assertTrue(persisted.database_written)
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(f"SELECT * FROM {SIGLIP2_CURRENT_RECEIPT_TABLE}").fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(row[1], self.asset_id)
        self.assertEqual(row[2], result.provenance.content_sha256)
        self.assertEqual(bytes(row[11]), result.embedding)

    def test_receipt_insert_failure_rolls_back_embedding_receipt(self) -> None:
        result = self.run_pipeline()
        with self.assertRaisesRegex(RuntimeError, "fixture receipt"):
            persist_verified_siglip2_whole_image_result(result, self.adapter, FailingReceiptWriter(self.db_path, self.config))
        self.assertEqual(self.receipt_count(), 0)

    def test_embedding_validation_failure_writes_no_receipt(self) -> None:
        with self.assertRaises(SigLIP2CurrentLocationError):
            self.run_pipeline(runner=RecordingRunner(values=[1.0]))
        self.assertEqual(self.receipt_count(), 0)

    def test_forged_result_blob_or_digest_is_rejected_before_write(self) -> None:
        result = self.run_pipeline()
        forged = replace(result, embedding=b"not a 1152-float vector")
        with self.assertRaises(SigLIP2PersistenceError) as caught:
            persist_verified_siglip2_whole_image_result(forged, self.adapter, self.writer)
        self.assertEqual(caught.exception.code, "invalid_embedding_blob")
        self.assertEqual(self.receipt_count(), 0)

    def test_wrong_uuid_and_unknown_file_block_before_write(self) -> None:
        with self.assertRaises(ModelInputError) as wrong:
            self.run_pipeline(self.binding(asset_id="123e4567-e89b-42d3-a456-426614174999"))
        self.assertEqual(wrong.exception.code, "asset_identity_mismatch")
        unknown_binding = ModelInputBinding(999, self.asset_id, self.binding().expected_content_sha256, "job", SIGLIP2_WHOLE_IMAGE_MODEL, self.policy.model_revision, self.policy.preprocessing_identity)
        with self.assertRaises(ModelInputError) as missing:
            self.run_pipeline(unknown_binding)
        self.assertEqual(missing.exception.code, "missing_asset_id")
        self.assertEqual(self.receipt_count(), 0)

    def test_existing_current_result_is_non_destructive(self) -> None:
        result = self.run_pipeline()
        self.assertEqual(persist_verified_siglip2_whole_image_result(result, self.adapter, self.writer).status, "persisted")
        self.assertEqual(persist_verified_siglip2_whole_image_result(result, self.adapter, self.writer).status, "already_current")
        self.assertEqual(self.receipt_count(), 1)

    def test_legacy_embedding_requires_explicit_policy_without_overwrite(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO image_embeddings(file_id,model,model_kind,status) VALUES (1,?,'full_image','embedded')",
                (SIGLIP2_WHOLE_IMAGE_MODEL,),
            )
            conn.commit()
        outcome = persist_verified_siglip2_whole_image_result(self.run_pipeline(), self.adapter, self.writer)
        self.assertEqual(outcome.status, "legacy_existing_requires_policy")
        self.assertEqual(self.receipt_count(), 0)

    def test_stale_existing_receipt_requires_explicit_recompute(self) -> None:
        result = self.run_pipeline()
        persist_verified_siglip2_whole_image_result(result, self.adapter, self.writer)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(f"UPDATE {SIGLIP2_CURRENT_RECEIPT_TABLE} SET content_sha256=?", ("0" * 64,))
            conn.commit()
        self.assertEqual(
            persist_verified_siglip2_whole_image_result(result, self.adapter, self.writer).status,
            "stale_existing_requires_explicit_recompute",
        )

    def test_different_file_ids_with_equal_bytes_remain_distinct_receipts(self) -> None:
        second = self.current / "folder" / "second.png"
        second.write_bytes(self.current_file.read_bytes())
        second_asset = "123e4567-e89b-42d3-a456-426614174001"
        details = second.stat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                """INSERT INTO files(file_id,path,root_name,relative_path,parent_folder,filename,extension,size_bytes,mtime_ns,missing,read_error)
                   VALUES (2,?,'ig','folder/second.png','folder','second.png','.png',?,?,0,NULL)""",
                (str(self.legacy / "folder" / "second.png"), details.st_size, details.st_mtime_ns),
            )
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(conn, 2, asset_id_factory=lambda: second_asset)
            conn.commit()
        first = self.run_pipeline()
        second_result = self.run_pipeline(self.binding(2, second_asset))
        self.assertEqual(persist_verified_siglip2_whole_image_result(first, self.adapter, self.writer).status, "persisted")
        self.assertEqual(persist_verified_siglip2_whole_image_result(second_result, self.adapter, self.writer).status, "persisted")
        self.assertEqual(self.receipt_count(), 2)

    def test_database_location_drift_before_persistence_blocks(self) -> None:
        result = self.run_pipeline()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE files SET relative_path='folder/missing.png' WHERE file_id=1")
            conn.commit()
        with self.assertRaises(ModelInputError):
            persist_verified_siglip2_whole_image_result(result, self.adapter, self.writer)
        self.assertEqual(self.receipt_count(), 0)

    def test_content_change_after_inference_before_persistence_blocks(self) -> None:
        result = self.run_pipeline()
        Image.new("RGB", (3, 2), (77, 88, 99)).save(self.current_file)
        with self.assertRaises(ModelInputError) as caught:
            persist_verified_siglip2_whole_image_result(result, self.adapter, self.writer)
        self.assertEqual(caught.exception.code, "stale_model_input")
        self.assertEqual(self.receipt_count(), 0)

    def test_writer_requires_explicit_production_confirmation(self) -> None:
        production_config = AppConfig(
            database=DatabaseConfig(production_path=self.db_path, fixture_path=self.db_path),
            paths=self.config.paths,
            library_roots=self.config.library_roots,
        )
        production_writer = SigLIP2ResultWriter(self.db_path, production_config)
        result = self.run_pipeline()
        with self.assertRaises(SigLIP2PersistenceError) as caught:
            persist_verified_siglip2_whole_image_result(result, self.adapter, production_writer)
        self.assertEqual(caught.exception.code, "production_write_not_authorized")
        self.assertEqual(
            persist_verified_siglip2_whole_image_result(
                result, self.adapter, production_writer, confirmation_phrase=SIGLIP2_PRODUCTION_CONFIRMATION
            ).status,
            "persisted",
        )

    def test_schema_install_is_idempotent_and_rejects_partial_table(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(
                install_siglip2_current_receipt_schema(conn, target_path=self.db_path, config=self.config)["status"],
                "ready",
            )
            conn.execute(f"DROP TABLE {SIGLIP2_CURRENT_RECEIPT_TABLE}")
            conn.execute(f"CREATE TABLE {SIGLIP2_CURRENT_RECEIPT_TABLE}(file_id INTEGER)")
            with self.assertRaises(SigLIP2PersistenceError) as caught:
                install_siglip2_current_receipt_schema(conn, target_path=self.db_path, config=self.config)
        self.assertEqual(caught.exception.code, "receipt_schema_incompatible")

    def test_schema_has_exact_foreign_key_and_does_not_upgrade_legacy_rows(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("INSERT INTO image_embeddings(file_id,model,status) VALUES (1,?,'embedded')", (SIGLIP2_WHOLE_IMAGE_MODEL,))
            before = int(conn.execute("SELECT COUNT(*) FROM image_embeddings").fetchone()[0])
            state = inspect_siglip2_current_receipt_schema(conn)
            after = int(conn.execute("SELECT COUNT(*) FROM image_embeddings").fetchone()[0])
        self.assertEqual(state["status"], "ready")
        self.assertTrue(state["has_files_foreign_key"])
        self.assertEqual(before, after)

    def test_schema_installer_rejects_configured_production_without_confirmation(self) -> None:
        production_config = AppConfig(
            database=DatabaseConfig(production_path=self.db_path, fixture_path=self.db_path),
            paths=self.config.paths,
            library_roots=self.config.library_roots,
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            with self.assertRaises(SigLIP2PersistenceError) as caught:
                install_siglip2_current_receipt_schema(conn, target_path=self.db_path, config=production_config)
        self.assertEqual(caught.exception.code, "production_schema_install_not_authorized")

    def test_only_fixture_writer_mutates_database_and_no_mover_is_called(self) -> None:
        before = self.db_path.read_bytes()
        self.run_pipeline()
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual(self.receipt_count(), 0)


if __name__ == "__main__":
    unittest.main()
