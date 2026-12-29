"""Canonical, path-independent identity for a model processing recipe."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import re
from typing import Mapping


def _sha256(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


@dataclass(frozen=True, slots=True)
class ModelProcessingConfig:
    schema: str
    model_identity: str
    checkpoint_revision: str
    weights_sha256: str
    processor_files: tuple[tuple[str, str], ...]
    preprocessing_policy: str
    orientation_policy: str
    feature_extraction: str
    normalization: str
    inference_precision: str
    input_precision: str
    output_encoding: str
    output_dimension: int
    dependencies: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        if self.schema != "model_processing_config.v1":
            raise ValueError("Unsupported processing configuration schema.")
        if not _sha256(self.weights_sha256) or type(self.output_dimension) is not int or self.output_dimension <= 0:
            raise ValueError("Invalid checkpoint checksum or output dimension.")
        for value in (self.model_identity, self.checkpoint_revision, self.preprocessing_policy,
                      self.orientation_policy, self.feature_extraction, self.normalization,
                      self.inference_precision, self.input_precision, self.output_encoding):
            if not isinstance(value, str) or not value or value.strip() != value:
                raise ValueError("Processing configuration requires canonical, non-empty policy strings.")
        if not re.fullmatch(r"(?:[0-9a-f]{40}|sha256:[0-9a-f]{64})", self.checkpoint_revision):
            raise ValueError("Use an immutable commit or a sha256-qualified checkpoint revision.")
        for field in ("processor_files", "dependencies"):
            pairs = getattr(self, field)
            if not isinstance(pairs, (list, tuple)) or any(
                not isinstance(pair, (list, tuple)) or len(pair) != 2
                or any(not isinstance(text, str) or not text or text.strip() != text for text in pair)
                for pair in pairs
            ):
                raise ValueError(f"Invalid {field} entry.")
            canonical = tuple(sorted((name, value) for name, value in pairs))
            if not canonical or len({name for name, _ in canonical}) != len(canonical):
                raise ValueError(f"{field} must be nonempty and contain unique keys.")
            object.__setattr__(self, field, canonical)
        for name, digest in self.processor_files:
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) or not _sha256(digest):
                raise ValueError("Processor inputs require a plain filename and a SHA-256.")

    @classmethod
    def from_dict(cls, values: Mapping) -> ModelProcessingConfig:
        return cls(**dict(values))

    @property
    def fingerprint(self) -> str:
        canonical = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
