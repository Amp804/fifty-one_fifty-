from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable, Sequence

from library_manager.config import load_config

LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR = "LIBRARY_MANAGER_LEGACY_TAG_AUDIT_WRITE_ACKNOWLEDGEMENT"
LEGACY_WRITE_ACKNOWLEDGEMENT_VALUE = "I_ACKNOWLEDGE_LEGACY_TAG_AUDIT_WRITES"
PRODUCTION_WRITE_QUARANTINE_CODE = "legacy_tag_audit_production_writes_quarantined"
PRODUCTION_WRITE_QUARANTINE_MESSAGE = (
    "Legacy direct production tag-audit writes are quarantined. Production metadata writes must use a future "
    "reviewed controlled-writer contract. The legacy acknowledgement environment variable is not authorization "
    "to bypass this quarantine."
)


class LegacyTagAuditProductionWriteQuarantined(RuntimeError):
    def __init__(self) -> None:
        super().__init__(PRODUCTION_WRITE_QUARANTINE_MESSAGE)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "blocked",
            "code": PRODUCTION_WRITE_QUARANTINE_CODE,
            "database_written": False,
            "message": PRODUCTION_WRITE_QUARANTINE_MESSAGE,
            "legacy_acknowledgement_environment_variable": LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR,
            "acknowledgement_authorizes_bypass": False,
            "suggestion": (
                "Use fixture or temporary databases for legacy tests and defer production metadata writes to a "
                "reviewed controlled-writer contract."
            ),
        }


@dataclass(frozen=True)
class SchemaStatement:
    object_type: str
    object_name: str
    sql: str


