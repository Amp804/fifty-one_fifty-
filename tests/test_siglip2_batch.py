from __future__ import annotations

from contextlib import closing
import ctypes
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from library_manager.config import AppConfig, DatabaseConfig, LibraryRootConfig, PathsConfig
from library_manager.asset_identity import insert_asset_identity, install_asset_identity_schema
from library_manager.siglip2_batch import (
    AmbiguousCommitError,
    BATCH_ACKNOWLEDGEMENT,
    BATCH_MANIFEST_VERSION,
    BatchPreview,
    SigLIP2BatchExecutor,
    SigLIP2BatchError,
    ProgressJournal,
    TransformersSigLIP2Runner,
    load_batch_manifest,
    manifest_digest,
    preview_batch,
    validate_artifact_directory,
)
from library_manager.siglip2_current_location import (
    SIGLIP2_NO_NORMALIZATION_POLICY,
    SIGLIP2_PREPROCESSING_POLICY,
    SIGLIP2_WHOLE_IMAGE_DIMENSION,
    SIGLIP2_WHOLE_IMAGE_MODEL,
    SigLIP2InferenceOutput,
    SigLIP2WholeImagePolicy,
)
from library_manager.siglip2_result_persistence import (
    SIGLIP2_CURRENT_RECEIPT_TABLE,
    install_siglip2_current_receipt_schema,
    inspect_siglip2_current_receipt_schema,
    siglip2_current_receipt_schema_fingerprint,
    SigLIP2ResultWriter,
)
import library_manager.siglip2_result_persistence as receipt_persistence


def _windows_long_path(path: Path) -> Path:
    """Return an existing path in its canonical long Windows spelling."""
    resolved = path.resolve(strict=True)
    if os.name != "nt":
        return resolved
    from ctypes import wintypes

    get_long_path_name = ctypes.WinDLL("kernel32", use_last_error=True).GetLongPathNameW
    get_long_path_name.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_long_path_name.restype = wintypes.DWORD
    source = str(resolved)
    capacity = 512
    while True:
        buffer = ctypes.create_unicode_buffer(capacity)
        length = int(get_long_path_name(source, buffer, capacity))
        if length == 0:
            error = ctypes.get_last_error()
            raise OSError(error, f"GetLongPathNameW failed for {source!r}")
        if length < capacity - 1:
            return Path(buffer.value)
        capacity = length + 1


class BatchExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        # Hosted Windows can expose %TEMP% through an 8.3 alias such as
        # ``C:\\Users\\RUNNER~1``. Product path safety intentionally rejects
        # such configured roots, so all fixture facts must use one long form.
        temp_parent = _windows_long_path(Path(tempfile.gettempdir()))
        self.tmp = tempfile.TemporaryDirectory(dir=str(temp_parent))
        self.base = _windows_long_path(Path(self.tmp.name))
        self.policy = SigLIP2WholeImagePolicy(
            model_revision="a" * 40,
            preprocessing_identity=SIGLIP2_PREPROCESSING_POLICY,
            processor_config_identity="sha256:" + "b" * 64,
            normalization_policy=SIGLIP2_NO_NORMALIZATION_POLICY,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _payload(self, entries: list[dict[str, object]]) -> dict[str, object]:
        payload: dict[str, object] = {
            "version": BATCH_MANIFEST_VERSION,
            "policy": {
                "model_identity": SIGLIP2_WHOLE_IMAGE_MODEL,
                "model_revision": self.policy.model_revision,
                "preprocessing_identity": self.policy.preprocessing_identity,
                "processor_config_identity": self.policy.processor_config_identity,
                "normalization_policy": self.policy.normalization_policy,
                "output_encoding": self.policy.output_encoding,
                "embedding_dim": self.policy.embedding_dim,
            },
            "entries": entries,
            "selection": "synthetic",
        }
        payload["manifest_sha256"] = manifest_digest(payload)
        return payload

    def _entry(self, file_id: int, *, rel: str = "image.jpg") -> dict[str, object]:
        return {
            "file_id": file_id,
            "asset_id": f"123e4567-e89b-42d3-a456-4266141740{file_id:02d}",
            "content_sha256": "c" * 64,
            "size_bytes": 10,
            "root_name": "ig",
            "relative_path": rel,
        }

    def _write_manifest(self, payload: dict[str, object]) -> Path:
        path = self.base / "manifest.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_valid_manifest_and_digest(self) -> None:
        path = self._write_manifest(self._payload([self._entry(1)]))
        manifest = load_batch_manifest(path, expected_digest=json.loads(path.read_text())["manifest_sha256"])
        self.assertEqual(manifest.digest, json.loads(path.read_text())["manifest_sha256"])
        self.assertEqual(len(manifest.entries), 1)

    def test_malformed_required_version_and_policy_fields_block(self) -> None:
        for mutation in (lambda p: p.pop("version"), lambda p: p.pop("policy"), lambda p: p.__setitem__("version", "other.v1")):
            with self.subTest(mutation=mutation):
                payload = self._payload([self._entry(1)])
                mutation(payload)
                payload["manifest_sha256"] = manifest_digest(payload)
                with self.assertRaises(SigLIP2BatchError):
                    load_batch_manifest(self._write_manifest(payload))

    def test_digest_mismatch_blocks(self) -> None:
        payload = self._payload([self._entry(1)])
        payload["selection"] = "changed"
        with self.assertRaises(SigLIP2BatchError) as caught:
            load_batch_manifest(self._write_manifest(payload))
        self.assertEqual(caught.exception.code, "manifest_digest_mismatch")

    def test_apply_digest_mismatch_blocks_before_model_or_write(self) -> None:
        manifest = load_batch_manifest(self._write_manifest(self._payload([self._entry(1)])))
        calls: list[int] = []
        executor = SigLIP2BatchExecutor(self.base / "missing.sqlite", self.config_for(self.base / "fixture.sqlite"))
        with self.assertRaises(SigLIP2BatchError) as caught:
            executor.apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value="0" * 64, progress_dir=self.base / "digest-evidence", runner_factory=lambda _p: calls.append(1), limit=1)
        self.assertEqual(caught.exception.code, "manifest_digest_mismatch")
        self.assertEqual(calls, [])
        self.assertFalse((self.base / "digest-evidence").exists())

    def test_duplicate_and_absolute_path_block(self) -> None:
        payload = self._payload([self._entry(1, rel="C:\\secret.jpg")])
        with self.assertRaises(SigLIP2BatchError) as caught:
            load_batch_manifest(self._write_manifest(payload))
        self.assertEqual(caught.exception.code, "malformed_manifest")
        payload = self._payload([self._entry(1), self._entry(1)])
        with self.assertRaises(SigLIP2BatchError) as caught:
            load_batch_manifest(self._write_manifest(payload))
        self.assertEqual(caught.exception.code, "duplicate_file_id")

    def test_progress_is_append_only_and_has_no_vectors(self) -> None:
        config = AppConfig(database=DatabaseConfig(production_path=self.base / "production.sqlite", fixture_path=self.base / "fixture.sqlite"), paths=PathsConfig(reports_dir=self.base / "reports"))
        journal = ProgressJournal(self.base / "evidence", "run-1", "d" * 64, config=config)
        journal.append("run_started", manifest_count=1)
        journal.append("row_completed", file_id=1)
        lines = journal.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[1])["sequence"], 2)
        self.assertNotIn("embedding", journal.path.read_text(encoding="utf-8"))

    def test_resume_skips_receipt_authority_and_processes_remaining(self) -> None:
        db_path = self.base / "fixture.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(
                f"CREATE TABLE files(file_id INTEGER PRIMARY KEY);"
                f"CREATE TABLE {SIGLIP2_CURRENT_RECEIPT_TABLE}(file_id INTEGER, asset_id TEXT, content_sha256 TEXT, byte_count INTEGER, model_identity TEXT, model_revision TEXT, preprocessing_identity TEXT, processor_config_identity TEXT);"
            )
            conn.executemany("INSERT INTO files(file_id) VALUES (?)", [(1,), (2,)])
            conn.execute(
                f"INSERT INTO {SIGLIP2_CURRENT_RECEIPT_TABLE} VALUES (?,?,?,?,?,?,?,?)",
                (1, self._entry(1)["asset_id"], "c" * 64, 10, self.policy.model_identity, self.policy.model_revision, self.policy.preprocessing_identity, self.policy.processor_config_identity),
            )
            conn.commit()
        payload = self._payload([self._entry(1), self._entry(2)])
        manifest = load_batch_manifest(self._write_manifest(payload))
        config = AppConfig(database=DatabaseConfig(production_path=self.base / "not-production.sqlite", fixture_path=db_path), paths=PathsConfig(reports_dir=self.base / "reports"))
        executor = SigLIP2BatchExecutor(db_path, config)
        executor.preview = lambda _manifest: BatchPreview("preview", manifest.digest, 2, 1, 1, 0, 0, ())  # type: ignore[method-assign]
        class FakeAdapter: pass
        class FakeWriter:
            def persist(self, result, adapter, *, confirmation_phrase=None):
                return type("R", (), {"status": "persisted"})()
        executor.adapter_factory = lambda db, cfg: FakeAdapter()  # type: ignore[assignment]
        executor.writer_factory = lambda path, cfg: FakeWriter()  # type: ignore[assignment]
        with patch("library_manager.siglip2_batch.run_verified_siglip2_whole_image", return_value=object()) as infer:
            result = executor.apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest,
                                    progress_dir=self.base / "evidence", runner=object(), limit=2)
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.already_complete, 1)
        self.assertEqual(result.completed, 1)
        infer.assert_called_once()

    def test_multiple_pending_rows_construct_one_runner(self) -> None:
        db_path = self.base / "multi.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(f"CREATE TABLE files(file_id INTEGER PRIMARY KEY); CREATE TABLE {SIGLIP2_CURRENT_RECEIPT_TABLE}(file_id INTEGER, asset_id TEXT, content_sha256 TEXT, byte_count INTEGER, model_identity TEXT, model_revision TEXT, preprocessing_identity TEXT, processor_config_identity TEXT);")
            conn.executemany("INSERT INTO files(file_id) VALUES (?)", [(1,), (2,)])
            conn.commit()
        manifest = load_batch_manifest(self._write_manifest(self._payload([self._entry(1), self._entry(2)])))
        config = self.config_for(db_path)
        executor = SigLIP2BatchExecutor(db_path, config)
        executor.preview = lambda _m: BatchPreview("preview", manifest.digest, 2, 0, 2, 0, 0, ())  # type: ignore[method-assign]
        executor.adapter_factory = lambda db, cfg: object()  # type: ignore[assignment]
        class Writer:
            def persist(self, result, adapter, *, confirmation_phrase=None): return type("R", (), {"status": "persisted"})()
        executor.writer_factory = lambda path, cfg: Writer()  # type: ignore[assignment]
        factories: list[int] = []
        with patch("library_manager.siglip2_batch.run_verified_siglip2_whole_image", return_value=object()):
            result = executor.apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest, progress_dir=self.base / "multi-evidence", runner_factory=lambda _p: (factories.append(1) or object()), limit=2)
        self.assertEqual(result.status, "complete")
        self.assertEqual(factories, [1])

    def test_transformers_runner_selects_pooler_output_without_tensor_boolean(self) -> None:
        class Tensor:
            ndim = 2
            shape = (1, 1152)
            def detach(self): return self
            def to(self, *_args, **_kwargs): return self
            def reshape(self, *_args): return self
            def tolist(self): return [0.5] * 1152
        class Torch:
            float32 = object()
            class inference_mode:
                def __enter__(self): return self
                def __exit__(self, *_args): return False
        runner = TransformersSigLIP2Runner.__new__(TransformersSigLIP2Runner)
        runner.policy = self.policy
        runner.device_name = "cpu"
        runner._torch = Torch()
        runner._processor = lambda **_kwargs: {"pixel_values": SimpleNamespace(to=lambda _device: object())}
        class ImageOnlyModel:
            def __call__(self, **_kwargs):
                raise AssertionError("image-only inference must not call the joint model")

            def get_image_features(self, *, pixel_values):
                return SimpleNamespace(pooler_output=Tensor())

        runner._model = ImageOnlyModel()
        result = runner.infer_whole_image(object(), SimpleNamespace())
        self.assertEqual(len(result.values), 1152)

    def test_transformers_runner_blocks_missing_pooler_output(self) -> None:
        class Torch:
            class inference_mode:
                def __enter__(self): return self
                def __exit__(self, *_args): return False
        runner = TransformersSigLIP2Runner.__new__(TransformersSigLIP2Runner)
        runner.policy = self.policy
        runner.device_name = "cpu"
        runner._torch = Torch()
        runner._processor = lambda **_kwargs: {"pixel_values": SimpleNamespace(to=lambda _device: object())}
        runner._model = SimpleNamespace(get_image_features=lambda **_kwargs: SimpleNamespace())
        with self.assertRaises(SigLIP2BatchError) as caught:
            runner.infer_whole_image(object(), SimpleNamespace())
        self.assertEqual(caught.exception.code, "missing_pooler_output")

    def test_ambiguous_persistence_stops_before_later_row(self) -> None:
        db_path = self.base / "ambiguous.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(
                f"CREATE TABLE files(file_id INTEGER PRIMARY KEY);"
                f"CREATE TABLE {SIGLIP2_CURRENT_RECEIPT_TABLE}(file_id INTEGER, asset_id TEXT, content_sha256 TEXT, byte_count INTEGER, model_identity TEXT, model_revision TEXT, preprocessing_identity TEXT, processor_config_identity TEXT);"
            )
            conn.executemany("INSERT INTO files(file_id) VALUES (?)", [(1,), (2,), (3,)])
            conn.commit()
        payload = self._payload([self._entry(1), self._entry(2), self._entry(3)])
        manifest = load_batch_manifest(self._write_manifest(payload))
        config = AppConfig(database=DatabaseConfig(production_path=self.base / "not-production.sqlite", fixture_path=db_path), paths=PathsConfig(reports_dir=self.base / "reports"))
        executor = SigLIP2BatchExecutor(db_path, config)
        executor.preview = lambda _manifest: BatchPreview("preview", manifest.digest, 3, 0, 3, 0, 0, ())  # type: ignore[method-assign]
        executor.adapter_factory = lambda db, cfg: object()  # type: ignore[assignment]
        class FakeWriter:
            calls = 0
            def persist(self, result, adapter, *, confirmation_phrase=None):
                self.calls += 1
                if self.calls == 2:
                    raise AmbiguousCommitError(file_id=2)
                return type("R", (), {"status": "persisted"})()
        writer = FakeWriter()
        executor.writer_factory = lambda path, cfg: writer  # type: ignore[assignment]
        with patch("library_manager.siglip2_batch.run_verified_siglip2_whole_image", return_value=object()) as infer:
            result = executor.apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest,
                                    progress_dir=self.base / "ambiguous-evidence", runner=object(), limit=3)
        self.assertEqual(result.status, "indeterminate")
        self.assertEqual(writer.calls, 2)
        self.assertEqual(infer.call_count, 2)

    def test_incompatible_or_missing_schema_blocks_before_runner_construction(self) -> None:
        db_path = self.base / "schema.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY)")
            conn.commit()
        config = AppConfig(database=DatabaseConfig(production_path=self.base / "production.sqlite", fixture_path=db_path), paths=PathsConfig(reports_dir=self.base / "reports"))
        manifest = load_batch_manifest(self._write_manifest(self._payload([self._entry(1)])))
        with self.assertRaises(SigLIP2BatchError) as caught:
            preview_batch(manifest, db_path, config)
        self.assertEqual(caught.exception.code, "receipt_schema_unavailable")
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(f"CREATE TABLE {SIGLIP2_CURRENT_RECEIPT_TABLE}(file_id INTEGER)")
            conn.commit()
        with self.assertRaises(SigLIP2BatchError) as caught:
            preview_batch(manifest, db_path, config)
        self.assertEqual(caught.exception.code, "receipt_schema_unavailable")
        calls = []
        executor = SigLIP2BatchExecutor(db_path, config)
        with self.assertRaises(SigLIP2BatchError):
            executor.apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest,
                           progress_dir=self.base / "evidence", runner_factory=lambda _policy: calls.append(1), limit=1)
        self.assertEqual(calls, [])

    def test_schema_with_expected_columns_but_without_constraints_is_incompatible(self) -> None:
        db_path = self.base / "constraintless.sqlite"
        columns = "file_id INTEGER, asset_id TEXT, content_sha256 TEXT, byte_count INTEGER, model_identity TEXT, model_revision TEXT, preprocessing_identity TEXT, processor_config_identity TEXT, output_encoding TEXT, normalization_policy TEXT, embedding_dim INTEGER, embedding BLOB, embedding_sha256 TEXT, job_id TEXT, processed_at TEXT"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY)")
            conn.execute(f"CREATE TABLE {SIGLIP2_CURRENT_RECEIPT_TABLE}({columns})")
            state = inspect_siglip2_current_receipt_schema(conn)
        self.assertEqual(state["status"], "incompatible")

    def test_schema_with_altered_column_definition_has_noncanonical_fingerprint(self) -> None:
        db_path = self.base / "altered.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY)")
            conn.execute(receipt_persistence._RECEIPT_DDL.replace("embedding_dim INTEGER", "embedding_dim TEXT"))
            state = inspect_siglip2_current_receipt_schema(conn)
        self.assertEqual(state["status"], "incompatible")
        self.assertNotEqual(state["fingerprint"], siglip2_current_receipt_schema_fingerprint())

    def test_structural_schema_accepts_formatting_variants(self) -> None:
        variants = (
            receipt_persistence._RECEIPT_DDL.replace("NOT NULL", "  not\n null"),
            receipt_persistence._RECEIPT_DDL.replace("CREATE TABLE siglip2_current_embedding_receipts", "create table \"siglip2_current_embedding_receipts\""),
        )
        for index, ddl in enumerate(variants):
            with self.subTest(index=index):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY)")
                    conn.execute(ddl)
                    state = inspect_siglip2_current_receipt_schema(conn)
                    self.assertEqual(state["status"], "ready")
                    self.assertEqual(state["fingerprint"], siglip2_current_receipt_schema_fingerprint())
                finally:
                    conn.close()

    def test_structural_schema_rejects_material_constraint_variants(self) -> None:
        variants = (
            receipt_persistence._RECEIPT_DDL.replace("asset_id TEXT NOT NULL", "asset_id TEXT"),
            receipt_persistence._RECEIPT_DDL.replace("    PRIMARY KEY (file_id, model_identity, model_revision, preprocessing_identity, processor_config_identity),\n", ""),
            receipt_persistence._RECEIPT_DDL.replace("FOREIGN KEY (file_id) REFERENCES files(file_id)", "FOREIGN KEY (file_id) REFERENCES other(file_id)"),
            receipt_persistence._RECEIPT_DDL.replace("CHECK(length(content_sha256) = 64)", ""),
            receipt_persistence._RECEIPT_DDL.replace("CHECK(length(content_sha256) = 64)", "CHECK(length(content_sha256) = 63)"),
        )
        for index, ddl in enumerate(variants):
            with self.subTest(index=index):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY)")
                    conn.execute(ddl)
                    self.assertEqual(inspect_siglip2_current_receipt_schema(conn)["status"], "incompatible")
                finally:
                    conn.close()
                db_path = self.base / f"incompatible-executor-{index}.sqlite"
                with closing(sqlite3.connect(db_path)) as db_conn:
                    db_conn.execute("CREATE TABLE files(file_id INTEGER PRIMARY KEY)")
                    db_conn.execute(ddl)
                    db_conn.commit()
                manifest = load_batch_manifest(self._write_manifest(self._payload([self._entry(1)])))
                calls: list[int] = []
                with self.assertRaises(SigLIP2BatchError) as caught:
                    SigLIP2BatchExecutor(db_path, self.config_for(db_path)).apply(
                        manifest,
                        acknowledgement=BATCH_ACKNOWLEDGEMENT,
                        manifest_digest_value=manifest.digest,
                        progress_dir=self.base / f"incompatible-evidence-{index}",
                        runner_factory=lambda _policy: calls.append(1),
                        limit=1,
                    )
                self.assertEqual(caught.exception.code, "receipt_schema_unavailable")
                self.assertEqual(calls, [])
                self.assertFalse((self.base / f"incompatible-evidence-{index}").exists())

    def test_case_normalization_alias_is_checked_by_canonical_containment(self) -> None:
        root = self.base / "ManagedRoot"
        root.mkdir()
        config = AppConfig(database=DatabaseConfig(production_path=self.base / "production.sqlite", fixture_path=self.base / "fixture.sqlite"), paths=PathsConfig(reports_dir=self.base / "reports"), library_roots=[LibraryRootConfig("root", "Root", root, database_root_name="root")])
        alias = Path(str(root).upper()) / "Evidence"
        with self.assertRaises(SigLIP2BatchError) as caught:
            validate_artifact_directory(alias, config)
        self.assertEqual(caught.exception.code, "progress_dir_inside_managed_root")

    def test_progress_directory_rejects_managed_root_and_alias_before_creation(self) -> None:
        root = self.base / "managed"
        root.mkdir()
        config = AppConfig(
            database=DatabaseConfig(production_path=self.base / "production.sqlite", fixture_path=self.base / "fixture.sqlite"),
            paths=PathsConfig(reports_dir=self.base / "reports"),
            library_roots=[LibraryRootConfig("managed", "Managed", root, database_root_name="ig")],
        )
        for candidate in (root, root / "evidence", root / "nested" / "evidence", root / ".." / "managed" / "alias"):
            with self.assertRaises(SigLIP2BatchError) as caught:
                validate_artifact_directory(candidate, config)
            self.assertEqual(caught.exception.code, "progress_dir_inside_managed_root")
        self.assertFalse((root / "evidence").exists())
        external = self.base / "external" / "evidence"
        self.assertEqual(validate_artifact_directory(external, config), external)
        self.assertFalse(external.exists())

    def test_manifest_policy_fields_are_immutable_and_complete(self) -> None:
        fields = ("model_revision", "preprocessing_identity", "processor_config_identity", "normalization_policy", "output_encoding", "embedding_dim")
        for field in fields:
            with self.subTest(field=field):
                payload = self._payload([self._entry(1)])
                policy = dict(payload["policy"])  # type: ignore[arg-type]
                policy[field] = 999 if field == "embedding_dim" else "changed"
                payload["policy"] = policy
                payload["manifest_sha256"] = manifest_digest(payload)
                with self.assertRaises(SigLIP2BatchError) as caught:
                    load_batch_manifest(self._write_manifest(payload))
                self.assertIn(caught.exception.code, {"policy_mismatch", "malformed_manifest"})

    def test_manifest_count_limit_and_acknowledgement_gates(self) -> None:
        payload = self._payload([self._entry(1)])
        payload["entry_count"] = 2
        payload["manifest_sha256"] = manifest_digest(payload)
        with self.assertRaises(SigLIP2BatchError) as caught:
            load_batch_manifest(self._write_manifest(payload))
        self.assertEqual(caught.exception.code, "manifest_count_mismatch")
        manifest = load_batch_manifest(self._write_manifest(self._payload([self._entry(1)])))
        executor = SigLIP2BatchExecutor(self.base / "missing.sqlite", self.config_for(self.base / "fixture.sqlite"), max_rows=1)
        with self.assertRaises(SigLIP2BatchError) as caught:
            executor.apply(manifest, acknowledgement="wrong", manifest_digest_value=manifest.digest, progress_dir=self.base / "evidence", runner=object(), limit=0)
        self.assertEqual(caught.exception.code, "batch_limit_exceeded")

    def config_for(self, fixture: Path) -> AppConfig:
        return AppConfig(database=DatabaseConfig(production_path=self.base / "production.sqlite", fixture_path=fixture), paths=PathsConfig(reports_dir=self.base / "reports"))

    def _create_real_fixture(self) -> tuple[Path, AppConfig, Path, str]:
        root = self.base / "library"
        root.mkdir()
        image = root / "image.jpg"
        Image.new("RGB", (3, 2), (12, 34, 56)).save(image, format="JPEG")
        digest = hashlib.sha256(image.read_bytes()).hexdigest()
        db_path = self.base / "real-fixture.sqlite"
        asset_id = "123e4567-e89b-42d3-a456-426614174099"
        config = AppConfig(database=DatabaseConfig(production_path=self.base / "production.sqlite", fixture_path=db_path), paths=PathsConfig(reports_dir=self.base / "reports"), library_roots=[LibraryRootConfig("ig", "IG", root, database_root_name="ig")])
        details = image.stat()
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript("""
                CREATE TABLE roots(root_name TEXT PRIMARY KEY, path TEXT NOT NULL, role TEXT, enabled INTEGER);
                CREATE TABLE files(file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, root_name TEXT NOT NULL, relative_path TEXT NOT NULL, parent_folder TEXT, filename TEXT, extension TEXT, size_bytes INTEGER, mtime_ns INTEGER, missing INTEGER DEFAULT 0, read_error TEXT);
                CREATE TABLE asset_hashes(file_id INTEGER, hash_algorithm TEXT, content_hash TEXT, status TEXT);
            """)
            conn.execute("INSERT INTO roots VALUES ('ig', ?, 'library', 1)", (str(root),))
            conn.execute("INSERT INTO files(file_id,path,root_name,relative_path,parent_folder,filename,extension,size_bytes,mtime_ns,missing) VALUES (1,?,'ig','image.jpg','','image','.jpg',?,?,0)", (str(image), details.st_size, details.st_mtime_ns))
            conn.execute("INSERT INTO asset_hashes VALUES (1,'sha256',?,'ok')", (digest,))
            conn.commit()
            install_asset_identity_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            insert_asset_identity(conn, 1, asset_id_factory=lambda: asset_id)
            conn.commit()
            install_siglip2_current_receipt_schema(conn, target_path=db_path, config=config)
            conn.commit()
        return db_path, config, image, asset_id

    def _create_multi_fixture(self) -> tuple[Path, AppConfig, list[tuple[int, Path, str]]]:
        root = self.base / "multi-library"
        root.mkdir()
        db_path = self.base / "multi-real.sqlite"
        rows: list[tuple[int, Path, str]] = []
        config = AppConfig(database=DatabaseConfig(production_path=self.base / "production.sqlite", fixture_path=db_path), paths=PathsConfig(reports_dir=self.base / "reports"), library_roots=[LibraryRootConfig("ig", "IG", root, database_root_name="ig")])
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript("""
                CREATE TABLE roots(root_name TEXT PRIMARY KEY, path TEXT NOT NULL, role TEXT, enabled INTEGER);
                CREATE TABLE files(file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, root_name TEXT NOT NULL, relative_path TEXT NOT NULL, parent_folder TEXT, filename TEXT, extension TEXT, size_bytes INTEGER, mtime_ns INTEGER, missing INTEGER DEFAULT 0, read_error TEXT);
                CREATE TABLE asset_hashes(file_id INTEGER, hash_algorithm TEXT, content_hash TEXT, status TEXT);
                CREATE TABLE image_embeddings(file_id INTEGER, model TEXT, embedding BLOB);
                CREATE TABLE file_visual_embeddings(file_id INTEGER, embedding BLOB);
            """)
            conn.execute("INSERT INTO roots VALUES ('ig', ?, 'library', 1)", (str(root),))
            for file_id in (1, 2, 3):
                image = root / f"image{file_id}.jpg"
                Image.new("RGB", (3, 2), (file_id, 20, 30)).save(image, format="JPEG")
                asset_id = f"123e4567-e89b-42d3-a456-4266141741{file_id:02d}"
                details = image.stat()
                digest = hashlib.sha256(image.read_bytes()).hexdigest()
                conn.execute("INSERT INTO files(file_id,path,root_name,relative_path,parent_folder,filename,extension,size_bytes,mtime_ns,missing) VALUES (1,?,'ig',?,'','',? ,?,?,0)".replace("VALUES (1,", "VALUES (?,"), (file_id, str(image), image.name, image.suffix, details.st_size, details.st_mtime_ns))
                conn.execute("INSERT INTO asset_hashes VALUES (?,?,?,'ok')", (file_id, "sha256", digest))
                rows.append((file_id, image, asset_id))
            conn.commit()
            install_asset_identity_schema(conn)
            for file_id, _image, asset_id in rows:
                conn.execute("BEGIN IMMEDIATE")
                insert_asset_identity(conn, file_id, asset_id_factory=lambda value=asset_id: value)
                conn.commit()
            install_siglip2_current_receipt_schema(conn, target_path=db_path, config=config)
            conn.commit()
        return db_path, config, rows

    def test_real_pr_a_pr_b_fixture_runs_exact_schema_and_current_location_preflight(self) -> None:
        db_path, config, image, asset_id = self._create_real_fixture()
        before_db = db_path.read_bytes()
        with closing(sqlite3.connect(db_path)) as conn:
            state = inspect_siglip2_current_receipt_schema(conn)
            self.assertEqual(state["status"], "ready")
            self.assertEqual(state["fingerprint"], siglip2_current_receipt_schema_fingerprint())
        entry = {"file_id": 1, "asset_id": asset_id, "content_sha256": hashlib.sha256(image.read_bytes()).hexdigest(), "size_bytes": image.stat().st_size, "root_name": "ig", "relative_path": "image.jpg"}
        manifest = load_batch_manifest(self._write_manifest(self._payload([entry])))
        preview = preview_batch(manifest, db_path, config)
        self.assertEqual((preview.status, preview.pending, preview.blocked, preview.stale), ("preview", 1, 0, 0))
        self.assertEqual(preview.target_classification, "configured_fixture")
        self.assertEqual(db_path.read_bytes(), before_db)

    def test_real_executor_adapter_writer_persists_one_fixture_row_and_preserves_legacy(self) -> None:
        db_path, config, image, asset_id = self._create_real_fixture()
        before_db = db_path.read_bytes()
        before_media = image.read_bytes()
        digest = hashlib.sha256(before_media).hexdigest()
        entry = {"file_id": 1, "asset_id": asset_id, "content_sha256": digest, "size_bytes": len(before_media), "root_name": "ig", "relative_path": "image.jpg"}
        manifest = load_batch_manifest(self._write_manifest(self._payload([entry])))
        class FakeRunner:
            def infer_whole_image(self, _image, request):
                return SigLIP2InferenceOutput(request.policy.model_identity, request.policy.model_revision, request.policy.preprocessing_identity, request.policy.processor_config_identity, request.policy.normalization_policy, [0.125] * SIGLIP2_WHOLE_IMAGE_DIMENSION)
        result = SigLIP2BatchExecutor(db_path, config).apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest, progress_dir=self.base / "real-evidence", runner=FakeRunner(), limit=1)
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.completed, 1)
        self.assertEqual(len(image.read_bytes()), len(before_media))
        self.assertEqual(hashlib.sha256(image.read_bytes()).hexdigest(), digest)
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {SIGLIP2_CURRENT_RECEIPT_TABLE}").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT asset_id FROM asset_identities WHERE file_id=1").fetchone()[0], asset_id)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        self.assertNotEqual(db_path.read_bytes(), before_db)

    def test_existing_receipt_is_not_reused_when_current_bytes_change(self) -> None:
        db_path, config, image, asset_id = self._create_real_fixture()
        original = image.read_bytes()
        entry = {"file_id": 1, "asset_id": asset_id, "content_sha256": hashlib.sha256(original).hexdigest(),
                 "size_bytes": len(original), "root_name": "ig", "relative_path": "image.jpg"}
        manifest = load_batch_manifest(self._write_manifest(self._payload([entry])))

        class FixtureRunner:
            def infer_whole_image(self, _image, request):
                return SigLIP2InferenceOutput(request.policy.model_identity, request.policy.model_revision,
                                              request.policy.preprocessing_identity, request.policy.processor_config_identity,
                                              request.policy.normalization_policy, [0.125] * SIGLIP2_WHOLE_IMAGE_DIMENSION)

        executor = SigLIP2BatchExecutor(db_path, config)
        args = dict(acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest,
                    progress_dir=self.base / "receipt-drift", limit=1)
        self.assertEqual(executor.apply(manifest, runner=FixtureRunner(), **args).completed, 1)
        self.assertEqual(executor.preview(manifest).already_complete, 1)
        image.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        preview = executor.preview(manifest)
        self.assertEqual((preview.already_complete, preview.stale), (0, 1))
        with self.assertRaises(SigLIP2BatchError) as caught:
            executor.apply(manifest, runner=FixtureRunner(), **args)
        self.assertEqual(caught.exception.code, "preview_blocked")
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(conn.execute(f"SELECT content_sha256 FROM {SIGLIP2_CURRENT_RECEIPT_TABLE}").fetchall(),
                             [(entry["content_sha256"],)])

    def test_configured_l2_receipts_keep_raw_and_separate_recipe_changes(self) -> None:
        from dataclasses import asdict, replace
        from library_manager.model_processing_contract import ModelProcessingConfig
        from library_manager.siglip2_current_location import valid_l2_siglip2_embedding

        recipe_path = Path(__file__).parents[1] / "config" / "siglip2_whole_image_l2_v1.json"
        recipe = ModelProcessingConfig.from_dict(json.loads(recipe_path.read_text(encoding="utf-8")))
        policy = SigLIP2WholeImagePolicy.normalized(recipe)
        db_path, config, image, asset_id = self._create_real_fixture()
        entry = {"file_id": 1, "asset_id": asset_id, "content_sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                 "size_bytes": image.stat().st_size, "root_name": "ig", "relative_path": "image.jpg"}

        def manifest(selected):
            payload = self._payload([entry])
            payload["policy"] = asdict(selected)
            payload["manifest_sha256"] = manifest_digest(payload)
            return load_batch_manifest(self._write_manifest(payload))

        raw_policy = replace(self.policy, model_revision=policy.model_revision,
                             processor_config_identity=policy.processor_config_identity)
        raw, l2 = manifest(raw_policy), manifest(policy)
        executor = SigLIP2BatchExecutor(db_path, config)
        calls = []

        class Runner:
            def infer_whole_image(self, image, request):
                p = request.policy
                calls.append(p.normalization_policy)
                return SigLIP2InferenceOutput(p.model_identity, p.model_revision, p.preprocessing_identity,
                    p.processor_config_identity, p.normalization_policy, [3., 4., *([0.] * 1150)])

        def run(selected):
            return executor.apply(selected, acknowledgement=BATCH_ACKNOWLEDGEMENT,
                                  manifest_digest_value=selected.digest, progress_dir=self.base / "l2-progress",
                                  runner=Runner(), limit=1)

        self.assertEqual(run(raw).completed, 1)
        self.assertEqual(run(l2).completed, 1)
        self.assertEqual(run(l2).already_complete, 1)
        self.assertEqual(len(calls), 2)
        different = replace(recipe, weights_sha256="1" * 64)
        self.assertNotEqual(recipe.fingerprint, different.fingerprint)
        different_manifest = manifest(SigLIP2WholeImagePolicy.normalized(different))
        self.assertEqual(executor.preview(different_manifest).pending, 1)
        with closing(sqlite3.connect(db_path)) as conn:
            vectors = dict(conn.execute(f"SELECT normalization_policy,embedding FROM {SIGLIP2_CURRENT_RECEIPT_TABLE}"))
            self.assertEqual(vectors[raw_policy.normalization_policy][:8], struct.pack("<2f", 3., 4.))
            self.assertEqual(vectors[policy.normalization_policy][:8], struct.pack("<2f", .6, .8))
            self.assertTrue(valid_l2_siglip2_embedding(vectors[policy.normalization_policy]))
            conn.execute(f"UPDATE {SIGLIP2_CURRENT_RECEIPT_TABLE} SET embedding_sha256=? WHERE normalization_policy=?",
                         ("0"*64, policy.normalization_policy))
            conn.commit()
        self.assertEqual(executor.preview(l2).issues[0]["code"], "conflicting_receipt")
        self.assertEqual(executor.preview(raw).already_complete, 1)

    def test_configured_l2_legacy_siglip_row_blocks_before_inference(self) -> None:
        from dataclasses import asdict
        from library_manager.model_processing_contract import ModelProcessingConfig

        recipe_path = Path(__file__).parents[1] / "config" / "siglip2_whole_image_l2_v1.json"
        selected = SigLIP2WholeImagePolicy.normalized(ModelProcessingConfig.from_dict(json.loads(recipe_path.read_text())))
        db_path, config, image, asset_id = self._create_real_fixture()
        legacy = struct.pack("<1152f", 1., *([0.] * 1151))
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("CREATE TABLE image_embeddings(file_id INTEGER, model TEXT, model_kind TEXT, embedding BLOB)")
            conn.execute("INSERT INTO image_embeddings VALUES (1,?,'siglip',?)", (selected.model_identity,legacy))
            conn.commit()
        payload = self._payload([{"file_id": 1, "asset_id": asset_id,
            "content_sha256": hashlib.sha256(image.read_bytes()).hexdigest(), "size_bytes": image.stat().st_size,
            "root_name": "ig", "relative_path": "image.jpg"}])
        payload["policy"] = asdict(selected)
        payload["manifest_sha256"] = manifest_digest(payload)
        manifest = load_batch_manifest(self._write_manifest(payload))
        executor = SigLIP2BatchExecutor(db_path, config)
        self.assertEqual(executor.preview(manifest).issues[0]["code"], "legacy_existing_requires_policy")
        with self.assertRaises(SigLIP2BatchError):
            executor.apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest,
                           progress_dir=self.base / "legacy-guard", runner_factory=lambda _: self.fail("unnecessary inference"), limit=1)
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(conn.execute("SELECT embedding FROM image_embeddings").fetchone()[0], legacy)
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {SIGLIP2_CURRENT_RECEIPT_TABLE}").fetchone()[0], 0)

    def test_real_executor_uses_authoritative_location_after_path_only_move(self) -> None:
        db_path, config, image, asset_id = self._create_real_fixture()
        old_bytes = image.read_bytes()
        old_relative = "image.jpg"
        moved = image.parent / "moved" / "image.jpg"
        moved.parent.mkdir()
        image.rename(moved)
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("UPDATE files SET path=?, relative_path=?, parent_folder=? WHERE file_id=1", (str(moved), "moved\\image.jpg", "moved"))
            conn.commit()
        entry = {"file_id": 1, "asset_id": asset_id, "content_sha256": hashlib.sha256(old_bytes).hexdigest(), "size_bytes": len(old_bytes), "root_name": "ig", "relative_path": old_relative}
        manifest = load_batch_manifest(self._write_manifest(self._payload([entry])))
        class FakeRunner:
            def infer_whole_image(self, _image, request):
                return SigLIP2InferenceOutput(request.policy.model_identity, request.policy.model_revision, request.policy.preprocessing_identity, request.policy.processor_config_identity, request.policy.normalization_policy, [0.2] * SIGLIP2_WHOLE_IMAGE_DIMENSION)
        result = SigLIP2BatchExecutor(db_path, config).apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest, progress_dir=self.base / "move-evidence", runner=FakeRunner(), limit=1)
        self.assertEqual(result.status, "complete")
        self.assertEqual(moved.read_bytes(), old_bytes)
        with closing(sqlite3.connect(db_path)) as conn:
            receipt = conn.execute(f"SELECT file_id, asset_id, content_sha256 FROM {SIGLIP2_CURRENT_RECEIPT_TABLE}").fetchone()
        self.assertEqual(tuple(receipt), (1, asset_id, hashlib.sha256(old_bytes).hexdigest()))

    def test_real_executor_preserves_durable_first_row_and_resumes_after_second_row_failure(self) -> None:
        db_path, config, rows = self._create_multi_fixture()
        entries = [{"file_id": file_id, "asset_id": asset_id, "content_sha256": hashlib.sha256(image.read_bytes()).hexdigest(), "size_bytes": image.stat().st_size, "root_name": "ig", "relative_path": image.name} for file_id, image, asset_id in rows]
        manifest = load_batch_manifest(self._write_manifest(self._payload(entries)))
        first_calls: list[int] = []
        writer_calls: list[int] = []
        class FailingRunner:
            def infer_whole_image(self, _image, request):
                file_id = int(request.input_manifest["file_id"])
                first_calls.append(file_id)
                if file_id == 2:
                    raise SigLIP2BatchError("controlled_failure", "fixture failure after first durable row")
                return SigLIP2InferenceOutput(request.policy.model_identity, request.policy.model_revision, request.policy.preprocessing_identity, request.policy.processor_config_identity, request.policy.normalization_policy, [0.3] * SIGLIP2_WHOLE_IMAGE_DIMENSION)
        real_writer = SigLIP2ResultWriter(db_path, config)
        class CountingWriter:
            def persist(self, result, adapter, *, confirmation_phrase=None):
                writer_calls.append(result.binding.file_id)
                return real_writer.persist(result, adapter, confirmation_phrase=confirmation_phrase)
        executor = SigLIP2BatchExecutor(db_path, config, writer_factory=lambda _path, _config: CountingWriter())
        first = executor.apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest, progress_dir=self.base / "durable-evidence", runner=FailingRunner(), limit=3)
        self.assertEqual((first.status, first.completed, first.blocked), ("blocked", 1, 1))
        self.assertEqual(first_calls, [1, 2])
        self.assertEqual(writer_calls, [1])
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(conn.execute(f"SELECT file_id FROM {SIGLIP2_CURRENT_RECEIPT_TABLE} ORDER BY file_id").fetchall(), [(1,)])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM image_embeddings").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM file_visual_embeddings").fetchone()[0], 0)
        resume_calls: list[int] = []
        resume_writer_calls: list[int] = []
        class ResumeRunner:
            def infer_whole_image(self, _image, request):
                resume_calls.append(int(request.input_manifest["file_id"]))
                return SigLIP2InferenceOutput(request.policy.model_identity, request.policy.model_revision, request.policy.preprocessing_identity, request.policy.processor_config_identity, request.policy.normalization_policy, [0.4] * SIGLIP2_WHOLE_IMAGE_DIMENSION)
        class ResumeWriter:
            def persist(self, result, adapter, *, confirmation_phrase=None):
                resume_writer_calls.append(result.binding.file_id)
                return real_writer.persist(result, adapter, confirmation_phrase=confirmation_phrase)
        resumed = SigLIP2BatchExecutor(db_path, config, writer_factory=lambda _path, _config: ResumeWriter()).apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest, progress_dir=self.base / "resume-evidence", runner=ResumeRunner(), limit=3)
        self.assertEqual((resumed.status, resumed.already_complete, resumed.completed), ("complete", 1, 2))
        self.assertEqual(resume_calls, [2, 3])
        self.assertEqual(resume_writer_calls, [2, 3])
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(conn.execute(f"SELECT file_id FROM {SIGLIP2_CURRENT_RECEIPT_TABLE} ORDER BY file_id").fetchall(), [(1,), (2,), (3,)])

    def test_unconfigured_target_blocks_before_model_factory(self) -> None:
        manifest = load_batch_manifest(self._write_manifest(self._payload([self._entry(1)])))
        config = self.config_for(self.base / "fixture.sqlite")
        calls: list[int] = []
        with self.assertRaises(SigLIP2BatchError) as caught:
            SigLIP2BatchExecutor(self.base / "other.sqlite", config).apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest, progress_dir=self.base / "evidence", runner_factory=lambda _p: calls.append(1), limit=1)
        self.assertEqual(caught.exception.code, "unconfigured_target")
        self.assertEqual(calls, [])

    def test_content_drift_is_stale_and_cannot_rebind(self) -> None:
        db_path, config, image, asset_id = self._create_real_fixture()
        original = image.read_bytes()
        entry = {"file_id": 1, "asset_id": asset_id, "content_sha256": hashlib.sha256(original).hexdigest(), "size_bytes": len(original), "root_name": "ig", "relative_path": "image.jpg"}
        manifest = load_batch_manifest(self._write_manifest(self._payload([entry])))
        image.write_bytes(b"drifted-content")
        calls: list[int] = []
        with self.assertRaises(SigLIP2BatchError) as caught:
            SigLIP2BatchExecutor(db_path, config).apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest, progress_dir=self.base / "drift-evidence", runner_factory=lambda _p: calls.append(1), limit=1)
        self.assertEqual(caught.exception.code, "preview_blocked")
        self.assertEqual(calls, [])
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {SIGLIP2_CURRENT_RECEIPT_TABLE}").fetchone()[0], 0)

    def test_progress_complete_event_never_authorizes_without_db_receipt(self) -> None:
        db_path, config, image, asset_id = self._create_real_fixture()
        payload = self._payload([{"file_id": 1, "asset_id": asset_id, "content_sha256": hashlib.sha256(image.read_bytes()).hexdigest(), "size_bytes": image.stat().st_size, "root_name": "ig", "relative_path": "image.jpg"}])
        manifest = load_batch_manifest(self._write_manifest(payload))
        run_id = "progress-only"
        journal = ProgressJournal(self.base / "progress-only", run_id, manifest.digest, config=config)
        journal.append("row_completed", file_id=1)
        class FakeRunner:
            def infer_whole_image(self, _image, request):
                return SigLIP2InferenceOutput(request.policy.model_identity, request.policy.model_revision, request.policy.preprocessing_identity, request.policy.processor_config_identity, request.policy.normalization_policy, [0.25] * SIGLIP2_WHOLE_IMAGE_DIMENSION)
        result = SigLIP2BatchExecutor(db_path, config).apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest, progress_dir=self.base / "progress-only", runner=FakeRunner(), run_id=run_id, limit=1)
        self.assertEqual((result.status, result.completed), ("complete", 1))

    def test_exact_acknowledgement_is_case_sensitive(self) -> None:
        manifest = load_batch_manifest(self._write_manifest(self._payload([self._entry(1)])))
        executor = SigLIP2BatchExecutor(self.base / "fixture.sqlite", self.config_for(self.base / "fixture.sqlite"))
        executor.preview = lambda _manifest: BatchPreview("preview", manifest.digest, 1, 1, 0, 0, 0, ())  # type: ignore[method-assign]
        for ack in (None, "wrong", BATCH_ACKNOWLEDGEMENT.lower()):
            with self.subTest(ack=ack), self.assertRaises(SigLIP2BatchError) as caught:
                executor.apply(manifest, acknowledgement=ack, manifest_digest_value=manifest.digest, progress_dir=self.base / f"ack-{ack}", limit=1)  # type: ignore[arg-type]
            self.assertEqual(caught.exception.code, "acknowledgement_required")
        result = executor.apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest, progress_dir=self.base / "ack-good", limit=1)
        self.assertEqual(result.status, "complete")

    def test_executor_bound_is_explicit_and_5000_is_the_maximum(self) -> None:
        entries = [self._entry(index + 1) for index in range(5000)]
        manifest = load_batch_manifest(self._write_manifest(self._payload(entries)), max_rows=5000)
        self.assertEqual(len(manifest.entries), 5000)
        over = self._payload(entries + [self._entry(5001)])
        with self.assertRaises(SigLIP2BatchError) as caught:
            load_batch_manifest(self._write_manifest(over), max_rows=5000)
        self.assertEqual(caught.exception.code, "batch_limit_exceeded")

    def test_all_complete_resume_does_not_construct_model(self) -> None:
        payload = self._payload([self._entry(1)])
        manifest = load_batch_manifest(self._write_manifest(payload))
        executor = SigLIP2BatchExecutor(self.base / "fixture.sqlite", self.config_for(self.base / "fixture.sqlite"))
        executor.preview = lambda _manifest: BatchPreview("preview", manifest.digest, 1, 1, 0, 0, 0, ())  # type: ignore[method-assign]
        calls: list[int] = []
        result = executor.apply(manifest, acknowledgement=BATCH_ACKNOWLEDGEMENT, manifest_digest_value=manifest.digest, progress_dir=self.base / "complete-evidence", runner_factory=lambda _policy: calls.append(1), limit=1)
        self.assertEqual(result.status, "complete")
        self.assertEqual(calls, [])

    def test_progress_journal_resume_is_monotonic_and_conflicts_fail_closed(self) -> None:
        config = self.config_for(self.base / "fixture.sqlite")
        directory = self.base / "journal"
        first = ProgressJournal(directory, "run", "e" * 64, config=config)
        first.append("run_started")
        resumed = ProgressJournal(directory, "run", "e" * 64, config=config)
        resumed.append("row_started")
        sequences = [json.loads(line)["sequence"] for line in resumed.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sequences, [1, 2])
        with self.assertRaises(SigLIP2BatchError) as caught:
            ProgressJournal(directory, "run", "f" * 64, config=config)
        self.assertEqual(caught.exception.code, "progress_journal_conflict")

    def test_progress_symlink_to_managed_root_is_rejected(self) -> None:
        root = self.base / "managed"
        root.mkdir()
        config = AppConfig(database=DatabaseConfig(production_path=self.base / "production.sqlite", fixture_path=self.base / "fixture.sqlite"), paths=PathsConfig(reports_dir=self.base / "reports"), library_roots=[LibraryRootConfig("root", "Root", root, database_root_name="root")])
        link = self.base / "external-link"
        try:
            os.symlink(root, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation is unavailable")
        with self.assertRaises(SigLIP2BatchError) as caught:
            validate_artifact_directory(link / "evidence", config)
        self.assertEqual(caught.exception.code, "progress_dir_inside_managed_root")

    def test_runner_rejects_wrong_shape_and_nonfinite_values(self) -> None:
        class Tensor:
            def __init__(self, shape, values): self.ndim, self.shape, self._values = 2, shape, values
            def detach(self): return self
            def to(self, *_args, **_kwargs): return self
            def reshape(self, *_args): return self
            def tolist(self): return self._values
        class Torch:
            float32 = object()
            class inference_mode:
                def __enter__(self): return self
                def __exit__(self, *_args): return False
        for tensor in (Tensor((1, 1151), [0.0] * 1151), Tensor((1, 1152), [float("nan")] * 1152), Tensor((1, 1152), [float("inf")] * 1152)):
            runner = TransformersSigLIP2Runner.__new__(TransformersSigLIP2Runner)
            runner.policy, runner.device_name, runner._torch = self.policy, "cpu", Torch()
            runner._processor = lambda **_kwargs: {"pixel_values": SimpleNamespace(to=lambda _device: object())}
            runner._model = SimpleNamespace(get_image_features=lambda **_kwargs: SimpleNamespace(pooler_output=tensor))
            with self.subTest(shape=tensor.shape), self.assertRaises(SigLIP2BatchError) as caught:
                runner.infer_whole_image(object(), SimpleNamespace())
            self.assertEqual(caught.exception.code, "invalid_pooler_output")


if __name__ == "__main__":
    unittest.main()
