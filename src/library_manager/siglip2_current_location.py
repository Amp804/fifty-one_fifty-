"""Whole-image SigLIP2 inference through a verified current-file descriptor.

This module intentionally provides one model-family boundary.  It has no queue,
path-based input API, model download, or persistence side effect.  A caller
supplies a narrow runner that receives a decoded RGB image derived only from
``CurrentModelInputAdapter``'s already-open verified descriptor.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import math
import re
import struct
from typing import Protocol, Sequence

from PIL import Image, ImageOps, UnidentifiedImageError

from library_manager.model_processing_contract import ModelProcessingConfig
from library_manager.model_input import (
    CurrentModelInputAdapter,
    ModelInputBinding,
    ModelInputProvenance,
)


SIGLIP2_WHOLE_IMAGE_MODEL = "google/siglip2-so400m-patch14-384"
SIGLIP2_WHOLE_IMAGE_DIMENSION = 1152
SIGLIP2_OUTPUT_ENCODING = "float32_le_v1"
SIGLIP2_PREPROCESSING_POLICY = "siglip2_whole_image_pil_exif_transpose_rgb_v1"
SIGLIP2_NO_NORMALIZATION_POLICY = "none_v1"
SIGLIP2_L2_NORMALIZATION_POLICY = "l2_float64_to_float32_v1"
SIGLIP2_CONFIGURED_PREPROCESSING_PREFIX = SIGLIP2_PREPROCESSING_POLICY + ":recipe_sha256:"
_IMMUTABLE_MODEL_REVISION_RE = re.compile(r"\A[0-9a-f]{40}\Z")
_IMMUTABLE_PROCESSOR_CONFIG_RE = re.compile(r"\Asha256:[0-9a-f]{64}\Z")


class SigLIP2CurrentLocationError(ValueError):
    """A whole-image SigLIP2 input or runner output is unsafe to use."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def validate_siglip2_model_revision(value: object) -> str:
    """Require a Hugging Face-style immutable commit SHA, never a ref/alias."""

    if type(value) is not str or not _IMMUTABLE_MODEL_REVISION_RE.fullmatch(value):
        raise SigLIP2CurrentLocationError(
            "invalid_model_revision",
            "model_revision must be a lowercase 40-character immutable model commit SHA.",
        )
    return value


def validate_siglip2_processor_config_identity(value: object) -> str:
    """Require a digest of the exact upstream processor/config material."""

    if type(value) is not str or not _IMMUTABLE_PROCESSOR_CONFIG_RE.fullmatch(value):
        raise SigLIP2CurrentLocationError(
            "invalid_processor_config_identity",
            "processor_config_identity must be sha256:<64 lowercase hex digits>.",
        )
    return value


def validate_siglip2_output_policy(preprocessing: str, normalization: str) -> None:
    if normalization == SIGLIP2_NO_NORMALIZATION_POLICY and preprocessing == SIGLIP2_PREPROCESSING_POLICY:
        return
    if normalization == SIGLIP2_L2_NORMALIZATION_POLICY and re.fullmatch(
        re.escape(SIGLIP2_CONFIGURED_PREPROCESSING_PREFIX) + r"[0-9a-f]{64}", preprocessing
    ):
        return
    raise SigLIP2CurrentLocationError("invalid_normalization_policy", "Unsupported SigLIP2 preprocessing and output policy pair.")