@dataclass(frozen=True)
class SchemaSetupResult:
    db_path: str
    applied: bool
    dry_run: bool
    statement_count: int
    table_count: int
    index_count: int
    report_path: str
    statements: list[dict[str, str]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


TAG_AUDIT_TABLES = (
    "tag_audit_runs",
    "tag_audit_rules",
    "tag_audit_candidates",
    "tag_audit_evidence",
    "tag_audit_proposals",
    "tag_audit_exports",
)

TAG_AUDIT_INDEXES = (
    "idx_tag_audit_runs_run_key",
    "idx_tag_audit_candidates_run_id",
    "idx_tag_audit_candidates_file_id",
    "idx_tag_audit_candidates_logical_root",
    "idx_tag_audit_candidates_status",
    "idx_tag_audit_evidence_run_id",
    "idx_tag_audit_evidence_file_id",
    "idx_tag_audit_evidence_type",
    "idx_tag_audit_proposals_run_id",
    "idx_tag_audit_proposals_file_id",
    "idx_tag_audit_proposals_tag_value",
    "idx_tag_audit_proposals_review_status",
    "idx_tag_audit_proposals_operation",
)


CREATE_TABLE_STATEMENTS: tuple[SchemaStatement, ...] = (
    SchemaStatement(
        "table",
        "tag_audit_runs",
        """
        CREATE TABLE IF NOT EXISTS tag_audit_runs (
            tag_audit_run_id INTEGER PRIMARY KEY,
            run_key TEXT UNIQUE NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL,
            mode TEXT NOT NULL,
            db_path TEXT,
            config_json TEXT NOT NULL,
            root_filter_json TEXT,
            include_roots_json TEXT,
            exclude_roots_json TEXT,
            include_folder_patterns_json TEXT,
            exclude_folder_patterns_json TEXT,
            candidate_count INTEGER DEFAULT 0,
            proposal_count INTEGER DEFAULT 0,
            error_count INTEGER DEFAULT 0,
            notes TEXT
        )
        """,
    ),
    SchemaStatement(
        "table",
        "tag_audit_rules",
        """
        CREATE TABLE IF NOT EXISTS tag_audit_rules (
            tag_audit_rule_id INTEGER PRIMARY KEY,
            rule_key TEXT UNIQUE NOT NULL,
            rule_version TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            priority INTEGER NOT NULL DEFAULT 100,
            rule_type TEXT NOT NULL,
            include_roots_json TEXT,
            exclude_roots_json TEXT,
            include_path_patterns_json TEXT,
            exclude_path_patterns_json TEXT,
            imply_tags_json TEXT,
            exclude_tags_json TEXT,
            weak_patterns_json TEXT,
            description TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
        """,
    ),
    SchemaStatement(
        "table",
        "tag_audit_candidates",
        """
        CREATE TABLE IF NOT EXISTS tag_audit_candidates (
            tag_audit_candidate_id INTEGER PRIMARY KEY,
            tag_audit_run_id INTEGER NOT NULL,
            file_id INTEGER,
            logical_root TEXT,
            relative_path TEXT,
            absolute_path TEXT,
            folder_path TEXT,
            filename TEXT,
            existing_tags_json TEXT,
            existing_aliases_json TEXT,
            existing_caption_summary TEXT,
            candidate_type TEXT NOT NULL,
            confidence_hint REAL,
            status TEXT NOT NULL DEFAULT 'pending',
            reason TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(tag_audit_run_id) REFERENCES tag_audit_runs(tag_audit_run_id)
        )
        """,
    ),
    SchemaStatement(
        "table",
        "tag_audit_evidence",
        """
        CREATE TABLE IF NOT EXISTS tag_audit_evidence (
            tag_audit_evidence_id INTEGER PRIMARY KEY,
            tag_audit_run_id INTEGER NOT NULL,
            tag_audit_candidate_id INTEGER,
            file_id INTEGER,
            evidence_type TEXT NOT NULL,
            evidence_key TEXT,
            evidence_value TEXT,
            source_table TEXT,
            source_column TEXT,
            source_path TEXT,
            strength TEXT NOT NULL,
            notes TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(tag_audit_run_id) REFERENCES tag_audit_runs(tag_audit_run_id),
            FOREIGN KEY(tag_audit_candidate_id) REFERENCES tag_audit_candidates(tag_audit_candidate_id)
        )
        """,
    ),
    SchemaStatement(
        "table",
        "tag_audit_proposals",
        """
        CREATE TABLE IF NOT EXISTS tag_audit_proposals (
            tag_audit_proposal_id INTEGER PRIMARY KEY,
            tag_audit_run_id INTEGER NOT NULL,
            tag_audit_candidate_id INTEGER,
            file_id INTEGER,
            operation TEXT NOT NULL,
            tag_namespace TEXT,
            tag_value TEXT NOT NULL,
            normalized_tag_value TEXT,
            confidence REAL,
            confidence_label TEXT,
            review_status TEXT NOT NULL DEFAULT 'pending',
            auto_apply_allowed INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            reviewed_by TEXT,
            review_notes TEXT,
            FOREIGN KEY(tag_audit_run_id) REFERENCES tag_audit_runs(tag_audit_run_id),
            FOREIGN KEY(tag_audit_candidate_id) REFERENCES tag_audit_candidates(tag_audit_candidate_id)
        )
        """,
    ),
    SchemaStatement(
        "table",
        "tag_audit_exports",
        """
        CREATE TABLE IF NOT EXISTS tag_audit_exports (
            tag_audit_export_id INTEGER PRIMARY KEY,
            tag_audit_run_id INTEGER NOT NULL,
            export_type TEXT NOT NULL,
            export_path TEXT NOT NULL,
            row_count INTEGER,
            created_at TEXT NOT NULL,
            notes TEXT,
            FOREIGN KEY(tag_audit_run_id) REFERENCES tag_audit_runs(tag_audit_run_id)
        )
        """,
    ),
)


CREATE_INDEX_STATEMENTS: tuple[SchemaStatement, ...] = (
    SchemaStatement("index", "idx_tag_audit_runs_run_key", "CREATE INDEX IF NOT EXISTS idx_tag_audit_runs_run_key ON tag_audit_runs(run_key)"),
    SchemaStatement(
        "index",
        "idx_tag_audit_candidates_run_id",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_candidates_run_id ON tag_audit_candidates(tag_audit_run_id)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_candidates_file_id",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_candidates_file_id ON tag_audit_candidates(file_id)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_candidates_logical_root",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_candidates_logical_root ON tag_audit_candidates(logical_root)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_candidates_status",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_candidates_status ON tag_audit_candidates(status)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_evidence_run_id",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_evidence_run_id ON tag_audit_evidence(tag_audit_run_id)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_evidence_file_id",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_evidence_file_id ON tag_audit_evidence(file_id)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_evidence_type",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_evidence_type ON tag_audit_evidence(evidence_type)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_proposals_run_id",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_proposals_run_id ON tag_audit_proposals(tag_audit_run_id)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_proposals_file_id",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_proposals_file_id ON tag_audit_proposals(file_id)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_proposals_tag_value",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_proposals_tag_value ON tag_audit_proposals(tag_value)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_proposals_review_status",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_proposals_review_status ON tag_audit_proposals(review_status)",
    ),
    SchemaStatement(
        "index",
        "idx_tag_audit_proposals_operation",
        "CREATE INDEX IF NOT EXISTS idx_tag_audit_proposals_operation ON tag_audit_proposals(operation)",
    ),
)


def planned_schema_statements() -> list[SchemaStatement]:
    return [*CREATE_TABLE_STATEMENTS, *CREATE_INDEX_STATEMENTS]


def setup_tag_audit_schema(
    db_path: str | Path,
    *,
    apply: bool = False,
    dry_run: bool = False,
    allow_db_path: bool = False,
    expected_db_paths: Sequence[str | Path] | None = None,
    reports_dir: str | Path = Path("reports") / "tag_audit_schema",
) -> SchemaSetupResult:
    if apply and dry_run:
        raise ValueError("--apply and --dry-run are mutually exclusive")
    if not apply and not dry_run:
        dry_run = True
    if apply:
        quarantine_legacy_tag_audit_production_write(db_path)
        require_legacy_tag_audit_write_acknowledgement()

    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"SQLite database not found: {path}")
    if not allow_db_path:
        expected = list(expected_db_paths or [load_config().database.production_path])
        if not _path_matches_any(path, expected):
            expected_text = ", ".join(str(item) for item in expected)
            raise ValueError(
                f"Refusing unexpected database path: {path}. Expected one of: {expected_text}. "
                "Pass --allow-db-path for synthetic fixtures or reviewed alternate paths."
            )

    statements = planned_schema_statements()
    for statement in statements:
        ensure_schema_statement_allowed(statement)

    if apply:
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            for statement in statements:
                conn.execute(_single_sql(statement.sql))
            conn.commit()
        finally:
            conn.close()

    report_path = write_schema_setup_report(path, statements, applied=apply, reports_dir=reports_dir)
    return SchemaSetupResult(
        db_path=str(path),
        applied=apply,
        dry_run=not apply,
        statement_count=len(statements),
        table_count=len(CREATE_TABLE_STATEMENTS),
        index_count=len(CREATE_INDEX_STATEMENTS),
        report_path=str(report_path),
        statements=[{"object_type": item.object_type, "object_name": item.object_name, "sql": _single_sql(item.sql)} for item in statements],
    )


