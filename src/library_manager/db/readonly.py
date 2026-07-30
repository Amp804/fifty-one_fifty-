from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import logging
import math
import sqlite3
import time
from typing import Any, Generator, Iterable, Sequence


LOGGER = logging.getLogger(__name__)

SQLITE_LOCK_RETRY_QUANTUM_SECONDS = 0.001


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


class _DeadlineConnection(sqlite3.Connection):
    """SQLite connection that keeps lock waits inside one monotonic deadline."""

    _deadline: float | None = None
    _configured_timeout_ms: int = 0

    def configure_deadline(self, deadline: float, timeout_ms: int) -> None:
        self._deadline = float(deadline)
        self._configured_timeout_ms = int(timeout_ms)
        self.check_deadline()
        sqlite3.Connection.execute(self, "PRAGMA busy_timeout=0")

    def check_deadline(self, *, update_busy_timeout: bool = True) -> None:
        if self._deadline is None:
            return
        remaining_seconds = self._deadline - time.monotonic()
        if remaining_seconds <= 0:
            raise QueryTimeoutError(
                f"Query exceeded {self._configured_timeout_ms} ms"
            )

    def deadline_expired(self) -> bool:
        return bool(
            self._deadline is not None
            and time.monotonic() >= self._deadline
        )

    def execute(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
        /,
    ) -> sqlite3.Cursor:
        while True:
            self.check_deadline(update_busy_timeout=False)
            try:
                cursor = super().execute(sql, parameters)
            except sqlite3.OperationalError as exc:
                if _is_sqlite_interruption(exc):
                    raise QueryTimeoutError(
                        f"Query exceeded {self._configured_timeout_ms} ms"
                    ) from exc
                if not _is_sqlite_busy(exc):
                    raise
                remaining_seconds = self._remaining_seconds()
                if remaining_seconds <= 0:
                    raise QueryTimeoutError(
                        f"Query exceeded {self._configured_timeout_ms} ms"
                    ) from exc
                time.sleep(
                    min(
                        SQLITE_LOCK_RETRY_QUANTUM_SECONDS,
                        remaining_seconds,
                    )
                )
                continue
            self.check_deadline(update_busy_timeout=False)
            return cursor

    def _remaining_seconds(self) -> float:
        if self._deadline is None:
            return 0.0
        return self._deadline - time.monotonic()


def _sqlite_primary_error_code(exc: sqlite3.Error) -> int | None:
    error_code = getattr(exc, "sqlite_errorcode", None)
    if type(error_code) is int:
        return error_code & 0xFF
    return None


def _is_sqlite_busy(exc: sqlite3.Error) -> bool:
    primary_code = _sqlite_primary_error_code(exc)
    if primary_code is not None:
        return primary_code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _is_sqlite_interruption(exc: sqlite3.Error) -> bool:
    primary_code = _sqlite_primary_error_code(exc)
    if primary_code is not None:
        return primary_code == sqlite3.SQLITE_INTERRUPT
    return "interrupted" in str(exc).lower()


@dataclass(frozen=True)
class QueryLogEntry:
    sql: str
    elapsed_ms: float
    row_count: int


