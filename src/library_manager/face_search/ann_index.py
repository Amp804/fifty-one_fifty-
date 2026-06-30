from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AnnIndexMetadata:
    model_name: str
    model_version: str | None
    embedding_dim: int
    normalization_policy: str
    source_table: str
    row_count: int
    build_timestamp: str
    database_snapshot: str


class NoAnnIndex:
    """Placeholder for a future rebuildable ANN cache.

    SQLite remains authoritative. Phase 1 uses exact cosine search first.
    """

    available = False

