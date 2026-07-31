from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from library_manager.asset_identity import plan_asset_identity_backfill
from library_manager.config import load_config
from library_manager.db.readonly import QueryTimeoutError, ReadOnlySQLite


PLANNER_MAX_JSON_BYTES = 32_768
PLANNER_MAX_STRUCTURE_NODES = 4_096
PLANNER_MAX_NESTING_DEPTH = 32
MAX_QUERY_TIMEOUT_MS = 2_147_483_647
PLANNER_SCHEMA_STATUSES = frozenset(
    {"ready", "absent", "partial", "damaged", "incompatible"}
)

# This is the final output path when even normal error rendering cannot be
# trusted. It is intentionally a prevalidated compact ASCII JSON literal.
ULTIMATE_FALLBACK_JSON = (
    '{"database_written":false,'
    '"error_code":"planner_output_failure",'
    '"message":"Planner output could not be produced safely.",'
    '"read_only":true,"status":"error"}'
)

_SAFE_ERROR_ENCODER = json.JSONEncoder(
    ensure_ascii=True,
    separators=(",", ":"),
    sort_keys=True,
    allow_nan=False,
)


class InvalidArgumentsError(ValueError):
    """Raised instead of allowing argparse to terminate outside JSON handling."""


class PlannerPayloadError(ValueError):
    """Raised when planner output cannot be made into bounded public JSON."""


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise InvalidArgumentsError(message)


