"""Safe current-location inputs for model workers.

Model work is bound to the immutable ``file_id``/``asset_id`` pair and to the
bytes observed when the work was queued.  Physical paths are resolved again at
execution time and are never part of the binding contract.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Any, BinaryIO, Callable

from library_manager.asset_identity import read_asset_identities, validate_asset_id
from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import (
    CurrentFileLocationError,
    CurrentFileLocationResolver,
    ResolvedCurrentFileLocation,
    VerifiedCurrentFileRead,
)


SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
SHA256_ALGORITHM = "sha256"


class ModelInputError(ValueError):
    """A model input could not be proven safe for the requested work."""

    def __init__(self, code: str, message: str, **details: Any):
        super().__init__(message)
        self.code = code
        self.details = details

    def operator_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), **self.details}


@dataclass(frozen=True, slots=True)
class ModelInputBinding:
    """Immutable facts that identify one queued model input.

    The binding intentionally has no physical path.  A path observed during
    execution is returned separately as provenance and is never authoritative.
    """

    file_id: int
    asset_id: str
    expected_content_sha256: str
    job_id: str
    model_identity: str
    model_revision: str
    preprocessing_identity: str
    expected_size_bytes: int | None = None

    def __post_init__(self) -> None:
        if type(self.file_id) is not int or self.file_id <= 0:
            raise ModelInputError("invalid_file_id", "file_id must be a positive integer.")
        try:
            validate_asset_id(self.asset_id)
        except ValueError as exc:
            raise ModelInputError("invalid_asset_id", str(exc)) from exc
        if type(self.expected_content_sha256) is not str or not SHA256_RE.fullmatch(
            self.expected_content_sha256
        ):
            raise ModelInputError(
                "invalid_content_sha256",
                "expected_content_sha256 must be a lowercase SHA-256.",
            )
        for field_name in (
            "job_id",
            "model_identity",
            "model_revision",
            "preprocessing_identity",
        ):
            value = getattr(self, field_name)
            if type(value) is not str or not value.strip():
                raise ModelInputError(
                    "invalid_binding",
                    f"{field_name} must be a non-empty string.",
                )
        if self.expected_size_bytes is not None and (
            type(self.expected_size_bytes) is not int or self.expected_size_bytes < 0
        ):
            raise ModelInputError(
                "invalid_expected_size",
                "expected_size_bytes must be a non-negative integer when supplied.",
            )

    def remote_manifest(self, *, byte_count: int | None = None) -> dict[str, Any]:
        """Return the path-free facts suitable for a future remote worker."""

        if byte_count is not None and (type(byte_count) is not int or byte_count < 0):
            raise ModelInputError(
                "invalid_byte_count",
                "byte_count must be a non-negative integer when supplied.",
            )
        if (
            byte_count is not None
            and self.expected_size_bytes is not None
            and byte_count != self.expected_size_bytes
        ):
            raise ModelInputError(
                "binding_size_mismatch",
                "byte_count must agree with the bound expected size.",
            )

        return {
            "job_id": self.job_id,
            "file_id": self.file_id,
            "asset_id": self.asset_id,
            "content_sha256": self.expected_content_sha256,
            "byte_count": (
                self.expected_size_bytes if byte_count is None else int(byte_count)
            ),
            "model_identity": self.model_identity,
            "model_revision": self.model_revision,
            "preprocessing_identity": self.preprocessing_identity,
        }


@dataclass(frozen=True, slots=True)
class ModelInputProvenance:
    """Evidence describing the bytes consumed by a model caller."""

    file_id: int
    asset_id: str
    database_root_name: str
    canonical_relative_path: str
    current_path_observation: str
    content_sha256: str
    size_bytes: int
    mtime_ns: int
    file_identity: tuple[int, int, int]

    def remote_manifest(self, binding: ModelInputBinding) -> dict[str, Any]:
        """Return provenance without leaking a machine-local path."""

        payload = binding.remote_manifest(byte_count=self.size_bytes)
        payload["observed_content_sha256"] = self.content_sha256
        return payload


class VerifiedModelInput:
    """A model-safe binary input held by one verified current-file descriptor."""

    def __init__(
        self,
        binding: ModelInputBinding,
        location: ResolvedCurrentFileLocation,
        verified_read: VerifiedCurrentFileRead,
        provenance: ModelInputProvenance,
        final_verifier: Callable[["VerifiedModelInput"], None],
    ) -> None:
        self.binding = binding
        self.location = location
        self._verified_read = verified_read
        self.provenance = provenance
        self._final_verifier = final_verifier

    @property
    def handle(self) -> BinaryIO:
        """The read-only descriptor-backed stream a model may consume."""

        return self._verified_read.handle

    @property
    def path_observation(self) -> str:
        """The current path observation; callers must not reopen it as authority."""

        return str(self.location.path)

    def verify_current_identity(self) -> None:
        self._verified_read.verify_current_identity()

    def verify_current_binding(self) -> None:
        """Recheck descriptor, database location, and expected content."""

        self._final_verifier(self)

    def close(self, *, verify: bool = True) -> None:
        if verify:
            try:
                self.verify_current_binding()
            except Exception:
                self._verified_read.close(verify=False)
                raise
        self._verified_read.close(verify=verify)

    def __enter__(self) -> "VerifiedModelInput":
        self._verified_read.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        self.close(verify=exc_type is None)
        return False


class CurrentModelInputAdapter:
    """Resolve, verify, and expose one current model input."""

    def __init__(
        self,
        db: ReadOnlySQLite,
        config: AppConfig,
        *,
        resolver: CurrentFileLocationResolver | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.resolver = resolver or CurrentFileLocationResolver(db, config)

    def open(self, binding: ModelInputBinding) -> VerifiedModelInput:
        """Open the current bytes for ``binding`` and prove their digest.

        The resolver is called for every execution.  A path-only move therefore
        remains valid, while a content replacement is rejected before a model
        can consume it.
        """

        if not isinstance(binding, ModelInputBinding):
            raise ModelInputError(
                "invalid_binding",
                "open requires a ModelInputBinding; caller paths are not accepted.",
            )
        identities = read_asset_identities(self.db, [binding.file_id], allow_checkpoint_v2=True)
        current_asset_id = identities.get(binding.file_id)
        if current_asset_id is None:
            raise ModelInputError(
                "missing_asset_id",
                f"file_id {binding.file_id} has no current asset identity.",
            )
        if current_asset_id != binding.asset_id:
            raise ModelInputError(
                "asset_identity_mismatch",
                f"file_id {binding.file_id} is bound to a different asset_id.",
                expected_asset_id=binding.asset_id,
                current_asset_id=current_asset_id,
            )
        try:
            location = self.resolver.resolve_file_id(binding.file_id)
            verified = self.resolver.open_resolved(location)
        except CurrentFileLocationError as exc:
            raise ModelInputError(
                exc.code,
                str(exc),
                file_id=binding.file_id,
            ) from exc

        try:
            if (
                binding.expected_size_bytes is not None
                and verified.size_bytes != binding.expected_size_bytes
            ):
                raise ModelInputError(
                    "stale_model_input",
                    "The current file size differs from the queued content binding.",
                    expected_size_bytes=binding.expected_size_bytes,
                    observed_size_bytes=verified.size_bytes,
                )
            observed_sha256 = _sha256_verified_read(verified)
            verified.verify_current_identity()
            if observed_sha256 != binding.expected_content_sha256:
                raise ModelInputError(
                    "stale_model_input",
                    "The current file content differs from the queued content binding.",
                    expected_content_sha256=binding.expected_content_sha256,
                    observed_content_sha256=observed_sha256,
                )
            provenance = ModelInputProvenance(
                file_id=binding.file_id,
                asset_id=current_asset_id,
                database_root_name=location.database_root_name,
                canonical_relative_path=location.canonical_relative_path,
                current_path_observation=str(location.path),
                content_sha256=observed_sha256,
                size_bytes=verified.size_bytes,
                mtime_ns=verified.mtime_ns,
                file_identity=verified.identity_token,
            )
            verified.handle.seek(0)
            result = VerifiedModelInput(
                binding,
                location,
                verified,
                provenance,
                self._final_verify,
            )
            self._final_verify(result)
            verified.handle.seek(0)
            return result
        except Exception:
            verified.close(verify=False)
            raise

    def _final_verify(self, model_input: VerifiedModelInput) -> None:
        verified = model_input._verified_read
        verified.verify_current_identity()
        observed_sha256 = _sha256_verified_read(verified)
        if observed_sha256 != model_input.binding.expected_content_sha256:
            raise ModelInputError(
                "stale_model_input",
                "The current file content changed after model input was opened.",
                expected_content_sha256=model_input.binding.expected_content_sha256,
                observed_content_sha256=observed_sha256,
            )
        try:
            current = self.resolver.resolve_file_id(model_input.binding.file_id)
        except CurrentFileLocationError as exc:
            raise ModelInputError(
                exc.code,
                str(exc),
                file_id=model_input.binding.file_id,
            ) from exc
        if (
            current.database_root_name != model_input.location.database_root_name
            or current.canonical_relative_path != model_input.location.canonical_relative_path
            or current.file_identity != model_input.provenance.file_identity
        ):
            raise ModelInputError(
                "current_location_changed",
                "The authoritative file location changed while model input was held.",
                file_id=model_input.binding.file_id,
            )


def _sha256_verified_read(verified: VerifiedCurrentFileRead) -> str:
    """Hash the already-open descriptor, never a caller-supplied path."""

    try:
        verified.handle.seek(0)
        digest = hashlib.sha256()
        while True:
            chunk = verified.handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()
    except (OSError, ValueError) as exc:
        raise ModelInputError(
            "model_input_read_failed",
            "The verified model input could not be read.",
        ) from exc


__all__ = [
    "CurrentModelInputAdapter",
    "ModelInputBinding",
    "ModelInputError",
    "ModelInputProvenance",
    "SHA256_ALGORITHM",
    "VerifiedModelInput",
]
