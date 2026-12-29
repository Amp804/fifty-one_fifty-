"""Bounded, restartable whole-image SigLIP2 batch execution.

This module is deliberately an orchestration seam.  It does not add a queue or
database state table: the reviewed receipt table is the durable completion
record, while the JSONL journal is operator evidence only.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, asdict
from datetime import UTC, datetime
import hashlib
from importlib.metadata import version
import json
import math
from pathlib import Path
import sqlite3
import platform
import time
import uuid
from pathlib import PureWindowsPath
from typing import Any, Callable, Mapping, Protocol, Sequence

from library_manager.config import AppConfig, load_config
from library_manager.model_processing_contract import ModelProcessingConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.model_input import CurrentModelInputAdapter, ModelInputBinding, ModelInputError
from library_manager.siglip2_current_location import (
    SIGLIP2_NO_NORMALIZATION_POLICY,
    SIGLIP2_L2_NORMALIZATION_POLICY,
    SIGLIP2_OUTPUT_ENCODING,
    SIGLIP2_PREPROCESSING_POLICY,
    SIGLIP2_WHOLE_IMAGE_DIMENSION,
    SIGLIP2_WHOLE_IMAGE_MODEL,
    SigLIP2InferenceOutput,
    SigLIP2InferenceRequest,
    SigLIP2WholeImagePolicy,
    run_verified_siglip2_whole_image,
    valid_l2_siglip2_embedding,
)
from library_manager.siglip2_result_persistence import (
    SIGLIP2_CURRENT_RECEIPT_TABLE,
    SIGLIP2_PRODUCTION_CONFIRMATION,
    SigLIP2PersistenceError,
    SigLIP2ResultWriter,
    inspect_siglip2_current_receipt_schema,
    legacy_whole_image_exists,
    siglip2_current_receipt_schema_fingerprint,
)
from library_manager.path_identity import canonical_absolute_path_key, path_is_equal_or_beneath


BATCH_MANIFEST_VERSION = "siglip2_whole_image_batch.v1"
BATCH_ACKNOWLEDGEMENT = "RUN_SIGLIP2_BATCH"
DEFAULT_MAX_BATCH_ROWS = 5_000


class SigLIP2BatchError(RuntimeError):
    """A manifest or batch operation was not safe to continue."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


class AmbiguousCommitError(SigLIP2BatchError):
    """The writer cannot prove whether its transaction committed."""

    def __init__(self, message: str = "Commit outcome is indeterminate.", **details: Any) -> None:
        super().__init__("commit_indeterminate", message, **details)


class BatchRunner(Protocol):
    def infer_whole_image(self, image: Any, request: SigLIP2InferenceRequest) -> SigLIP2InferenceOutput:
        ...


@dataclass(frozen=True, slots=True)
class BatchManifest:
    version: str
    policy: SigLIP2WholeImagePolicy
    entries: tuple[dict[str, Any], ...]
    digest: str
    selection: str | None = None


@dataclass(frozen=True, slots=True)
class BatchPreview:
    status: str
    manifest_digest: str
    manifest_count: int
    already_complete: int
    pending: int
    stale: int
    blocked: int
    issues: tuple[dict[str, Any], ...]
    target_classification: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"issues": list(self.issues)}


@dataclass(frozen=True, slots=True)
class BatchRunResult:
    status: str
    run_id: str
    manifest_digest: str
    attempted: int
    completed: int
    already_complete: int
    blocked: int
    elapsed_seconds: float
    model_load_seconds: float
    inference_seconds: float
    persistence_seconds: float
    images_per_second: float
    estimated_remaining_seconds: float | None
    failure: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _canonical_payload(payload: Mapping[str, Any]) -> bytes:
    value = {str(key): item for key, item in payload.items() if key != "manifest_sha256"}
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def manifest_digest(payload: Mapping[str, Any]) -> str:
    """Digest the manifest without trusting the self-authored digest field."""

    return hashlib.sha256(_canonical_payload(payload)).hexdigest()


def _require_text(value: Any, field: str) -> str:
    if type(value) is not str or not value.strip():
        raise SigLIP2BatchError("malformed_manifest", f"{field} must be a non-empty string.")
    return value