class ReadOnlySQLite:
    def __init__(
        self,
        db_path: str | Path,
        query_timeout_ms: int = 30_000,
        *,
        operation_deadline: float | None = None,
    ):
        self.db_path = Path(db_path)
        self.query_timeout_ms = int(query_timeout_ms)
        self.operation_deadline = (
            None
            if operation_deadline is None
            else float(operation_deadline)
        )
        self.query_log: list[QueryLogEntry] = []

    @property
    def uri(self) -> str:
        return self.db_path.resolve().as_uri() + "?mode=ro"

    def connect(
        self,
        *,
        deadline: float | None = None,
    ) -> sqlite3.Connection:
        self._require_positive_timeout()
        active_deadline = self._resolve_deadline(deadline)
        if not self.db_path.exists():
            raise FileNotFoundError(f"SQLite database not found: {self.db_path}")
        self._raise_if_deadline_expired(active_deadline)
        remaining_seconds = active_deadline - time.monotonic()
        if remaining_seconds <= 0:
            raise QueryTimeoutError(
                f"Query exceeded {self.query_timeout_ms} ms"
            )
        conn = sqlite3.connect(
            self.uri,
            uri=True,
            timeout=0.0,
            factory=_DeadlineConnection,
        )
        try:
            if not isinstance(conn, _DeadlineConnection):
                raise RuntimeError("read-only SQLite deadline connection unavailable")
            conn.configure_deadline(active_deadline, self.query_timeout_ms)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.check_deadline()
            return conn
        except BaseException:
            try:
                conn.close()
            except Exception:
                LOGGER.debug(
                    "Failed to close SQLite connection after setup failure",
                    exc_info=True,
                )
            raise

    def is_query_only(self) -> bool:
        deadline = self._new_deadline()
        with closing(self.connect(deadline=deadline)) as conn:
            result = int(conn.execute("PRAGMA query_only").fetchone()[0]) == 1
            self.check_snapshot_deadline(conn)
            return result

    @contextmanager
    def read_snapshot(
        self,
        *,
        deadline: float | None = None,
    ) -> Generator[sqlite3.Connection, None, None]:
        """Yield one timeout-bounded, query-only SQLite read snapshot."""

        self._require_positive_timeout()
        active_deadline = self._resolve_deadline(deadline)
        conn = self.connect(deadline=active_deadline)
        body_completed = False
        try:
            self._install_progress_handler(conn, active_deadline)
            self.check_snapshot_deadline(conn)
            conn.execute("BEGIN")
            self.check_snapshot_deadline(conn)
            yield conn
            self.check_snapshot_deadline(conn)
            body_completed = True
        except sqlite3.OperationalError as exc:
            if _is_sqlite_interruption(exc):
                raise QueryTimeoutError(
                    f"Query exceeded {self.query_timeout_ms} ms"
                ) from exc
            raise
        finally:
            cleanup_errors: list[
                tuple[str, BaseException, Any]
            ] = []
            cleanup_actions = (
                (
                    "progress_handler_removal",
                    lambda: conn.set_progress_handler(None, 0),
                ),
                ("rollback", conn.rollback),
                ("close", conn.close),
            )
            for operation, action in cleanup_actions:
                try:
                    action()
                except BaseException as exc:
                    cleanup_errors.append(
                        (operation, exc, exc.__traceback__)
                    )

            if not body_completed:
                self._log_cleanup_errors(cleanup_errors)
            else:
                try:
                    self._raise_if_deadline_expired(active_deadline)
                except QueryTimeoutError:
                    self._log_cleanup_errors(cleanup_errors)
                    raise
                if cleanup_errors:
                    self._log_cleanup_errors(cleanup_errors[1:])
                    _, first_error, traceback = cleanup_errors[0]
                    raise first_error.with_traceback(traceback)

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
        self._require_positive_timeout()
        if limit is not None:
            sql = f"SELECT * FROM ({sql}) LIMIT ?"
            params = [*params, int(limit)]
        start = time.monotonic()
        deadline = self._resolve_deadline()
        with closing(self.connect(deadline=deadline)) as conn:
            self._install_progress_handler(conn, deadline)
            try:
                rows = conn.execute(sql, tuple(params)).fetchall()
                self.check_snapshot_deadline(conn)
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
        self._require_positive_timeout()
        start = time.monotonic()
        deadline = self._resolve_deadline()
        row_count = 0
        with closing(self.connect(deadline=deadline)) as conn:
            self._install_progress_handler(conn, deadline)
            try:
                cursor = conn.execute(sql, tuple(params))
                while True:
                    rows = cursor.fetchmany(max(1, int(batch_size)))
                    if not rows:
                        break
                    for row in rows:
                        row_count += 1
                        yield dict(row)
                self.check_snapshot_deadline(conn)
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

    def _install_progress_handler(
        self,
        conn: sqlite3.Connection,
        deadline: float,
    ) -> None:
        def progress() -> int:
            return 1 if time.monotonic() >= deadline else 0

        conn.set_progress_handler(progress, 25_000)

    def check_snapshot_deadline(self, conn: sqlite3.Connection) -> None:
        if isinstance(conn, _DeadlineConnection):
            conn.check_deadline()

    def _new_deadline(self) -> float:
        self._require_positive_timeout()
        return time.monotonic() + (self.query_timeout_ms / 1000.0)

    def _resolve_deadline(
        self,
        deadline: float | None = None,
    ) -> float:
        local_deadline = self._new_deadline()
        candidates = [local_deadline]
        if self.operation_deadline is not None:
            candidates.append(self.operation_deadline)
        if deadline is not None:
            candidates.append(float(deadline))
        active_deadline = min(candidates)
        if not math.isfinite(active_deadline):
            raise QueryTimeoutError(
                f"Query exceeded {self.query_timeout_ms} ms"
            )
        return active_deadline

    def check_operation_deadline(
        self,
        deadline: float | None = None,
    ) -> None:
        active_deadline = (
            self.operation_deadline
            if deadline is None
            else float(deadline)
        )
        if active_deadline is not None:
            self._raise_if_deadline_expired(active_deadline)

    def _raise_if_deadline_expired(self, deadline: float) -> None:
        if time.monotonic() >= deadline:
            raise QueryTimeoutError(
                f"Query exceeded {self.query_timeout_ms} ms"
            )

    @staticmethod
    def _log_cleanup_errors(
        cleanup_errors: Sequence[
            tuple[str, BaseException, Any]
        ],
    ) -> None:
        for operation, error, traceback in cleanup_errors:
            LOGGER.debug(
                "SQLite snapshot cleanup failed during %s",
                operation,
                exc_info=(type(error), error, traceback),
            )

    def _require_positive_timeout(self) -> None:
        if self.query_timeout_ms <= 0:
            raise QueryTimeoutError(
                f"Query exceeded {self.query_timeout_ms} ms"
            )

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
