from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import logging
import math
import re
import sqlite3
import time
from typing import Any, Callable, Generator, Iterable, Iterator, Sequence


LOGGER = logging.getLogger(__name__)

SQLITE_LOCK_RETRY_QUANTUM_SECONDS = 0.001


READ_PREFIXES = ("select", "with", "pragma")
SAFE_SQL_FUNCTIONS = frozenset(
    {
        "char",
        "coalesce",
        "count",
        "glob",
        "instr",
        "length",
        "like",
        "lower",
        "max",
        "min",
        "replace",
        "round",
        "substr",
        "sum",
        "trim",
        "typeof",
    }
)

SAFE_PRAGMA_METADATA_READS = frozenset(
    {
        "foreign_key_list",
        "index_info",
        "index_list",
        "index_xinfo",
        "table_info",
        "table_xinfo",
    }
)

SAFE_TABLE_VALUED_PRAGMA_READS = frozenset(
    {*SAFE_PRAGMA_METADATA_READS, "table_list"}
)

SAFE_PRAGMA_VALUELESS_READS = frozenset(
    {
        "application_id",
        "database_list",
        "freelist_count",
        "journal_mode",
        "page_count",
        "page_size",
        "schema_version",
        "user_version",
    }
)

SAFE_PRAGMA_BARE_CHECKS = frozenset(
    {
        "foreign_key_check",
        "integrity_check",
        "query_only",
    }
)

APPROVED_PRAGMA_SCHEMAS = frozenset({None, "main"})

ALLOWED_READ_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_RECURSIVE,
        sqlite3.SQLITE_SELECT,
    }
)

ALLOWED_READ_TRANSACTIONS = frozenset({"begin", "rollback"})


class ReadOnlyViolation(ValueError):
    """Raised when a non-read SQL statement is passed to the read-only adapter."""


class QueryTimeoutError(TimeoutError):
    """Raised when SQLite progress handling cancels a long query."""


class ReadOnlyAuthorizationError(sqlite3.OperationalError):
    """Raised when SQLite's engine authorizer rejects an operation."""


@dataclass(frozen=True)
class _PragmaStatement:
    name: str
    schema: str | None
    form: str
    argument: str | None
    argument_is_identifier: bool
    allowed: bool


_PRAGMA_HEAD = re.compile(
    r"(?is)^pragma\s+(?:(?P<schema>[A-Za-z_][A-Za-z0-9_$]*)\s*\.\s*)?"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_$]*)(?P<tail>.*)$"
)
_PRAGMA_SCALAR = re.compile(
    r"(?s)^(?:[A-Za-z_][A-Za-z0-9_$]*|[+-]?\d+(?:\.\d+)?|"
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|\[[^\]]+\])$"
)
_PRAGMA_IDENTIFIER = re.compile(
    r"(?s)^(?:[A-Za-z_][A-Za-z0-9_$]*|\"(?:\"\"|[^\"])*\")$"
)


def _sql_without_comments(sql: str) -> str:
    """Remove SQLite comments without interpreting quoted content."""

    output: list[str] = []
    index = 0
    length = len(sql)
    while index < length:
        character = sql[index]
        following = sql[index + 1] if index + 1 < length else ""
        if character == "\x00":
            raise ReadOnlyViolation("NUL bytes are not allowed in SQL")
        if character == "-" and following == "-":
            output.append(" ")
            index += 2
            while index < length and sql[index] not in "\r\n":
                index += 1
            continue
        if character == "/" and following == "*":
            output.append(" ")
            index += 2
            while index + 1 < length and sql[index : index + 2] != "*/":
                index += 1
            if index + 1 >= length:
                raise ReadOnlyViolation("Unterminated SQL comment")
            index += 2
            continue
        if character in {"'", '"', "`"}:
            quote = character
            output.append(character)
            index += 1
            while index < length:
                output.append(sql[index])
                if sql[index] == quote:
                    if index + 1 < length and sql[index + 1] == quote:
                        output.append(sql[index + 1])
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            else:
                raise ReadOnlyViolation("Unterminated quoted SQL token")
            continue
        if character == "[":
            end = sql.find("]", index + 1)
            if end < 0:
                raise ReadOnlyViolation("Unterminated bracketed SQL token")
            output.append(sql[index : end + 1])
            index = end + 1
            continue
        output.append(character)
        index += 1
    return "".join(output)