@dataclass(frozen=True, slots=True)
class SigLIP2WholeImagePolicy:
    """Exact model facts that a runner must attest for one invocation.

    The historical model identifier and 1152-dimensional output are repository
    evidence.  A caller must provide a real immutable model commit SHA and a
    digest of the exact upstream processor/config bytes; no branch, tag, or
    descriptive alias is accepted as durable identity.
    """

    model_revision: str
    preprocessing_identity: str
    processor_config_identity: str
    normalization_policy: str
    model_identity: str = SIGLIP2_WHOLE_IMAGE_MODEL
    embedding_dim: int = SIGLIP2_WHOLE_IMAGE_DIMENSION
    output_encoding: str = SIGLIP2_OUTPUT_ENCODING
    processing_config: ModelProcessingConfig | None = None

    def __post_init__(self) -> None:
        if self.model_identity != SIGLIP2_WHOLE_IMAGE_MODEL:
            raise SigLIP2CurrentLocationError(
                "wrong_model_family",
                "Whole-image integration accepts only the reviewed SigLIP2 model identity.",
            )
        if self.embedding_dim != SIGLIP2_WHOLE_IMAGE_DIMENSION:
            raise SigLIP2CurrentLocationError(
                "wrong_embedding_dimension",
                "Whole-image SigLIP2 outputs must have the reviewed 1152 dimensions.",
            )
        if self.output_encoding != SIGLIP2_OUTPUT_ENCODING:
            raise SigLIP2CurrentLocationError(
                "wrong_output_encoding",
                "Whole-image SigLIP2 outputs must use float32_le_v1 encoding.",
            )
        validate_siglip2_model_revision(self.model_revision)
        validate_siglip2_processor_config_identity(self.processor_config_identity)
        validate_siglip2_output_policy(self.preprocessing_identity, self.normalization_policy)
        config = self.processing_config
        if self.normalization_policy == SIGLIP2_NO_NORMALIZATION_POLICY:
            if config is not None:
                raise SigLIP2CurrentLocationError("unexpected_processing_config", "Raw v1 retains its original policy identity.")
            return
        if not isinstance(config, ModelProcessingConfig) or (
            self.preprocessing_identity != SIGLIP2_CONFIGURED_PREPROCESSING_PREFIX + config.fingerprint
            or self.model_revision != config.checkpoint_revision
            or config.model_identity != self.model_identity
            or config.preprocessing_policy != SIGLIP2_PREPROCESSING_POLICY
            or config.orientation_policy != "pillow_exif_transpose_then_rgb_v1"
            or config.feature_extraction != "get_image_features.pooler_output_v1"
            or config.normalization != self.normalization_policy
            or config.output_encoding != self.output_encoding
            or config.output_dimension != self.embedding_dim
            or self.processor_config_identity != "sha256:" + dict(config.processor_files).get("preprocessor_config.json", "")
        ):
            raise SigLIP2CurrentLocationError("processing_config_mismatch", "The normalized policy must bind its exact processing configuration.")

    @classmethod
    def normalized(cls, config: ModelProcessingConfig) -> SigLIP2WholeImagePolicy:
        return cls(
            model_revision=config.checkpoint_revision,
            preprocessing_identity=SIGLIP2_CONFIGURED_PREPROCESSING_PREFIX + config.fingerprint,
            processor_config_identity="sha256:" + dict(config.processor_files).get("preprocessor_config.json", ""),
            normalization_policy=SIGLIP2_L2_NORMALIZATION_POLICY,
            processing_config=config,
        )


@dataclass(frozen=True, slots=True)
class SigLIP2InferenceRequest:
    """Path-free facts and decoded pixels provided to a whole-image runner."""

    input_manifest: dict[str, object]
    content_sha256: str
    byte_count: int
    image_width: int
    image_height: int
    policy: SigLIP2WholeImagePolicy


@dataclass(frozen=True, slots=True)
class SigLIP2InferenceOutput:
    """A runner's untrusted whole-image output, before adapter validation."""

    model_identity: str
    model_revision: str
    preprocessing_identity: str
    processor_config_identity: str
    normalization_policy: str
    values: Sequence[float]


class SigLIP2WholeImageRunner(Protocol):
    """Small seam for local inference or a deterministic test runner."""

    def infer_whole_image(
        self,
        image: Image.Image,
        request: SigLIP2InferenceRequest,
    ) -> SigLIP2InferenceOutput:
        """Return one whole-image vector for the supplied decoded RGB pixels."""


@dataclass(frozen=True, slots=True)
class VerifiedSigLIP2WholeImageResult:
    """Validated output still bound to the input facts used for inference."""

    binding: ModelInputBinding
    provenance: ModelInputProvenance
    policy: SigLIP2WholeImagePolicy
    embedding: bytes
    embedding_sha256: str
    processed_at: str


def run_verified_siglip2_whole_image(
    binding: ModelInputBinding,
    adapter: CurrentModelInputAdapter,
    runner: SigLIP2WholeImageRunner,
    policy: SigLIP2WholeImagePolicy,
) -> VerifiedSigLIP2WholeImageResult:
    """Decode and infer from one PR-A verified descriptor, then revalidate it.

    No physical path is accepted or exposed to the runner.  The descriptor stays
    open throughout decoding and inference, so PR A's final verification rejects
    a content or current-location change before a result can be returned.
    """

    if not isinstance(binding, ModelInputBinding):
        raise SigLIP2CurrentLocationError("invalid_binding", "A ModelInputBinding is required.")
    if binding.model_identity != policy.model_identity:
        raise SigLIP2CurrentLocationError(
            "model_identity_mismatch",
            "The input binding model identity does not match the SigLIP2 policy.",
        )
    if binding.model_revision != policy.model_revision:
        raise SigLIP2CurrentLocationError(
            "model_revision_mismatch",
            "The input binding model revision does not match the SigLIP2 policy.",
        )
    if binding.preprocessing_identity != policy.preprocessing_identity:
        raise SigLIP2CurrentLocationError(
            "preprocessing_identity_mismatch",
            "The input binding preprocessing identity does not match the SigLIP2 policy.",
        )

    with adapter.open(binding) as verified:
        image = _decode_verified_rgb(verified.handle)
        provenance = verified.provenance
        input_manifest = provenance.remote_manifest(binding)
        input_manifest["processor_config_identity"] = policy.processor_config_identity
        input_manifest["normalization_policy"] = policy.normalization_policy
        request = SigLIP2InferenceRequest(
            input_manifest=input_manifest,
            content_sha256=provenance.content_sha256,
            byte_count=provenance.size_bytes,
            image_width=image.width,
            image_height=image.height,
            policy=policy,
        )
        output = runner.infer_whole_image(image, request)
        embedding = _validate_and_encode_output(output, policy)
        # This is intentionally before the context manager's independent final
        # verification, so both success paths invalidate a raced result.
        verified.verify_current_binding()
        return VerifiedSigLIP2WholeImageResult(
            binding=binding,
            provenance=provenance,
            policy=policy,
            embedding=embedding,
            embedding_sha256=hashlib.sha256(embedding).hexdigest(),
            processed_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
        )