def load_batch_manifest(path: str | Path, *, expected_digest: str | None = None,
                        max_rows: int = DEFAULT_MAX_BATCH_ROWS) -> BatchManifest:
    """Load and validate one immutable JSON manifest."""

    manifest_path = Path(path)
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SigLIP2BatchError("malformed_manifest", "Manifest is not valid UTF-8 JSON.") from exc
    if not isinstance(payload, dict):
        raise SigLIP2BatchError("malformed_manifest", "Manifest root must be an object.")
    if payload.get("version") != BATCH_MANIFEST_VERSION:
        raise SigLIP2BatchError("manifest_version_mismatch", f"version must be {BATCH_MANIFEST_VERSION!r}.")
    entries = payload.get("entries", payload.get("candidates"))
    if not isinstance(entries, list):
        raise SigLIP2BatchError("malformed_manifest", "Manifest entries must be an array.")
    declared_count = payload.get("entry_count", payload.get("candidate_count"))
    if declared_count is not None and (type(declared_count) is not int or declared_count != len(entries)):
        raise SigLIP2BatchError("manifest_count_mismatch", "Manifest declared count differs from entries.")
    if not entries or len(entries) > max_rows:
        raise SigLIP2BatchError("batch_limit_exceeded", f"Manifest must contain 1..{max_rows} entries.", count=len(entries))
    supplied = payload.get("manifest_sha256")
    if type(supplied) is not str or len(supplied) != 64 or any(c not in "0123456789abcdef" for c in supplied):
        raise SigLIP2BatchError("manifest_digest_missing", "Manifest must contain a lowercase manifest_sha256.")
    calculated = manifest_digest(payload)
    if supplied != calculated:
        raise SigLIP2BatchError("manifest_digest_mismatch", "Manifest digest does not match its immutable contents.", expected=expected_digest, observed=supplied, calculated=calculated)
    if expected_digest is not None and supplied != expected_digest:
        raise SigLIP2BatchError("manifest_digest_mismatch", "Manifest digest is not the authorized digest.", expected=expected_digest, observed=supplied)
    policy_data = payload.get("policy")
    if not isinstance(policy_data, dict):
        raise SigLIP2BatchError("policy_missing", "Manifest must bind the complete SigLIP2 policy.")
    try:
        processing_config = policy_data.get("processing_config")
        policy = SigLIP2WholeImagePolicy(
            model_identity=policy_data.get("model_identity", SIGLIP2_WHOLE_IMAGE_MODEL),
            model_revision=_require_text(policy_data.get("model_revision"), "model_revision"),
            preprocessing_identity=_require_text(policy_data.get("preprocessing_identity"), "preprocessing_identity"),
            processor_config_identity=_require_text(policy_data.get("processor_config_identity"), "processor_config_identity"),
            normalization_policy=_require_text(policy_data.get("normalization_policy"), "normalization_policy"),
            output_encoding=policy_data.get("output_encoding", SIGLIP2_OUTPUT_ENCODING),
            embedding_dim=policy_data.get("embedding_dim", SIGLIP2_WHOLE_IMAGE_DIMENSION),
            processing_config=None if processing_config is None else ModelProcessingConfig.from_dict(processing_config),
        )
    except (TypeError, ValueError, SigLIP2BatchError) as exc:
        if isinstance(exc, SigLIP2BatchError):
            raise
        raise SigLIP2BatchError("policy_mismatch", "Manifest policy is invalid.") from exc
    seen: set[int] = set()
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(entries):
        if not isinstance(raw, dict):
            raise SigLIP2BatchError("malformed_manifest", "Manifest entry must be an object.", index=index)
        try:
            file_id = raw["file_id"]
            if type(file_id) is not int or file_id <= 0:
                raise ValueError
            if file_id in seen:
                raise SigLIP2BatchError("duplicate_file_id", "Manifest contains duplicate file_id.", file_id=file_id)
            seen.add(file_id)
            asset_id = _require_text(raw["asset_id"], "asset_id")
            content_hash = _require_text(raw.get("content_sha256", raw.get("content_hash")), "content_sha256")
            if len(content_hash) != 64 or any(c not in "0123456789abcdef" for c in content_hash):
                raise ValueError
            size = raw["size_bytes"]
            if type(size) is not int or size < 0:
                raise ValueError
            root = _require_text(raw["root_name"], "root_name")
            rel = _require_text(raw["relative_path"], "relative_path")
            windows_rel = PureWindowsPath(rel)
            if Path(rel).is_absolute() or windows_rel.is_absolute() or windows_rel.drive or windows_rel.root or rel in {".", ".."}:
                raise ValueError
            item = {"file_id": file_id, "asset_id": asset_id, "content_sha256": content_hash,
                    "size_bytes": size, "root_name": root, "relative_path": rel}
            if "mtime_ns" in raw:
                if type(raw["mtime_ns"]) is not int or raw["mtime_ns"] < 0:
                    raise ValueError
                item["mtime_ns"] = raw["mtime_ns"]
            if "reason" in raw:
                item["reason"] = str(raw["reason"])
            normalized.append(item)
        except KeyError as exc:
            raise SigLIP2BatchError("malformed_manifest", f"Manifest entry lacks {exc.args[0]}.", index=index) from exc
        except (TypeError, ValueError) as exc:
            raise SigLIP2BatchError("malformed_manifest", "Manifest entry contains invalid fields.", index=index) from exc
    return BatchManifest(BATCH_MANIFEST_VERSION, policy, tuple(normalized), supplied, payload.get("selection"))