def ensure_schema_statement_allowed(statement: SchemaStatement) -> None:
    sql = " ".join(statement.sql.strip().split()).lower()
    if statement.object_type == "table":
        if statement.object_name not in TAG_AUDIT_TABLES:
            raise ValueError(f"Refusing non-audit table: {statement.object_name}")
        pattern = rf"^create table if not exists {re.escape(statement.object_name)}\b"
    elif statement.object_type == "index":
        if statement.object_name not in TAG_AUDIT_INDEXES:
            raise ValueError(f"Refusing non-audit index: {statement.object_name}")
        pattern = rf"^create index if not exists {re.escape(statement.object_name)}\b"
    else:
        raise ValueError(f"Unsupported schema object type: {statement.object_type}")
    if not re.match(pattern, sql):
        raise ValueError(f"Refusing unexpected schema SQL for {statement.object_name}: {_single_sql(statement.sql)}")


def require_legacy_tag_audit_write_acknowledgement(value: str | None = None) -> None:
    acknowledgement = value if value is not None else os.environ.get(LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR)
    if acknowledgement != LEGACY_WRITE_ACKNOWLEDGEMENT_VALUE:
        raise RuntimeError(
            f"Set {LEGACY_WRITE_ACKNOWLEDGEMENT_ENV_VAR} to the exact documented acknowledgement value before using legacy tag-audit writes."
        )


def quarantine_legacy_tag_audit_production_write(db_path: str | Path) -> None:
    configured_production_path = load_config().database.production_path
    if _paths_refer_to_same_database(Path(db_path), configured_production_path):
        raise LegacyTagAuditProductionWriteQuarantined()


