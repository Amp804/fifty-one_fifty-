from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import logging
import sqlite3
import time
from typing import Any, Iterable, Sequence


LOGGER = logging.getLogger(__name__)


READ_PREFIXES = ("select", "with", "pragma")
SAFE_PRAGMAS = (
    "pragma query_only",
    "pragma database_list",
    "pragma table_info",
    "pragma table_xinfo",
    "pragma index_list",
    "pragma index_info",
    "pragma index_xinfo",
    "pragma foreign_key_list",
    "pragma page_count",
    "pragma page_size",
    "pragma freelist_count",
    "pragma journal_mode",
    "pragma user_version",
    "pragma integrity_check",
    "pragma foreign_key_check",
)


class ReadOnlyViolation(ValueError):
    """Raised when a non-read SQL statement is passed to the read-only adapter."""


class QueryTimeoutError(TimeoutError):
    """Raised when SQLite progress handling cancels a long query."""


@dataclass(frozen=True)
class QueryLogEntry:
    sql: str
    elapsed_ms: float
    row_count: int


class ReadOnlySQLite:
    def __init__(self, db_path: str | Path, query_timeout_ms: int = 30_000):
        self.db_path = Path(db_path)
        self.query_timeout_ms = int(query_timeout_ms)
        self.query_log: list[QueryLogEntry] = []

    @property
    def uri(self) -> str:
        return self.db_path.resolve().as_uri() + "?mode=ro"

    def connect(self) -> sqlite3.Connection:
        if not self.db_path.exists():
            raise FileNotFoundError(f"SQLite database not found: {self.db_path}")
        conn = sqlite3.connect(self.uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn

    def is_query_only(self) -> bool:
        with closing(self.connect()) as conn:
            return int(conn.execute("PRAGMA query_only").fetchone()[0]) == 1

    def execute_write_for_test(self, sql: str, params: Sequence[Any] = ()) -> None:
        with closing(self.connect()) as conn:
            conn.execute(sql, tuple(params))

    def fetch_all(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        self._ensure_read_sql(sql)
        if limit is not None:
            sql = f"SELECT * FROM ({sql}) LIMIT ?"
            params = [*params, int(limit)]
        start = time.monotonic()
        with closing(self.connect()) as conn:
            self._install_progress_handler(conn, start)
            try:
                rows = conn.execute(sql, tuple(params)).fetchall()
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc).lower():
                    raise QueryTimeoutError(f"Query exceeded {self.query_timeout_ms} ms") from exc
                raise
            finally:
                conn.set_progress_handler(None, 0)
        elapsed_ms = (time.monotonic() - start) * 1000.0
        self.query_log.append(QueryLogEntry(sql=sql, elapsed_ms=elapsed_ms, row_count=len(rows)))
        LOGGER.debug("SQLite read query rows=%s elapsed_ms=%.2f sql=%s", len(rows), elapsed_ms, sql[:300])
        return [dict(row) for row in rows]

    def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        rows = self.fetch_all(sql, params, limit=1)
        return rows[0] if rows else None

    def iter_all(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        batch_size: int = 2048,
    ) -> Iterable[dict[str, Any]]:
        self._ensure_read_sql(sql)
        start = time.monotonic()
        row_count = 0
        with closing(self.connect()) as conn:
            self._install_progress_handler(conn, start)
            try:
                cursor = conn.execute(sql, tuple(params))
                while True:
                    rows = cursor.fetchmany(max(1, int(batch_size)))
                    if not rows:
                        break
                    for row in rows:
                        row_count += 1
                        yield dict(row)
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc).lower():
                    raise QueryTimeoutError(f"Query exceeded {self.query_timeout_ms} ms") from exc
                raise
            finally:
                conn.set_progress_handler(None, 0)
                elapsed_ms = (time.monotonic() - start) * 1000.0
                self.query_log.append(QueryLogEntry(sql=sql, elapsed_ms=elapsed_ms, row_count=row_count))
                LOGGER.debug("SQLite stream query rows=%s elapsed_ms=%.2f sql=%s", row_count, elapsed_ms, sql[:300])

    def table_exists(self, name: str) -> bool:
        row = self.fetch_one(
            "SELECT 1 AS present FROM sqlite_schema WHERE type='table' AND name=?",
            (name,),
        )
        return row is not None

    def view_exists(self, name: str) -> bool:
        row = self.fetch_one(
            "SELECT 1 AS present FROM sqlite_schema WHERE type='view' AND name=?",
            (name,),
        )
        return row is not None

    def object_exists(self, name: str, object_types: Iterable[str] = ("table", "view")) -> bool:
        types = list(object_types)
        placeholders = ",".join("?" for _ in types)
        row = self.fetch_one(
            f"SELECT 1 AS present FROM sqlite_schema WHERE type IN ({placeholders}) AND name=?",
            [*types, name],
        )
        return row is not None

    def _install_progress_handler(self, conn: sqlite3.Connection, start: float) -> None:
        timeout_ms = self.query_timeout_ms

        def progress() -> int:
            elapsed_ms = (time.monotonic() - start) * 1000.0
            return 1 if elapsed_ms > timeout_ms else 0

        conn.set_progress_handler(progress, 25_000)

    def _ensure_read_sql(self, sql: str) -> None:
        normalized = " ".join(sql.strip().lower().split())
        if not normalized:
            raise ReadOnlyViolation("Empty SQL is not allowed")
        if normalized.startswith("pragma"):
            if normalized.startswith("pragma query_only"):
                tail = normalized.removeprefix("pragma query_only").strip()
                if tail and tail not in {"= on", "=on", "= 1", "=1"}:
                    raise ReadOnlyViolation(f"Unsafe PRAGMA is not allowed: {sql}")
            if not any(normalized.startswith(prefix) for prefix in SAFE_PRAGMAS):
                raise ReadOnlyViolation(f"Unsafe PRAGMA is not allowed: {sql}")
            return
        if not normalized.startswith(READ_PREFIXES):
            raise ReadOnlyViolation(f"Only read SQL is allowed: {sql[:80]}")