def _receipt_exists(conn: Any, entry: Mapping[str, Any], policy: SigLIP2WholeImagePolicy) -> bool:
    normalized = policy.normalization_policy == SIGLIP2_L2_NORMALIZATION_POLICY
    metadata = ", normalization_policy, output_encoding, embedding_dim, embedding, embedding_sha256" if normalized else ""
    row = conn.execute(
        f"SELECT content_sha256, asset_id, byte_count{metadata} FROM {SIGLIP2_CURRENT_RECEIPT_TABLE} "
        "WHERE file_id=? AND model_identity=? AND model_revision=? AND preprocessing_identity=? AND processor_config_identity=?",
        (entry["file_id"], policy.model_identity, policy.model_revision, policy.preprocessing_identity, policy.processor_config_identity),
    ).fetchone()
    if row is None:
        return False
    # Existing receipt is complete only when it still binds the manifest's bytes
    # and identity.  A changed receipt is a block, never a silent overwrite.
    if str(row["content_sha256"]) != entry["content_sha256"] or str(row["asset_id"]) != entry["asset_id"] or int(row["byte_count"]) != entry["size_bytes"]:
        raise SigLIP2BatchError("conflicting_receipt", "Trusted receipt conflicts with manifest facts.", file_id=entry["file_id"])
    if normalized and (
        row["normalization_policy"] != policy.normalization_policy
        or row["output_encoding"] != policy.output_encoding
        or row["embedding_dim"] != policy.embedding_dim
        or not isinstance(row["embedding"], bytes)
        or not valid_l2_siglip2_embedding(row["embedding"])
        or hashlib.sha256(row["embedding"]).hexdigest() != row["embedding_sha256"]
    ):
        raise SigLIP2BatchError("conflicting_receipt", "Normalized receipt failed output verification.", file_id=entry["file_id"])
    return True


