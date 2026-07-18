from __future__ import annotations


DEFAULT_LIMIT = 100
MAX_LIMIT = 1000
MAX_FACE_SEARCH_TOP_K = 100
MAX_FACE_SEARCH_CANDIDATES = 10_000
DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD = 50_000


def clamp_limit(value: int | None, default: int = DEFAULT_LIMIT, maximum: int = MAX_LIMIT) -> int:
    if value is None:
        return default
    return max(1, min(int(value), maximum))


def clamp_offset(value: int | None) -> int:
    if value is None:
        return 0
    return max(0, int(value))