def ensure_write_targets_tag_audit(sql: str) -> None:
    normalized = " ".join(sql.strip().lower().split())
    if re.match(r"^insert\s+(or\s+\w+\s+)?into\s+tag_audit_", normalized):
        return
    if normalized.startswith("update tag_audit_runs set "):
        _ensure_safe_run_lifecycle_update(normalized, sql)
        return
    raise ValueError(f"Refusing SQL write outside permitted tag_audit append/lifecycle operations: {sql[:120]}")


def execute_audit_write(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
    quarantine_legacy_tag_audit_connection_write(conn)
    require_legacy_tag_audit_write_acknowledgement()
    ensure_write_targets_tag_audit(sql)
    return conn.execute(sql, tuple(params))


def executemany_audit_write(conn: sqlite3.Connection, sql: str, rows: Iterable[Iterable[Any]]) -> sqlite3.Cursor:
    quarantine_legacy_tag_audit_connection_write(conn)
    require_legacy_tag_audit_write_acknowledgement()
    ensure_write_targets_tag_audit(sql)
    return conn.executemany(sql, [tuple(row) for row in rows])


def quarantine_legacy_tag_audit_connection_write(conn: sqlite3.Connection) -> None:
    configured_production_path = load_config().database.production_path
    database_rows = conn.execute("PRAGMA database_list").fetchall()
    for row in database_rows:
        database_name = str(row[1] or "")
        database_path = str(row[2] or "").strip()
        if database_name == "temp" or not database_path:
            continue
        if _paths_refer_to_same_database(Path(database_path), configured_production_path):
            raise LegacyTagAuditProductionWriteQuarantined()


def _ensure_safe_run_lifecycle_update(normalized: str, original_sql: str) -> None:
    allowed_columns = {
        "candidate_count",
        "config_json",
        "error_count",
        "finished_at",
        "mode",
        "notes",
        "proposal_count",
        "status",
    }
    match = re.match(r"^update tag_audit_runs set (?P<set_clause>.+) where tag_audit_run_id\s*=\s*\?$", normalized)
    if not match:
        raise ValueError(f"Refusing unsafe tag_audit_runs lifecycle update: {original_sql[:120]}")
    columns = {
        assignment.split("=", 1)[0].strip()
        for assignment in match.group("set_clause").split(",")
        if assignment.strip()
    }
    if not columns or not columns.issubset(allowed_columns):
        raise ValueError(f"Refusing unsafe tag_audit_runs lifecycle columns: {original_sql[:120]}")


def tag_audit_tables_exist(conn: sqlite3.Connection) -> bool:
    rows = conn.execute(
        """
        SELECT name
        FROM sqlite_schema
        WHERE type='table' AND name LIKE 'tag_audit_%'
        """
    ).fetchall()
    names = {str(row[0]) for row in rows}
    return set(TAG_AUDIT_TABLES).issubset(names)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True)


def write_schema_setup_report(
    db_path: Path,
    statements: Sequence[SchemaStatement],
    *,
    applied: bool,
    reports_dir: str | Path,
) -> Path:
    output_dir = Path(reports_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    mode = "apply" if applied else "dry_run"
    path = output_dir / f"tag_audit_schema_{stamp}_{mode}.md"
    lines = [
        "# Tag Audit Schema Setup",
        "",
        f"- database: `{db_path}`",
        f"- mode: `{mode}`",
        f"- generated_at: `{utc_now()}`",
        f"- statements: `{len(statements)}`",
        "",
        "## Manifest",
        "",
    ]
    for index, statement in enumerate(statements, start=1):
        lines.extend(
            [
                f"### {index}. {statement.object_type}: `{statement.object_name}`",
                "",
                "```sql",
                _single_sql(statement.sql),
                "```",
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _single_sql(sql: str) -> str:
    return " ".join(sql.strip().split())


def _path_matches_any(path: Path, expected_paths: Sequence[str | Path]) -> bool:
    return any(_paths_refer_to_same_database(path, Path(expected)) for expected in expected_paths)


def _paths_refer_to_same_database(path: Path, expected: Path) -> bool:
    try:
        if path.exists() and expected.exists() and os.path.samefile(path, expected):
            return True
    except OSError:
        pass
    return _normalized_path(path) == _normalized_path(expected)


def _normalized_path(path: Path) -> str:
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        resolved = Path(os.path.abspath(path))
    return os.path.normcase(os.path.normpath(str(resolved)))