def preview_batch(manifest: BatchManifest, db_path: str | Path, config: AppConfig,
                  *, query_timeout_ms: int = 30_000) -> BatchPreview:
    """Validate manifest facts against a query-only SQLite snapshot."""

    resolved_db = Path(db_path).resolve()
    production_db = config.database.production_path.resolve()
    fixture_db = config.database.fixture_path.resolve()
    target_classification = "configured_production" if resolved_db == production_db else (
        "configured_fixture" if resolved_db == fixture_db else "unconfigured_target"
    )
    if target_classification == "unconfigured_target":
        raise SigLIP2BatchError("unconfigured_target", "SQLite target is neither configured production nor fixture database.")
    db = ReadOnlySQLite(db_path, query_timeout_ms=query_timeout_ms)
    issues: list[dict[str, Any]] = []
    adapter = CurrentModelInputAdapter(db, config)
    complete = pending = stale = blocked = 0
    with db.read_snapshot() as conn:
        schema = inspect_siglip2_current_receipt_schema(conn)
        if schema.get("status") != "ready" or schema.get("fingerprint") != siglip2_current_receipt_schema_fingerprint():
            raise SigLIP2BatchError(
                "receipt_schema_unavailable",
                "The exact reviewed SigLIP2 receipt schema is absent or incompatible.",
                schema_status=schema.get("status"),
                schema_fingerprint=schema.get("fingerprint"),
                expected_fingerprint=siglip2_current_receipt_schema_fingerprint(),
            )
        for entry in manifest.entries:
            try:
                row = conn.execute(
                    "SELECT f.root_name, f.relative_path, f.size_bytes, f.mtime_ns, ai.asset_id "
                    "FROM files AS f LEFT JOIN asset_identities AS ai ON ai.file_id=f.file_id WHERE f.file_id=?",
                    (entry["file_id"],),
                ).fetchone()
                if row is None or str(row["asset_id"] or "") != entry["asset_id"]:
                    raise SigLIP2BatchError("asset_identity_mismatch", "Current file identity differs from manifest.", file_id=entry["file_id"])
                has_receipt = _receipt_exists(conn, entry, manifest.policy)
                current_hash = conn.execute("SELECT content_hash FROM asset_hashes WHERE file_id=? AND hash_algorithm='sha256' AND status='ok'", (entry["file_id"],)).fetchone()
                if current_hash is not None and str(current_hash[0]) != entry["content_sha256"]:
                    raise SigLIP2BatchError("stale_manifest", "Current authoritative content hash differs from manifest.", file_id=entry["file_id"])
                if row["size_bytes"] is not None and int(row["size_bytes"]) != entry["size_bytes"]:
                    raise SigLIP2BatchError("stale_manifest", "Current registered size differs from manifest.", file_id=entry["file_id"])
                if "mtime_ns" in entry and row["mtime_ns"] is not None and int(row["mtime_ns"]) != entry["mtime_ns"]:
                    raise SigLIP2BatchError("stale_manifest", "Current registered mtime differs from manifest.", file_id=entry["file_id"])
                binding = ModelInputBinding(
                    file_id=entry["file_id"], asset_id=entry["asset_id"], expected_content_sha256=entry["content_sha256"],
                    expected_size_bytes=entry["size_bytes"], job_id="preview", model_identity=manifest.policy.model_identity,
                    model_revision=manifest.policy.model_revision, preprocessing_identity=manifest.policy.preprocessing_identity,
                )
                try:
                    verified = adapter.open(binding)
                    verified.close()
                except ModelInputError as exc:
                    if exc.code in {"stale_model_input", "current_location_changed"}:
                        raise SigLIP2BatchError("stale_manifest", str(exc), file_id=entry["file_id"]) from exc
                    raise SigLIP2BatchError("current_input_blocked", str(exc), file_id=entry["file_id"]) from exc
                if has_receipt:
                    complete += 1
                elif manifest.policy.processing_config is not None and legacy_whole_image_exists(
                    conn, entry["file_id"], manifest.policy.model_identity
                ):
                    raise SigLIP2BatchError("legacy_existing_requires_policy", "Existing legacy result requires review before inference.", file_id=entry["file_id"])
                else:
                    pending += 1
            except SigLIP2BatchError as exc:
                code = exc.code
                if code == "stale_manifest": stale += 1
                else: blocked += 1
                issues.append({"file_id": entry["file_id"], "code": code, "message": str(exc), **exc.details})
    return BatchPreview("preview", manifest.digest, len(manifest.entries), complete, pending, stale, blocked, tuple(issues), target_classification)