def _decode_verified_rgb(handle: object) -> Image.Image:
    """Decode only the supplied verified descriptor into a detached RGB image."""

    try:
        # ``handle`` is deliberately used directly.  This module never reopens a
        # path, and its public API contains no path parameter.
        handle.seek(0)  # type: ignore[union-attr]
        with Image.open(handle) as source:  # type: ignore[arg-type]
            source.load()
            transposed = ImageOps.exif_transpose(source)
            return transposed.convert("RGB")
    except (OSError, UnidentifiedImageError, ValueError) as exc:
        raise SigLIP2CurrentLocationError(
            "siglip2_decode_failed",
            "The verified current input could not be decoded as an image.",
        ) from exc


def _validate_and_encode_output(
    output: SigLIP2InferenceOutput,
    policy: SigLIP2WholeImagePolicy,
) -> bytes:
    if not isinstance(output, SigLIP2InferenceOutput):
        raise SigLIP2CurrentLocationError(
            "invalid_runner_output",
            "The SigLIP2 runner must return SigLIP2InferenceOutput.",
        )
    for field in (
        "model_identity",
        "model_revision",
        "preprocessing_identity",
        "processor_config_identity",
        "normalization_policy",
    ):
        if getattr(output, field) != getattr(policy, field):
            raise SigLIP2CurrentLocationError(
                "runner_policy_mismatch",
                f"Runner {field} does not match the reviewed invocation policy.",
            )
    if len(output.values) != policy.embedding_dim:
        raise SigLIP2CurrentLocationError(
            "wrong_embedding_dimension",
            "The SigLIP2 runner returned an unexpected embedding dimension.",
        )
    values: list[float] = []
    for value in output.values:
        if isinstance(value, bool):
            raise SigLIP2CurrentLocationError("invalid_embedding_value", "Embedding values must be numeric.")
        try:
            normalized = float(value)
        except (TypeError, ValueError) as exc:
            raise SigLIP2CurrentLocationError(
                "invalid_embedding_value", "Embedding values must be numeric."
            ) from exc
        if not math.isfinite(normalized):
            raise SigLIP2CurrentLocationError(
                "non_finite_embedding", "Embedding values must be finite."
            )
        values.append(normalized)
    if policy.normalization_policy == SIGLIP2_L2_NORMALIZATION_POLICY:
        norm = math.hypot(*values)
        if norm == 0 or not math.isfinite(norm):
            raise SigLIP2CurrentLocationError("invalid_embedding_norm", "L2 normalization requires a finite nonzero norm.")
        values = [value / norm for value in values]
    try:
        encoded = struct.pack(f"<{len(values)}f", *values)
    except (OverflowError, struct.error) as exc:
        raise SigLIP2CurrentLocationError(
            "invalid_embedding_value", "Embedding values cannot be represented as float32."
        ) from exc
    if any(not math.isfinite(value) for value in struct.unpack(f"<{len(values)}f", encoded)):
        raise SigLIP2CurrentLocationError(
            "non_finite_embedding", "Float32 encoding produced a non-finite value."
        )
    return encoded


def valid_l2_siglip2_embedding(blob: bytes) -> bool:
    if len(blob) != SIGLIP2_WHOLE_IMAGE_DIMENSION * 4:
        return False
    vector = struct.unpack(f"<{SIGLIP2_WHOLE_IMAGE_DIMENSION}f", blob)
    return all(map(math.isfinite, vector)) and abs(math.hypot(*vector) - 1.0) <= 1e-6


__all__ = [
    "SIGLIP2_OUTPUT_ENCODING",
    "SIGLIP2_NO_NORMALIZATION_POLICY",
    "SIGLIP2_PREPROCESSING_POLICY",
    "SIGLIP2_WHOLE_IMAGE_DIMENSION",
    "SIGLIP2_WHOLE_IMAGE_MODEL",
    "SigLIP2CurrentLocationError",
    "SigLIP2InferenceOutput",
    "SigLIP2InferenceRequest",
    "SigLIP2WholeImagePolicy",
    "SigLIP2WholeImageRunner",
    "VerifiedSigLIP2WholeImageResult",
    "run_verified_siglip2_whole_image",
    "validate_siglip2_model_revision",
    "validate_siglip2_processor_config_identity",
]
