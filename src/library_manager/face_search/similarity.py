from __future__ import annotations

from array import array
import math
import sys
from typing import Iterable

try:
    import numpy as np
except Exception:  # pragma: no cover - fallback for minimal environments
    np = None


def decode_float32_vector(blob: bytes | memoryview | None, expected_dim: int | None = None):
    if blob is None:
        raise ValueError("Missing embedding blob")
    if np is not None:
        vector = np.frombuffer(blob, dtype=np.float32)
        if expected_dim and int(vector.size) != int(expected_dim):
            raise ValueError(f"Expected {expected_dim} dimensions, got {vector.size}")
        return vector.astype(np.float32, copy=True)
    values = array("f")
    values.frombytes(bytes(blob))
    if sys.byteorder != "little":
        values.byteswap()
    if expected_dim and len(values) != int(expected_dim):
        raise ValueError(f"Expected {expected_dim} dimensions, got {len(values)}")
    return [float(item) for item in values]


def l2_norm(vector) -> float:
    if np is not None and hasattr(vector, "shape"):
        return float(np.linalg.norm(vector))
    return math.sqrt(sum(float(item) * float(item) for item in vector))


def normalize(vector):
    norm = l2_norm(vector)
    if norm <= 0.0:
        raise ValueError("Cannot normalize a zero vector")
    if np is not None and hasattr(vector, "shape"):
        return (vector / norm).astype(np.float32, copy=False)
    return [float(item) / norm for item in vector]


def cosine_similarity(left, right) -> float:
    if np is not None and hasattr(left, "shape") and hasattr(right, "shape"):
        return float(np.dot(left, right) / max(float(np.linalg.norm(left) * np.linalg.norm(right)), 1e-12))
    denom = max(l2_norm(left) * l2_norm(right), 1e-12)
    return float(sum(float(a) * float(b) for a, b in zip(left, right)) / denom)


def top_k_cosine(anchor, candidates: Iterable[tuple[int, object]], top_k: int) -> list[tuple[int, float]]:
    anchor_norm = normalize(anchor)
    scored = []
    for candidate_id, vector in candidates:
        try:
            score = cosine_similarity(anchor_norm, normalize(vector))
        except ValueError:
            continue
        scored.append((candidate_id, score))
    scored.sort(key=lambda item: item[1], reverse=True)
    return scored[:top_k]