def validate_artifact_directory(directory: str | Path, config: AppConfig) -> Path:
    """Validate an explicit evidence directory before creating it."""

    if not isinstance(directory, (str, Path)) or not str(directory).strip():
        raise SigLIP2BatchError("progress_dir_required", "An explicit progress directory is required.")
    candidate = Path(directory)
    if not candidate.is_absolute():
        raise SigLIP2BatchError("progress_dir_must_be_absolute", "Progress directory must be absolute.")
    if candidate.exists() and not candidate.is_dir():
        raise SigLIP2BatchError("progress_dir_not_directory", "Progress path exists but is not a directory.")
    try:
        resolved_candidate = candidate.resolve(strict=False)
    except OSError as exc:
        raise SigLIP2BatchError("progress_dir_unresolvable", "Progress directory cannot be resolved safely.") from exc
    for root_config in config.library_roots:
        if not root_config.enabled:
            continue
        root = Path(root_config.path)
        try:
            resolved_root = root.resolve(strict=False)
        except OSError as exc:
            raise SigLIP2BatchError("managed_root_unresolvable", "A configured managed root cannot be resolved safely.") from exc
        if path_is_equal_or_beneath(resolved_candidate, resolved_root):
            raise SigLIP2BatchError(
                "progress_dir_inside_managed_root",
                "Progress evidence must be external to every configured managed media root.",
                managed_root=canonical_absolute_path_key(resolved_root),
            )
    # Existing symlinks/reparse points are allowed only when their resolved
    # destination is proven external above; unresolved links fail closed.
    current = candidate
    while True:
        if current.exists() and current.is_symlink():
            try:
                current.resolve(strict=True)
            except OSError as exc:
                raise SigLIP2BatchError("progress_dir_reparse_unresolved", "Progress directory contains an unresolved reparse path.") from exc
        parent = current.parent
        if parent == current:
            break
        current = parent
    return candidate


class ProgressJournal:
    """Append-only evidence; never consulted as completion authority."""

    def __init__(self, directory: str | Path, run_id: str, manifest_digest_value: str, *, config: AppConfig) -> None:
        self.directory = validate_artifact_directory(directory, config)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / f"siglip2_batch_{run_id}.jsonl"
        self.run_id = run_id
        self.manifest_digest = manifest_digest_value
        self.sequence = 0
        if self.path.exists():
            try:
                lines = self.path.read_text(encoding="utf-8").splitlines()
                if lines:
                    last = json.loads(lines[-1])
                    if last.get("run_id") != self.run_id or last.get("manifest_digest") != self.manifest_digest:
                        raise SigLIP2BatchError("progress_journal_conflict", "Existing journal belongs to another run or manifest.")
                    sequence = last.get("sequence")
                    if type(sequence) is not int or sequence < 0:
                        raise ValueError("invalid sequence")
                    self.sequence = sequence
            except SigLIP2BatchError:
                raise
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                raise SigLIP2BatchError("progress_journal_invalid", "Existing progress journal is not valid append-only evidence.") from exc

    def append(self, event: str, **fields: Any) -> None:
        self.sequence += 1
        payload = {"run_id": self.run_id, "manifest_digest": self.manifest_digest, "sequence": self.sequence,
                   "event": event, "timestamp": datetime.now(UTC).isoformat(), **fields}
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n")