def _positive_integer(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    if parsed > MAX_QUERY_TIMEOUT_MS:
        raise argparse.ArgumentTypeError(
            f"must not exceed {MAX_QUERY_TIMEOUT_MS}"
        )
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(
        description=(
            "Inspect immutable asset-identity schema readiness and legacy-row "
            "coverage without creating schema or allocating IDs."
        )
    )
    parser.add_argument(
        "--profile",
        choices=("fixture", "production"),
        default="fixture",
        help="Configured database profile to inspect.",
    )
    parser.add_argument(
        "--db-path",
        help=(
            "Explicit SQLite database path. Overrides --profile and is still "
            "opened with mode=ro and PRAGMA query_only=ON."
        ),
    )
    parser.add_argument(
        "--query-timeout-ms",
        type=_positive_integer,
        default=30_000,
        help="Maximum duration for the complete SQLite read snapshot.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except InvalidArgumentsError:
        return _print_error(
            "invalid_arguments",
            "Invalid command-line arguments.",
        )

    deadline = time.monotonic() + (args.query_timeout_ms / 1000.0)
    try:
        if args.db_path:
            db_path = Path(args.db_path)
        else:
            config = load_config()
            db_path = (
                config.database.production_path
                if args.profile == "production"
                else config.database.fixture_path
            )
        _check_deadline(deadline, args.query_timeout_ms)
        db = ReadOnlySQLite(
            db_path,
            query_timeout_ms=args.query_timeout_ms,
            operation_deadline=deadline,
        )
        db.check_operation_deadline(deadline)
        raw_payload = plan_asset_identity_backfill(db)
        db.check_operation_deadline(deadline)
        payload = _prepare_planner_payload(
            raw_payload,
            deadline=deadline,
            timeout_ms=args.query_timeout_ms,
        )
        db.check_operation_deadline(deadline)
        exit_code = 0 if payload["write_ready"] else 2
        return _print_payload(
            payload,
            intended_exit_code=exit_code,
            deadline=deadline,
            timeout_ms=args.query_timeout_ms,
        )
    except FileNotFoundError:
        return _print_error(
            "database_not_found",
            "SQLite database was not found.",
        )
    except QueryTimeoutError:
        return _print_error(
            "query_timeout",
            "SQLite inspection exceeded its configured timeout.",
        )
    except PlannerPayloadError:
        return _print_error(
            "planner_output_invalid",
            "Planner output could not be serialized safely.",
        )
    except sqlite3.DatabaseError as exc:
        error_code = _sqlite_error_code(exc)
        return _print_error(
            error_code,
            "SQLite database inspection failed.",
        )
    except OSError:
        return _print_error(
            "database_unreadable",
            "SQLite database could not be opened for read-only inspection.",
        )
    except Exception:
        return _print_error(
            "internal_error",
            "Asset-identity planning failed.",
        )


def _print_error(error_code: str, message: str) -> int:
    payload = {
        "status": "error",
        "error_code": error_code,
        "message": message,
        "read_only": True,
        "database_written": False,
    }
    try:
        rendered = _SAFE_ERROR_ENCODER.encode(payload)
        _validate_rendered_object(rendered)
        if _stdout_size(rendered) > PLANNER_MAX_JSON_BYTES:
            rendered = ULTIMATE_FALLBACK_JSON
    except Exception:
        rendered = ULTIMATE_FALLBACK_JSON
    sys.stdout.write(rendered + "\n")
    return 1


def _print_payload(
    payload: dict[str, object],
    *,
    intended_exit_code: int,
    deadline: float | None = None,
    timeout_ms: int = 30_000,
) -> int:
    _check_deadline(deadline, timeout_ms)
    try:
        rendered = _render_json(payload)
    except Exception as exc:
        raise PlannerPayloadError(
            "Planner payload serialization failed"
        ) from exc
    _check_deadline(deadline, timeout_ms)
    effective_exit_code = intended_exit_code
    rendered_size = _stdout_size(rendered)
    _check_deadline(deadline, timeout_ms)
    if rendered_size > PLANNER_MAX_JSON_BYTES:
        fallback_payload = {
            "status": "error",
            "error_code": "planner_output_limit",
            "message": "Planner diagnostics exceeded the output limit.",
            "schema_status": _safe_schema_status(
                payload.get("schema_status")
            ),
            "write_ready": payload.get("write_ready") is True,
            "diagnostics_truncated": True,
            "maximum_json_bytes": PLANNER_MAX_JSON_BYTES,
            "read_only": True,
            "database_written": False,
        }
        try:
            rendered = _render_json(fallback_payload)
        except Exception as exc:
            raise PlannerPayloadError(
                "Planner fallback serialization failed"
            ) from exc
        effective_exit_code = 1
        _check_deadline(deadline, timeout_ms)
        fallback_size = _stdout_size(rendered)
        _check_deadline(deadline, timeout_ms)
        if fallback_size > PLANNER_MAX_JSON_BYTES:
            rendered = ULTIMATE_FALLBACK_JSON
        else:
            _validate_rendered_object(rendered)
            _check_deadline(deadline, timeout_ms)
    else:
        _validate_rendered_object(rendered)
        _check_deadline(deadline, timeout_ms)
    if _stdout_size(rendered) > PLANNER_MAX_JSON_BYTES:
        rendered = ULTIMATE_FALLBACK_JSON
        effective_exit_code = 1
    _check_deadline(deadline, timeout_ms)
    sys.stdout.write(rendered + "\n")
    return effective_exit_code


def _render_json(payload: dict[str, object]) -> str:
    return json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )


def _stdout_size(rendered: str) -> int:
    return len((rendered + "\n").encode("utf-8"))


def _validate_rendered_object(rendered: str) -> None:
    if type(rendered) is not str or "\n" in rendered or "\r" in rendered:
        raise PlannerPayloadError(
            "Planner renderer did not return one JSON line"
        )
    try:
        decoded = json.loads(
            rendered,
            parse_constant=_reject_json_constant,
        )
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PlannerPayloadError(
            "Planner renderer returned invalid JSON"
        ) from exc
    if type(decoded) is not dict:
        raise PlannerPayloadError(
            "Planner renderer did not return a JSON object"
        )


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _check_deadline(
    deadline: float | None,
    timeout_ms: int,
) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise QueryTimeoutError(f"Query exceeded {timeout_ms} ms")


def _safe_schema_status(value: object) -> str | None:
    if type(value) is str and value in PLANNER_SCHEMA_STATUSES:
        return value
    return None


def _prepare_planner_payload(
    payload: object,
    *,
    deadline: float,
    timeout_ms: int,
) -> dict[str, object]:
    state = {"nodes": 0}
    sanitized = _sanitize_public_value(
        payload,
        deadline=deadline,
        timeout_ms=timeout_ms,
        state=state,
        ancestors=set(),
        depth=0,
    )
    if type(sanitized) is not dict:
        raise PlannerPayloadError("Planner payload must be a JSON object")
    write_ready = sanitized.get("write_ready")
    if type(write_ready) is not bool:
        raise PlannerPayloadError(
            "Planner write_ready must be a boolean"
        )
    schema_status = sanitized.get("schema_status")
    if _safe_schema_status(schema_status) is None:
        raise PlannerPayloadError(
            "Planner schema_status is invalid"
        )
    return sanitized


def _sanitize_public_value(
    value: object,
    *,
    deadline: float,
    timeout_ms: int,
    state: dict[str, int],
    ancestors: set[int],
    depth: int,
) -> Any:
    _check_deadline(deadline, timeout_ms)
    if depth > PLANNER_MAX_NESTING_DEPTH:
        raise PlannerPayloadError(
            "Planner payload nesting is too deep"
        )
    state["nodes"] += 1
    if state["nodes"] > PLANNER_MAX_STRUCTURE_NODES:
        raise PlannerPayloadError(
            "Planner payload structure is too large"
        )

    if value is None or type(value) in {bool, int, str}:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise PlannerPayloadError(
                "Planner payload contains a non-finite number"
            )
        return value

    if type(value) is dict:
        identity = id(value)
        if identity in ancestors:
            raise PlannerPayloadError(
                "Planner payload contains a cycle"
            )
        ancestors.add(identity)
        try:
            result: dict[str, object] = {}
            for key, nested in value.items():
                _check_deadline(deadline, timeout_ms)
                if type(key) is not str:
                    raise PlannerPayloadError(
                        "Planner payload keys must be strings"
                    )
                if key.startswith("_"):
                    continue
                result[key] = _sanitize_public_value(
                    nested,
                    deadline=deadline,
                    timeout_ms=timeout_ms,
                    state=state,
                    ancestors=ancestors,
                    depth=depth + 1,
                )
            return result
        finally:
            ancestors.remove(identity)

    if type(value) in {list, tuple}:
        identity = id(value)
        if identity in ancestors:
            raise PlannerPayloadError(
                "Planner payload contains a cycle"
            )
        ancestors.add(identity)
        try:
            return [
                _sanitize_public_value(
                    nested,
                    deadline=deadline,
                    timeout_ms=timeout_ms,
                    state=state,
                    ancestors=ancestors,
                    depth=depth + 1,
                )
                for nested in value
            ]
        finally:
            ancestors.remove(identity)

    raise PlannerPayloadError(
        "Planner payload contains a non-JSON value"
    )


def _sqlite_error_code(exc: sqlite3.DatabaseError) -> str:
    sqlite_error_code = getattr(exc, "sqlite_errorcode", None)
    if type(sqlite_error_code) is int:
        primary_code = sqlite_error_code & 0xFF
        if primary_code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            return "database_busy"
        if primary_code == sqlite3.SQLITE_AUTH:
            return "database_authorization_failed"
        if primary_code == sqlite3.SQLITE_READONLY:
            return "database_readonly"
        if primary_code in {
            sqlite3.SQLITE_CANTOPEN,
            sqlite3.SQLITE_CORRUPT,
            sqlite3.SQLITE_IOERR,
            sqlite3.SQLITE_NOTADB,
            sqlite3.SQLITE_PERM,
        }:
            return "database_unreadable"
    message = str(exc).lower()
    if "locked" in message or "busy" in message:
        return "database_busy"
    if "not authorized" in message or "authorization denied" in message:
        return "database_authorization_failed"
    if "readonly" in message or "query_only" in message:
        return "database_readonly"
    if _is_unreadable_database_error(exc) or any(
        marker in message
        for marker in (
            "unable to open",
            "disk i/o",
            "i/o error",
            "permission denied",
        )
    ):
        return "database_unreadable"
    return "database_error"


def _is_unreadable_database_error(exc: sqlite3.DatabaseError) -> bool:
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "file is not a database",
            "database disk image is malformed",
            "unsupported file format",
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