def _unquoted_semicolon_positions(sql: str) -> list[int]:
    positions: list[int] = []
    index = 0
    while index < len(sql):
        character = sql[index]
        if character in {"'", '"', "`"}:
            quote = character
            index += 1
            while index < len(sql):
                if sql[index] == quote:
                    if index + 1 < len(sql) and sql[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if character == "[":
            end = sql.find("]", index + 1)
            index = len(sql) if end < 0 else end + 1
            continue
        if character == ";":
            positions.append(index)
        index += 1
    return positions


def _parse_pragma_statement(sql: str) -> _PragmaStatement | None:
    if not isinstance(sql, str):
        raise TypeError("SQL must be a string")
    uncommented = _sql_without_comments(sql).strip()
    if not re.match(r"(?is)^pragma\b", uncommented):
        return None

    semicolons = _unquoted_semicolon_positions(uncommented)
    if semicolons:
        if len(semicolons) != 1 or uncommented[semicolons[0] + 1 :].strip():
            raise ReadOnlyViolation("Multiple or trailing PRAGMA statements are not allowed")
        uncommented = uncommented[: semicolons[0]].rstrip()

    matched = _PRAGMA_HEAD.fullmatch(uncommented)
    if matched is None:
        raise ReadOnlyViolation("Malformed PRAGMA statement")
    schema = matched.group("schema")
    schema = None if schema is None else schema.casefold()
    name = matched.group("name").casefold()
    tail = matched.group("tail").strip()
    form = "bare"
    argument: str | None = None
    argument_is_identifier = False
    if tail:
        if tail.startswith("="):
            form = "assignment"
            argument = tail[1:].strip()
        elif tail.startswith("(") and tail.endswith(")"):
            form = "parenthesized"
            argument = tail[1:-1].strip()
        else:
            raise ReadOnlyViolation("Malformed or ambiguous PRAGMA arguments")
        if not argument or _PRAGMA_SCALAR.fullmatch(argument) is None:
            raise ReadOnlyViolation("Malformed or ambiguous PRAGMA arguments")
        argument_is_identifier = _PRAGMA_IDENTIFIER.fullmatch(argument) is not None

    allowed = False
    if schema in APPROVED_PRAGMA_SCHEMAS:
        if form == "bare" and (
            name in SAFE_PRAGMA_VALUELESS_READS
            or name in SAFE_PRAGMA_BARE_CHECKS
        ):
            allowed = True
        elif (
            form == "parenthesized"
            and name in SAFE_PRAGMA_METADATA_READS
            and argument_is_identifier
        ):
            allowed = True
    return _PragmaStatement(
        name=name,
        schema=schema,
        form=form,
        argument=argument,
        argument_is_identifier=argument_is_identifier,
        allowed=allowed,
    )


class _DeadlineConnection(sqlite3.Connection):
    """Private raw connection enforcing deadlines and mandatory authorization."""

    _deadline: float | None = None
    _configured_timeout_ms: int = 0
    _authorizer_call_count: int = 0
    _authorizer_denial_count: int = 0
    _authorizer_action_codes: set[int] | None = None
    _authorizer_denial_codes: set[int] | None = None
    _supplemental_authorizers: list[Any] | None = None
    _active_pragma: _PragmaStatement | None = None
    _active_table_valued_pragma_reads: bool = False
    _initialization_available: bool = False
    _initialization_in_progress: bool = False
    _initialization_sql_trace: list[tuple[str, bool]] | None = None
    _initialization_action_codes: list[int] | None = None
    _mandatory_authorizer_installed: bool = False
    _protection_ready: bool = False
    _supplemental_progress_handler: Callable[[], int] | None = None
    _supplemental_progress_instruction_count: int = 25_000

    @property
    def authorizer_call_count(self) -> int:
        return self._authorizer_call_count

    @property
    def authorizer_denial_count(self) -> int:
        return self._authorizer_denial_count

    @property
    def authorizer_action_codes(self) -> tuple[int, ...]:
        return tuple(sorted(self._authorizer_action_codes or ()))

    @property
    def authorizer_denial_codes(self) -> tuple[int, ...]:
        return tuple(sorted(self._authorizer_denial_codes or ()))

    @property
    def initialization_sql_trace(self) -> tuple[tuple[str, bool], ...]:
        return tuple(self._initialization_sql_trace or ())

    @property
    def initialization_authorizer_action_codes(self) -> tuple[int, ...]:
        return tuple(self._initialization_action_codes or ())

    @property
    def initialization_capability_available(self) -> bool:
        return self._initialization_available or self._initialization_in_progress

    @property
    def protection_ready(self) -> bool:
        return self._protection_ready

    def begin_initialization_trace(self) -> None:
        self._initialization_sql_trace = []

        def trace(sql: str) -> None:
            assert self._initialization_sql_trace is not None
            self._initialization_sql_trace.append(
                (str(sql), self._mandatory_authorizer_installed)
            )

        sqlite3.Connection.set_trace_callback(self, trace)

    def end_initialization_trace(self) -> None:
        sqlite3.Connection.set_trace_callback(self, None)

    def install_readonly_authorizer(self) -> None:
        self._authorizer_call_count = 0
        self._authorizer_denial_count = 0
        self._authorizer_action_codes = set()
        self._authorizer_denial_codes = set()
        self._supplemental_authorizers = []
        self._initialization_action_codes = []
        self._initialization_available = True
        sqlite3.Connection.set_authorizer(self, self._authorizer_dispatch)
        self._mandatory_authorizer_installed = True

    def add_supplemental_authorizer(self, authorizer_callback: Any, /) -> None:
        if authorizer_callback is None or not callable(authorizer_callback):
            raise ReadOnlyViolation(
                "The read-only SQLite authorizer cannot be removed or replaced"
            )
        if self._supplemental_authorizers is None:
            raise ReadOnlyViolation(
                "The read-only SQLite authorizer is not initialized"
            )
        if self._supplemental_authorizers:
            raise ReadOnlyViolation(
                "A supplemental SQLite authorizer cannot be replaced"
            )
        self._supplemental_authorizers.append(authorizer_callback)

    def configure_deadline(self, deadline: float, timeout_ms: int) -> None:
        self._deadline = float(deadline)
        self._configured_timeout_ms = int(timeout_ms)
        self.check_deadline()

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

    def install_mandatory_progress_handler(self) -> None:
        sqlite3.Connection.set_progress_handler(
            self,
            self._progress_dispatch,
            25_000,
        )

    def set_progress_handler(
        self,
        progress_handler: Callable[[], int] | None,
        n: int,
        /,
    ) -> None:
        if progress_handler is not None and not callable(progress_handler):
            raise TypeError("progress handler must be callable or None")
        self._supplemental_progress_handler = progress_handler
        self._supplemental_progress_instruction_count = max(1, int(n))
        instruction_count = (
            25_000
            if progress_handler is None
            else min(25_000, self._supplemental_progress_instruction_count)
        )
        sqlite3.Connection.set_progress_handler(
            self,
            self._progress_dispatch,
            instruction_count,
        )

    def _progress_dispatch(self) -> int:
        if self.deadline_expired():
            return 1
        if self._supplemental_progress_handler is None:
            return 0
        try:
            return 1 if self._supplemental_progress_handler() else 0
        except BaseException:
            return 1

    def execute_initialization(self, sql: str) -> None:
        if not self._initialization_available or self._initialization_in_progress:
            raise ReadOnlyViolation("SQLite read-only initialization is unavailable")
        if sql != "PRAGMA query_only=ON":
            raise ReadOnlyViolation("Unexpected SQLite read-only initialization SQL")
        self._initialization_available = False
        self._initialization_in_progress = True
        try:
            cursor = self._execute_guarded(sql, (), internal_initialization=True)
            cursor.close()
        finally:
            self._initialization_in_progress = False
        self._protection_ready = True

    def execute_guarded(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
        /,
    ) -> sqlite3.Cursor:
        return self._execute_guarded(sql, parameters)

    def execute_cursor_guarded(
        self,
        cursor: sqlite3.Cursor,
        sql: str,
        parameters: Sequence[Any] = (),
        /,
    ) -> sqlite3.Cursor:
        return self._execute_guarded(sql, parameters, cursor=cursor)

    def _execute_guarded(
        self,
        sql: str,
        parameters: Sequence[Any],
        *,
        cursor: sqlite3.Cursor | None = None,
        internal_initialization: bool = False,
    ) -> sqlite3.Cursor:
        pragma = _parse_pragma_statement(sql)
        leading_sql = _sql_without_comments(sql).lstrip().casefold()
        table_valued_pragma_reads = (
            pragma is None
            and re.match(r"^(?:select|with)\b", leading_sql) is not None
        )
        if internal_initialization:
            if not self._initialization_in_progress or pragma is None:
                raise ReadOnlyViolation("SQLite read-only initialization is unavailable")
        elif not self._protection_ready:
            raise ReadOnlyViolation("SQLite read-only protection is not initialized")
        while True:
            self.check_deadline(update_busy_timeout=False)
            denials_before = self._authorizer_denial_count
            self._active_pragma = pragma
            self._active_table_valued_pragma_reads = table_valued_pragma_reads
            try:
                if cursor is None:
                    result = sqlite3.Connection.execute(self, sql, parameters)
                else:
                    result = sqlite3.Cursor.execute(cursor, sql, parameters)
            except sqlite3.Error as exc:
                if (
                    self._authorizer_denial_count > denials_before
                ):
                    raise ReadOnlyAuthorizationError(
                        "SQLite read-only statement authorization denied"
                    ) from None
                if not isinstance(exc, sqlite3.OperationalError):
                    raise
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
            finally:
                self._active_pragma = None
                self._active_table_valued_pragma_reads = False
            self.check_deadline(update_busy_timeout=False)
            return result

    def cursor_guarded(self) -> sqlite3.Cursor:
        self.check_deadline(update_busy_timeout=False)
        return sqlite3.Connection.cursor(self)

    def cursor_operation(self, operation: Callable[[], Any]) -> Any:
        self.check_deadline(update_busy_timeout=False)
        try:
            result = operation()
        except sqlite3.OperationalError as exc:
            if _is_sqlite_interruption(exc):
                raise QueryTimeoutError(
                    f"Query exceeded {self._configured_timeout_ms} ms"
                ) from exc
            raise
        self.check_deadline(update_busy_timeout=False)
        return result

    def _readonly_authorizer(
        self,
        action_code: int,
        argument1: str | None,
        argument2: str | None,
        database_name: str | None,
        trigger_or_view: str | None,
    ) -> int:
        del trigger_or_view
        self._authorizer_call_count += 1
        if self._authorizer_action_codes is not None:
            self._authorizer_action_codes.add(action_code)
        if self._initialization_in_progress:
            assert self._initialization_action_codes is not None
            self._initialization_action_codes.append(action_code)

        allowed = False
        if action_code in ALLOWED_READ_ACTIONS:
            allowed = True
        elif action_code == sqlite3.SQLITE_FUNCTION:
            function_name = str(argument2 or argument1 or "").casefold()
            allowed = function_name in SAFE_SQL_FUNCTIONS
        elif action_code == sqlite3.SQLITE_PRAGMA:
            pragma_name = str(argument1 or "").casefold()
            if self._initialization_in_progress:
                allowed = (
                    pragma_name == "query_only"
                    and str(argument2 or "").casefold() == "on"
                )
            elif self._active_pragma is not None:
                allowed = (
                    self._active_pragma.allowed
                    and self._active_pragma.name == pragma_name
                    and (
                        self._active_pragma.schema is None
                        or self._active_pragma.schema
                        == str(database_name or "main").casefold()
                    )
                )
            elif self._active_table_valued_pragma_reads:
                allowed = pragma_name in SAFE_TABLE_VALUED_PRAGMA_READS
        elif action_code == sqlite3.SQLITE_TRANSACTION:
            allowed = str(argument1 or "").casefold() in ALLOWED_READ_TRANSACTIONS

        if allowed:
            return sqlite3.SQLITE_OK
        self._authorizer_denial_count += 1
        if self._authorizer_denial_codes is not None:
            self._authorizer_denial_codes.add(action_code)
        return sqlite3.SQLITE_DENY

    def _authorizer_dispatch(
        self,
        action_code: int,
        argument1: str | None,
        argument2: str | None,
        database_name: str | None,
        trigger_or_view: str | None,
    ) -> int:
        arguments = (
            action_code,
            argument1,
            argument2,
            database_name,
            trigger_or_view,
        )
        mandatory_result = self._readonly_authorizer(*arguments)
        if mandatory_result != sqlite3.SQLITE_OK:
            return sqlite3.SQLITE_DENY
        for callback in self._supplemental_authorizers or ():
            try:
                supplemental_result = callback(*arguments)
            except BaseException:
                supplemental_result = sqlite3.SQLITE_DENY
            if not (
                type(supplemental_result) is int
                and supplemental_result == sqlite3.SQLITE_OK
            ):
                self._authorizer_denial_count += 1
                if self._authorizer_denial_codes is not None:
                    self._authorizer_denial_codes.add(action_code)
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def _remaining_seconds(self) -> float:
        if self._deadline is None:
            return 0.0
        return self._deadline - time.monotonic()


class _ReadOnlyCursorFacade:
    """Narrow cursor facade that never returns its private SQLite cursor."""

    __slots__ = ("__connection", "__cursor")

    def __init__(
        self,
        connection: _DeadlineConnection,
        cursor: sqlite3.Cursor,
    ) -> None:
        self.__connection = connection
        self.__cursor = cursor

    def execute(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
        /,
    ) -> _ReadOnlyCursorFacade:
        self.__connection.execute_cursor_guarded(
            self.__cursor,
            sql,
            parameters,
        )
        return self

    def fetchone(self) -> sqlite3.Row | None:
        return self.__connection.cursor_operation(self.__cursor.fetchone)

    def fetchmany(self, size: int | None = None) -> list[sqlite3.Row]:
        if size is None:
            return self.__connection.cursor_operation(self.__cursor.fetchmany)
        return self.__connection.cursor_operation(
            lambda: self.__cursor.fetchmany(size)
        )

    def fetchall(self) -> list[sqlite3.Row]:
        return self.__connection.cursor_operation(self.__cursor.fetchall)

    @property
    def description(self) -> tuple[Any, ...] | None:
        return self.__cursor.description

    @property
    def rowcount(self) -> int:
        return self.__cursor.rowcount

    @property
    def arraysize(self) -> int:
        return self.__cursor.arraysize

    @arraysize.setter
    def arraysize(self, value: int) -> None:
        self.__cursor.arraysize = int(value)

    def close(self) -> None:
        self.__cursor.close()

    def __iter__(self) -> Iterator[sqlite3.Row]:
        return self

    def __next__(self) -> sqlite3.Row:
        return self.__connection.cursor_operation(lambda: next(self.__cursor))

    def __enter__(self) -> _ReadOnlyCursorFacade:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        del exc_info
        self.close()
        return False


class _ReadOnlyConnectionFacade:
    """Composition boundary exposing only reviewed read-connection operations."""

    __slots__ = ("__connection", "__closed")

    def __init__(self, connection: _DeadlineConnection) -> None:
        self.__connection = connection
        self.__closed = False

    def execute(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
        /,
    ) -> _ReadOnlyCursorFacade:
        cursor = self.__connection.execute_guarded(sql, parameters)
        return _ReadOnlyCursorFacade(self.__connection, cursor)

    def cursor(self) -> _ReadOnlyCursorFacade:
        return _ReadOnlyCursorFacade(
            self.__connection,
            self.__connection.cursor_guarded(),
        )

    def rollback(self) -> None:
        self.__connection.rollback()

    def close(self) -> None:
        if self.__closed:
            return
        try:
            self.__connection.close()
        finally:
            self.__closed = True

    @property
    def in_transaction(self) -> bool:
        return self.__connection.in_transaction

    @property
    def row_factory(self) -> Any:
        return self.__connection.row_factory

    def set_authorizer(self, authorizer_callback: Any, /) -> None:
        self.__connection.add_supplemental_authorizer(authorizer_callback)

    def set_progress_handler(
        self,
        progress_handler: Callable[[], int] | None,
        n: int,
        /,
    ) -> None:
        self.__connection.set_progress_handler(progress_handler, n)

    def set_trace_callback(
        self,
        trace_callback: Callable[[str], Any] | None,
        /,
    ) -> None:
        if trace_callback is not None and not callable(trace_callback):
            raise TypeError("trace callback must be callable or None")
        sqlite3.Connection.set_trace_callback(
            self.__connection,
            trace_callback,
        )

    @property
    def authorizer_call_count(self) -> int:
        return self.__connection.authorizer_call_count

    @property
    def authorizer_denial_count(self) -> int:
        return self.__connection.authorizer_denial_count

    @property
    def authorizer_action_codes(self) -> tuple[int, ...]:
        return self.__connection.authorizer_action_codes

    @property
    def authorizer_denial_codes(self) -> tuple[int, ...]:
        return self.__connection.authorizer_denial_codes

    @property
    def initialization_sql_trace(self) -> tuple[tuple[str, bool], ...]:
        return self.__connection.initialization_sql_trace

    @property
    def initialization_authorizer_action_codes(self) -> tuple[int, ...]:
        return self.__connection.initialization_authorizer_action_codes

    @property
    def initialization_capability_available(self) -> bool:
        return self.__connection.initialization_capability_available

    @property
    def protection_ready(self) -> bool:
        return self.__connection.protection_ready

    def _check_deadline(self) -> None:
        self.__connection.check_deadline()

    def __enter__(self) -> _ReadOnlyConnectionFacade:
        try:
            self._check_deadline()
        except BaseException:
            try:
                self.close()
            except BaseException as cleanup_error:
                try:
                    LOGGER.debug(
                        "Read-only facade close failed after context entry failure",
                        exc_info=(
                            type(cleanup_error),
                            cleanup_error,
                            cleanup_error.__traceback__,
                        ),
                    )
                except BaseException:
                    pass
            raise
        return self

    def __exit__(self, *exc_info: object) -> bool:
        body_failed = bool(exc_info and exc_info[0] is not None)
        rollback_error: BaseException | None = None
        try:
            self.rollback()
        except BaseException as exc:
            rollback_error = exc
        finally:
            try:
                self.close()
            except BaseException:
                if not body_failed and rollback_error is None:
                    raise
                LOGGER.debug("Read-only facade close failed", exc_info=True)
        if rollback_error is not None:
            if body_failed:
                LOGGER.debug(
                    "Read-only facade rollback failed",
                    exc_info=(
                        type(rollback_error),
                        rollback_error,
                        rollback_error.__traceback__,
                    ),
                )
            else:
                raise rollback_error
        return False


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

    def _prepare_connection(self, conn: sqlite3.Connection) -> None:
        """Trusted subclasses can attach read-only views before sealing the facade."""

    def connect(
        self,
        *,
        deadline: float | None = None,
    ) -> _ReadOnlyConnectionFacade:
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
            cached_statements=0,
            factory=_DeadlineConnection,
        )
        try:
            if not isinstance(conn, _DeadlineConnection):
                raise RuntimeError("read-only SQLite deadline connection unavailable")
            self._prepare_connection(conn)
            conn.begin_initialization_trace()
            conn.configure_deadline(active_deadline, self.query_timeout_ms)
            conn.row_factory = sqlite3.Row
            conn.install_readonly_authorizer()
            conn.install_mandatory_progress_handler()
            conn.execute_initialization("PRAGMA query_only=ON")
            conn.end_initialization_trace()
            conn.check_deadline()
            if conn.initialization_capability_available or not conn.protection_ready:
                raise RuntimeError("read-only SQLite protection initialization incomplete")
            return _ReadOnlyConnectionFacade(conn)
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
    ) -> Generator[_ReadOnlyConnectionFacade, None, None]:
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
        conn: _ReadOnlyConnectionFacade,
        deadline: float,
    ) -> None:
        def progress() -> int:
            return 1 if time.monotonic() >= deadline else 0

        conn.set_progress_handler(progress, 25_000)

    def check_snapshot_deadline(self, conn: _ReadOnlyConnectionFacade) -> None:
        conn._check_deadline()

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
        uncommented = _sql_without_comments(sql)
        normalized = " ".join(uncommented.strip().lower().split())
        if not normalized:
            raise ReadOnlyViolation("Empty SQL is not allowed")
        if normalized.startswith("pragma"):
            pragma = _parse_pragma_statement(sql)
            if pragma is None or not pragma.allowed:
                raise ReadOnlyViolation(f"Unsafe PRAGMA is not allowed: {sql}")
            return
        if not normalized.startswith(READ_PREFIXES):
            raise ReadOnlyViolation(f"Only read SQL is allowed: {sql[:80]}")