class SigLIP2BatchExecutor:
    """Execute a validated manifest sequentially, one receipt transaction per file."""

    def __init__(self, db_path: str | Path, config: AppConfig | None = None, *, max_rows: int = DEFAULT_MAX_BATCH_ROWS,
                 adapter_factory: Callable[[ReadOnlySQLite, AppConfig], CurrentModelInputAdapter] | None = None,
                 writer_factory: Callable[[str | Path, AppConfig], SigLIP2ResultWriter] | None = None) -> None:
        self.db_path = Path(db_path)
        self.config = config or load_config()
        self.max_rows = int(max_rows)
        self.adapter_factory = adapter_factory or (lambda db, cfg: CurrentModelInputAdapter(db, cfg))
        self.writer_factory = writer_factory or (lambda path, cfg: SigLIP2ResultWriter(path, cfg))

    def preview(self, manifest: BatchManifest) -> BatchPreview:
        if len(manifest.entries) > self.max_rows:
            raise SigLIP2BatchError("batch_limit_exceeded", "Manifest exceeds executor maximum.")
        return preview_batch(manifest, self.db_path, self.config)

    def apply(self, manifest: BatchManifest, *, acknowledgement: str, manifest_digest_value: str,
              progress_dir: str | Path, runner: BatchRunner | None = None,
              runner_factory: Callable[[SigLIP2WholeImagePolicy], BatchRunner] | None = None,
              run_id: str | None = None, limit: int | None = None) -> BatchRunResult:
        if manifest_digest_value != manifest.digest:
            raise SigLIP2BatchError("manifest_digest_mismatch", "Apply digest does not match the loaded manifest.")
        if limit is None or type(limit) is not int or limit <= 0 or limit > self.max_rows or len(manifest.entries) > limit:
            raise SigLIP2BatchError("batch_limit_exceeded", "Apply requires an explicit bounded limit.")
        validate_artifact_directory(progress_dir, self.config)
        preview = self.preview(manifest)
        if preview.stale or preview.blocked:
            raise SigLIP2BatchError("preview_blocked", "Manifest preview contains stale or blocked rows.", preview=preview.to_dict())
        if acknowledgement != BATCH_ACKNOWLEDGEMENT:
            raise SigLIP2BatchError("acknowledgement_required", "Exact batch acknowledgement is required.")
        run_id = run_id or str(uuid.uuid4())
        journal = ProgressJournal(progress_dir, run_id, manifest.digest, config=self.config)
        journal.append("run_started", manifest_count=len(manifest.entries), policy=manifest.policy.model_identity)
        started = time.perf_counter()
        inference_seconds = persistence_seconds = 0.0
        attempted = completed = already_complete = blocked = 0
        if preview.pending == 0:
            already_complete = len(manifest.entries)
            elapsed = time.perf_counter() - started
            journal.append("run_complete", attempted=0, completed=0, already_complete=already_complete)
            return BatchRunResult("complete", run_id, manifest.digest, 0, 0, already_complete, 0,
                                  elapsed, 0.0, 0.0, 0.0, 0.0, 0.0)
        # The model factory is invoked exactly once, after all preflight gates.
        active_runner = runner
        model_load_seconds = 0.0
        if preview.pending and active_runner is None and runner_factory is None:
            raise SigLIP2BatchError("runner_required", "Apply requires an already configured pinned model runner.")
        db = ReadOnlySQLite(self.db_path)
        adapter = self.adapter_factory(db, self.config)
        writer = self.writer_factory(self.db_path, self.config)
        try:
            for entry in manifest.entries:
                row_started = time.perf_counter()
                binding = ModelInputBinding(file_id=entry["file_id"], asset_id=entry["asset_id"], expected_content_sha256=entry["content_sha256"],
                                            expected_size_bytes=entry["size_bytes"], job_id=run_id,
                                            model_identity=manifest.policy.model_identity, model_revision=manifest.policy.model_revision,
                                            preprocessing_identity=manifest.policy.preprocessing_identity)
                try:
                    with db.read_snapshot() as conn:
                        if _receipt_exists(conn, entry, manifest.policy):
                            already_complete += 1
                            journal.append("already_complete", file_id=entry["file_id"])
                            continue
                        if manifest.policy.processing_config is not None and legacy_whole_image_exists(
                            conn, entry["file_id"], manifest.policy.model_identity
                        ):
                            raise SigLIP2BatchError("legacy_existing_requires_policy", "Existing legacy result requires review before inference.", file_id=entry["file_id"])
                    attempted += 1
                    journal.append("row_started", file_id=entry["file_id"])
                    if active_runner is None:
                        model_start = time.perf_counter()
                        active_runner = runner_factory(manifest.policy)  # type: ignore[misc]
                        model_load_seconds += time.perf_counter() - model_start
                    infer_start = time.perf_counter()
                    result = run_verified_siglip2_whole_image(binding, adapter, active_runner, manifest.policy)
                    inference_seconds += time.perf_counter() - infer_start
                    persist_start = time.perf_counter()
                    confirmation = SIGLIP2_PRODUCTION_CONFIRMATION if self.db_path.resolve() == self.config.database.production_path.resolve() else None
                    persisted = writer.persist(result, adapter, confirmation_phrase=confirmation)
                    persistence_seconds += time.perf_counter() - persist_start
                    if persisted.status not in {"persisted", "already_current"}:
                        raise SigLIP2BatchError("persistence_rejected", f"Writer returned {persisted.status}.", file_id=entry["file_id"])
                    if persisted.status == "persisted":
                        completed += 1
                    else:
                        already_complete += 1
                    journal.append("row_completed", file_id=entry["file_id"], persistence_status=persisted.status)
                except BaseException as exc:
                    code = getattr(exc, "code", "batch_row_failed")
                    details = getattr(exc, "details", {})
                    blocked += 1
                    ambiguous = code in {"commit_indeterminate", "ambiguous_commit", "commit_outcome_unknown"}
                    journal.append("row_blocked", file_id=entry["file_id"], code=code, ambiguous=ambiguous, message=str(exc))
                    journal.append("run_stopped", file_id=entry["file_id"], code=code, ambiguous=ambiguous)
                    elapsed = time.perf_counter() - started
                    return BatchRunResult("indeterminate" if ambiguous else "blocked", run_id, manifest.digest, attempted, completed,
                                          already_complete, blocked, elapsed, model_load_seconds, inference_seconds, persistence_seconds,
                                          completed / elapsed if elapsed else 0.0, None, {"file_id": entry["file_id"], "code": code, "message": str(exc), **details})
                _ = row_started
            elapsed = time.perf_counter() - started
            journal.append("run_complete", attempted=attempted, completed=completed, already_complete=already_complete)
            return BatchRunResult("complete", run_id, manifest.digest, attempted, completed, already_complete, blocked,
                                  elapsed, model_load_seconds, inference_seconds, persistence_seconds, completed / elapsed if elapsed else 0.0, 0.0)
        finally:
            # ReadOnlySQLite owns only read descriptors; no SQLite state is kept
            # by the executor between files.
            del adapter, writer


class TransformersSigLIP2Runner:
    """Lazy, pinned Transformers runner used by an authorized local operator."""

    def __init__(self, policy: SigLIP2WholeImagePolicy, *, device: str = "cuda", dtype: str = "float16") -> None:
        self.policy = policy
        self.device_name = device
        self.dtype_name = dtype
        self._processor: Any = None
        self._model: Any = None
        self._torch: Any = None
        self._load()

    def _load(self) -> None:
        if self.device_name.startswith("cuda"):
            try:
                import torch
                if not torch.cuda.is_available():
                    raise SigLIP2BatchError("cuda_unavailable", "CUDA was requested but is unavailable.")
            except SigLIP2BatchError:
                raise
            except Exception as exc:
                raise SigLIP2BatchError("cuda_unavailable", "CUDA runtime could not be inspected.") from exc
        try:
            import torch
            from transformers import AutoModel, AutoProcessor
            self._torch = torch
            torch_dtype = getattr(torch, self.dtype_name)
            if self.policy.processing_config is None:
                self._processor = AutoProcessor.from_pretrained(SIGLIP2_WHOLE_IMAGE_MODEL, revision=self.policy.model_revision)
                self._model = AutoModel.from_pretrained(SIGLIP2_WHOLE_IMAGE_MODEL, revision=self.policy.model_revision, torch_dtype=torch_dtype)
            else:
                snapshot = self._verified_snapshot()
                self._processor = AutoProcessor.from_pretrained(snapshot, local_files_only=True)
                self._model = AutoModel.from_pretrained(snapshot, local_files_only=True, use_safetensors=True, torch_dtype=torch_dtype)
            self._model.to(self.device_name)
            self._model.eval()
        except SigLIP2BatchError:
            raise
        except Exception as exc:
            raise SigLIP2BatchError("model_load_failed", "Pinned SigLIP2 model could not be loaded.") from exc

    def _verified_snapshot(self) -> Path:
        from huggingface_hub import snapshot_download

        config = self.policy.processing_config
        assert config is not None
        dependencies = dict(config.dependencies)
        required = {"python", "torch", "torchvision", "transformers", "pillow", "numpy", "safetensors", "huggingface-hub"}
        if not required.issubset(dependencies):
            raise SigLIP2BatchError("processing_config_mismatch", "Required runtime dependencies are not pinned.")
        if (self.dtype_name != config.inference_precision or config.input_precision != "processor_dtype_preserved_v1"
                or self.dtype_name != "float16" or not self.device_name.startswith("cuda")):
            raise SigLIP2BatchError("processing_config_mismatch", "This normalized recipe requires FP16 CUDA with processor tensor dtypes preserved.")
        for name, expected in config.dependencies:
            installed = platform.python_version() if name == "python" else version(name)
            if installed != expected:
                raise SigLIP2BatchError("runtime_version_mismatch", f"{name} is {installed}, expected {expected}.")
        snapshot = Path(snapshot_download(
            repo_id=config.model_identity, revision=config.checkpoint_revision, local_files_only=True
        ))
        files = dict(config.processor_files)
        required_files = {"config.json", "preprocessor_config.json", "special_tokens_map.json",
                          "tokenizer.json", "tokenizer.model", "tokenizer_config.json"}
        if not required_files.issubset(files) or "model.safetensors" in files:
            raise SigLIP2BatchError("processing_config_mismatch", "Processor or model configuration inputs are not pinned.")
        files["model.safetensors"] = config.weights_sha256
        unpinned = [p.name for p in snapshot.iterdir() if p.is_file()
                    and p.suffix.lower() in {".json", ".model", ".safetensors", ".py", ".bin"} and p.name not in files]
        if unpinned:
            raise SigLIP2BatchError("processing_config_mismatch", "Cache contains unpinned model or processor inputs.", files=sorted(unpinned))
        for name, expected in files.items():
            with (snapshot / name).open("rb") as handle:
                observed = hashlib.file_digest(handle, "sha256").hexdigest()
            if observed != expected:
                raise SigLIP2BatchError("model_file_checksum_mismatch", f"Cached artifact {name} does not match its pin.")
        return snapshot

    def infer_whole_image(self, image: Any, request: SigLIP2InferenceRequest) -> SigLIP2InferenceOutput:
        try:
            inputs = self._processor(images=image, return_tensors="pt")
            inputs = {key: value.to(self.device_name) for key, value in inputs.items()}
            with self._torch.inference_mode():
                outputs = self._model.get_image_features(**inputs)
            # Explicit selection is intentional.  A tensor must never be used
            # as a Python truth value fallback.
            values_tensor = getattr(outputs, "pooler_output", None)
            if values_tensor is None:
                raise SigLIP2BatchError("missing_pooler_output", "Pinned model output has no pooler_output.")
            if getattr(values_tensor, "ndim", None) != 2 or int(values_tensor.shape[0]) != 1 or int(values_tensor.shape[1]) != SIGLIP2_WHOLE_IMAGE_DIMENSION:
                raise SigLIP2BatchError("invalid_pooler_output", "pooler_output is not [1, 1152].")
            values = values_tensor.detach().to("cpu", dtype=self._torch.float32).reshape(-1).tolist()
            if len(values) != SIGLIP2_WHOLE_IMAGE_DIMENSION or not all(math.isfinite(float(value)) for value in values):
                raise SigLIP2BatchError("invalid_pooler_output", "pooler_output contains invalid values.")
            return SigLIP2InferenceOutput(SIGLIP2_WHOLE_IMAGE_MODEL, self.policy.model_revision, self.policy.preprocessing_identity,
                                          self.policy.processor_config_identity, self.policy.normalization_policy, values)
        except SigLIP2BatchError:
            raise
        except Exception as exc:
            raise SigLIP2BatchError("model_inference_failed", "Pinned SigLIP2 inference failed.") from exc


__all__ = [
    "BATCH_ACKNOWLEDGEMENT", "BATCH_MANIFEST_VERSION", "DEFAULT_MAX_BATCH_ROWS", "AmbiguousCommitError", "BatchManifest", "BatchPreview",
    "BatchRunResult", "ProgressJournal", "SigLIP2BatchError", "SigLIP2BatchExecutor", "TransformersSigLIP2Runner",
    "load_batch_manifest", "manifest_digest", "preview_batch",
]
