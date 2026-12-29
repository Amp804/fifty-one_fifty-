"""Narrow, guarded persistence for verified whole-image SigLIP2 results."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from library_manager.config import AppConfig
from library_manager.model_input import CurrentModelInputAdapter, VerifiedModelInput
from library_manager.siglip2_current_location import (
    SIGLIP2_L2_NORMALIZATION_POLICY,
    VerifiedSigLIP2WholeImageResult,
    valid_l2_siglip2_embedding,
)


SIGLIP2_CURRENT_RECEIPT_TABLE = "siglip2_current_embedding_receipts"
SIGLIP2_PRODUCTION_CONFIRMATION = "PERSIST_SIGLIP2_WHOLE_IMAGE"


def legacy_whole_image_exists(conn: Any, file_id: int, model: str) -> bool:
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name='image_embeddings'").fetchone() is None:
        return False
    columns = {str(row[1]) for row in conn.execute("PRAGMA main.table_info(image_embeddings)").fetchall()}
    if not {"file_id", "model"}.issubset(columns):
        return True
    kind_clause = ""
    if "model_kind" in columns:
        kind_clause = " AND (model_kind IS NULL OR LOWER(TRIM(model_kind)) IN ('full_image','siglip'))"
    return conn.execute(
        f"SELECT 1 FROM image_embeddings WHERE file_id=? AND model=?{kind_clause} LIMIT 1",
        (file_id, model),
    ).fetchone() is not None

_RECEIPT_COLUMNS = (
    "file_id",
    "asset_id",
    "content_sha256",
    "byte_count",
    "model_identity",
    "model_revision",
    "preprocessing_identity",
    "processor_config_identity",
    "output_encoding",
    "normalization_policy",
    "embedding_dim",
    "embedding",
    "embedding_sha256",
    "job_id",
    "processed_at",
)
_RECEIPT_PRIMARY_KEY = (
    "file_id",
    "model_identity",
    "model_revision",
    "preprocessing_identity",
    "processor_config_identity",
)


def _normalize_schema_token(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    text = text.replace('"', "").replace("`", "")
    text = re.sub(r"\[([^]]+)\]", r"\1", text)
    return re.sub(r"\s+", " ", text)


def _extract_check_expressions(sql: str) -> tuple[str, ...]:
    """Extract CHECK expressions without hashing SQLite's raw SQL text."""

    expressions: list[str] = []
    for match in re.finditer(r"\bcheck\s*\(", sql, flags=re.IGNORECASE):
        depth = 1
        index = match.end()
        start = index
        quote: str | None = None
        while index < len(sql) and depth:
            char = sql[index]
            if quote:
                if char == quote and (index + 1 >= len(sql) or sql[index + 1] != quote):
                    quote = None
                elif char == quote:
                    index += 1
            elif char in {"'", '"', '`'}:
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            index += 1
        if depth == 0:
            expression = sql[start : index - 1]
            expression = _normalize_schema_token(expression) or ""
            expression = re.sub(r"\s*([(),=<>])\s*", r"\1", expression)
            expressions.append(expression)
    return tuple(sorted(expressions))


def _receipt_schema_descriptor_from_connection(conn: sqlite3.Connection) -> dict[str, object] | None:
    table = conn.execute(
        "SELECT name, sql FROM main.sqlite_schema WHERE type='table' AND name=?",
        (SIGLIP2_CURRENT_RECEIPT_TABLE,),
    ).fetchone()
    if table is None:
        return None
    columns = conn.execute(f"PRAGMA main.table_info({SIGLIP2_CURRENT_RECEIPT_TABLE})").fetchall()
    ordered_columns = tuple(
        (
            str(row[1]).lower(),
            _normalize_schema_token(row[2]),
            int(row[3] or 0),
            _normalize_schema_token(row[4]),
            int(row[5] or 0),
        )
        for row in columns
    )
    foreign_keys = conn.execute(f"PRAGMA main.foreign_key_list({SIGLIP2_CURRENT_RECEIPT_TABLE})").fetchall()
    ordered_foreign_keys = tuple(
        sorted(
            (
                int(row[1]),
                str(row[3]).lower(),
                str(row[2]).lower(),
                str(row[4]).lower(),
                str(row[5]).upper(),
                str(row[6]).upper(),
            )
            for row in foreign_keys
        )
    )
    primary_key_columns = tuple(
        column[0]
        for column in sorted(ordered_columns, key=lambda column: column[4])
        if column[4]
    )
    return {
        "table": str(table[0]).lower(),
        "columns": ordered_columns,
        "foreign_keys": ordered_foreign_keys,
        # The reviewed uniqueness contract is the composite primary key.  Its
        # ordered columns are available from table_info without relying on
        # formatting- or name-sensitive index metadata.
        "unique_indexes": (primary_key_columns,) if primary_key_columns else (),
        "checks": _extract_check_expressions(str(table[1] or "")),
    }


_CANONICAL_RECEIPT_SCHEMA_DESCRIPTOR = {
    "table": SIGLIP2_CURRENT_RECEIPT_TABLE,
    "columns": (
        ("file_id", "integer", 1, None, 1),
        ("asset_id", "text", 1, None, 0),
        ("content_sha256", "text", 1, None, 0),
        ("byte_count", "integer", 1, None, 0),
        ("model_identity", "text", 1, None, 2),
        ("model_revision", "text", 1, None, 3),
        ("preprocessing_identity", "text", 1, None, 4),
        ("processor_config_identity", "text", 1, None, 5),
        ("output_encoding", "text", 1, None, 0),
        ("normalization_policy", "text", 1, None, 0),
        ("embedding_dim", "integer", 1, None, 0),
        ("embedding", "blob", 1, None, 0),
        ("embedding_sha256", "text", 1, None, 0),
        ("job_id", "text", 1, None, 0),
        ("processed_at", "text", 1, None, 0),
    ),
    "foreign_keys": ((0, "file_id", "files", "file_id", "NO ACTION", "NO ACTION"),),
    "unique_indexes": (_RECEIPT_PRIMARY_KEY,),
    "checks": ("byte_count>=0", "embedding_dim>0", "length(content_sha256)=64", "length(embedding_sha256)=64"),
}

_RECEIPT_DDL = f"""
CREATE TABLE {SIGLIP2_CURRENT_RECEIPT_TABLE} (
    file_id INTEGER NOT NULL,
    asset_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL CHECK(length(content_sha256) = 64),
    byte_count INTEGER NOT NULL CHECK(byte_count >= 0),
    model_identity TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    preprocessing_identity TEXT NOT NULL,
    processor_config_identity TEXT NOT NULL,
    output_encoding TEXT NOT NULL,
    normalization_policy TEXT NOT NULL,
    embedding_dim INTEGER NOT NULL CHECK(embedding_dim > 0),
    embedding BLOB NOT NULL,
    embedding_sha256 TEXT NOT NULL CHECK(length(embedding_sha256) = 64),
    job_id TEXT NOT NULL,
    processed_at TEXT NOT NULL,
    PRIMARY KEY (file_id, model_identity, model_revision, preprocessing_identity, processor_config_identity),
    FOREIGN KEY (file_id) REFERENCES files(file_id)
)
""".strip()


class SigLIP2PersistenceError(RuntimeError):
    """A result cannot be safely classified or persisted."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class SigLIP2PersistenceResult:
    status: str
    file_id: int
    database_written: bool
    receipt_written: bool


def siglip2_current_receipt_schema_fingerprint() -> str:
    """Return the deterministic fingerprint of material receipt-schema structure."""

    payload = json.dumps(_CANONICAL_RECEIPT_SCHEMA_DESCRIPTOR, sort_keys=True, separators=(",", ":"), default=list)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def inspect_siglip2_current_receipt_schema(conn: sqlite3.Connection) -> dict[str, object]:
    """Classify only the narrow receipt table; do not modify the database."""

    descriptor = _receipt_schema_descriptor_from_connection(conn)
    if descriptor is None:
        return {"status": "absent", "fingerprint": None}
    canonical = _CANONICAL_RECEIPT_SCHEMA_DESCRIPTOR
    status = "ready" if descriptor == canonical else "incompatible"
    descriptor_payload = json.dumps(descriptor, sort_keys=True, separators=(",", ":"), default=list)
    descriptor_fingerprint = hashlib.sha256(descriptor_payload.encode("utf-8")).hexdigest()
    return {
        "status": status,
        "columns": tuple(column[0] for column in descriptor["columns"]),
        "primary_key": _RECEIPT_PRIMARY_KEY if descriptor["unique_indexes"] == (_RECEIPT_PRIMARY_KEY,) else tuple(
            column[0] for column in descriptor["columns"] if column[4]
        ),
        "has_files_foreign_key": any(foreign_key[2] == "files" and foreign_key[1] == "file_id" for foreign_key in descriptor["foreign_keys"]),
        "descriptor": descriptor,
        "fingerprint": siglip2_current_receipt_schema_fingerprint() if status == "ready" else descriptor_fingerprint,
    }


def install_siglip2_current_receipt_schema(
    conn: sqlite3.Connection,
    *,
    target_path: str | Path,
    config: AppConfig,
    confirmation_phrase: str | None = None,
) -> dict[str, object]:
    """Install the exact receipt schema on an explicitly selected DB.

    Production installation is deliberately not implicit and is never performed
    by the result writer.  The caller must identify the connection's target and
    provide the exact confirmation for configured production; an authorized
    production installer still needs its separate backup/preview gates.
    """

    _assert_schema_install_target(conn, Path(target_path), config, confirmation_phrase)
    state = inspect_siglip2_current_receipt_schema(conn)
    if state["status"] == "ready":
        return state
    if state["status"] != "absent":
        raise SigLIP2PersistenceError(
            "receipt_schema_incompatible",
            "The current SigLIP2 receipt table is partial or incompatible.",
        )
    conn.execute(_RECEIPT_DDL)
    state = inspect_siglip2_current_receipt_schema(conn)
    if state["status"] != "ready":
        raise SigLIP2PersistenceError(
            "receipt_schema_install_failed",
            "Receipt schema did not verify after installation.",
        )
    return state


def _assert_schema_install_target(
    conn: sqlite3.Connection,
    target_path: Path,
    config: AppConfig,
    confirmation_phrase: str | None,
) -> None:
    resolved_target = target_path.resolve()
    main_rows = conn.execute("PRAGMA database_list").fetchall()
    main_paths = {Path(str(row[2])).resolve() for row in main_rows if str(row[1]) == "main" and str(row[2])}
    if main_paths != {resolved_target}:
        raise SigLIP2PersistenceError(
            "schema_install_target_mismatch",
            "The supplied receipt installation target does not match the main connection database.",
        )
    if resolved_target == config.database.production_path.resolve() and confirmation_phrase != SIGLIP2_PRODUCTION_CONFIRMATION:
        raise SigLIP2PersistenceError(
            "production_schema_install_not_authorized",
            "Configured production requires the exact SigLIP2 schema-install confirmation.",
        )


class SigLIP2ResultWriter:
    """Persist one verified whole-image result without overwriting legacy data."""

    def __init__(self, db_path: str | Path, config: AppConfig, *, timeout_seconds: float = 30.0):
        self.db_path = Path(db_path)
        self.config = config
        self.timeout_seconds = float(timeout_seconds)

    def persist(
        self,
        result: VerifiedSigLIP2WholeImageResult,
        adapter: CurrentModelInputAdapter,
        *,
        confirmation_phrase: str | None = None,
    ) -> SigLIP2PersistenceResult:
        """Reopen and revalidate the input immediately around one write transaction."""

        self._assert_target_allowed(confirmation_phrase)
        if not isinstance(result, VerifiedSigLIP2WholeImageResult):
            raise SigLIP2PersistenceError("invalid_result", "A verified SigLIP2 result is required.")
        if adapter.db.db_path.resolve() != self.db_path.resolve():
            raise SigLIP2PersistenceError(
                "adapter_database_mismatch",
                "The verified input adapter and result writer must target the same SQLite database.",
            )
        with adapter.open(result.binding) as model_input:
            self._assert_result_matches_input(result, model_input)
            return self._persist_verified(result, model_input)

    def _assert_target_allowed(self, confirmation_phrase: str | None) -> None:
        if not self.db_path.exists():
            raise FileNotFoundError(f"SQLite database not found: {self.db_path}")
        configured_production = self.config.database.production_path.resolve()
        if self.db_path.resolve() == configured_production and confirmation_phrase != SIGLIP2_PRODUCTION_CONFIRMATION:
            raise SigLIP2PersistenceError(
                "production_write_not_authorized",
                "Configured production requires the exact SigLIP2 persistence confirmation.",
            )

    def _persist_verified(
        self,
        result: VerifiedSigLIP2WholeImageResult,
        model_input: VerifiedModelInput,
    ) -> SigLIP2PersistenceResult:
        with closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                state = inspect_siglip2_current_receipt_schema(conn)
                if state["status"] != "ready":
                    raise SigLIP2PersistenceError(
                        "receipt_schema_unavailable",
                        "The exact current SigLIP2 receipt schema must be installed first.",
                    )
                model_input.verify_current_binding()
                self._assert_transaction_identity(conn, result, model_input)
                existing = self._existing_receipt(conn, result)
                if existing is not None:
                    conn.rollback()
                    return self._classify_existing_receipt(existing, result)
                if legacy_whole_image_exists(conn, result.binding.file_id, result.policy.model_identity):
                    conn.rollback()
                    return SigLIP2PersistenceResult(
                        "legacy_existing_requires_policy", result.binding.file_id, False, False
                    )
                self._insert_receipt(conn, result)
                self._assert_postcondition(conn, result)
                # The second descriptor/database check catches a mutation or
                # path/row drift during the transaction and rolls the row back.
                model_input.verify_current_binding()
                conn.commit()
                return SigLIP2PersistenceResult("persisted", result.binding.file_id, True, True)
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=self.timeout_seconds)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _assert_result_matches_input(
        self,
        result: VerifiedSigLIP2WholeImageResult,
        model_input: VerifiedModelInput,
    ) -> None:
        if (
            result.binding != model_input.binding
            or result.provenance.file_id != model_input.provenance.file_id
            or result.provenance.asset_id != model_input.provenance.asset_id
            or result.provenance.content_sha256 != model_input.provenance.content_sha256
            or result.provenance.size_bytes != model_input.provenance.size_bytes
        ):
            raise SigLIP2PersistenceError(
                "result_binding_mismatch",
                "The result does not match the freshly verified input binding.",
            )
        if (
            result.policy.model_identity != result.binding.model_identity
            or result.policy.model_revision != result.binding.model_revision
            or result.policy.preprocessing_identity != result.binding.preprocessing_identity
        ):
            raise SigLIP2PersistenceError(
                "result_policy_mismatch",
                "The result policy does not match the freshly verified model binding.",
            )
        if len(result.embedding) != result.policy.embedding_dim * 4:
            raise SigLIP2PersistenceError(
                "invalid_embedding_blob",
                "The verified result has an unexpected float32 embedding length.",
            )
        if hashlib.sha256(result.embedding).hexdigest() != result.embedding_sha256:
            raise SigLIP2PersistenceError(
                "embedding_digest_mismatch",
                "The verified result embedding no longer matches its digest.",
            )
        if result.policy.normalization_policy == SIGLIP2_L2_NORMALIZATION_POLICY and not valid_l2_siglip2_embedding(result.embedding):
            raise SigLIP2PersistenceError("invalid_embedding_norm", "The normalized policy requires a finite unit vector.")

    def _assert_transaction_identity(
        self,
        conn: sqlite3.Connection,
        result: VerifiedSigLIP2WholeImageResult,
        model_input: VerifiedModelInput,
    ) -> None:
        row = conn.execute(
            """
            SELECT f.root_name, f.relative_path, ai.asset_id
            FROM files AS f
            LEFT JOIN asset_identities AS ai ON ai.file_id = f.file_id
            WHERE f.file_id = ?
            """,
            (result.binding.file_id,),
        ).fetchone()
        if row is None:
            raise SigLIP2PersistenceError("unknown_file_id", "The bound file_id no longer exists.")
        if str(row["asset_id"] or "") != result.binding.asset_id:
            raise SigLIP2PersistenceError("asset_identity_mismatch", "The bound asset UUID changed before persistence.")
        if (
            str(row["root_name"] or "") != model_input.location.database_root_name
            or str(row["relative_path"] or "") != model_input.location.stored_relative_path
        ):
            raise SigLIP2PersistenceError(
                "current_location_changed", "The authoritative database location changed before persistence."
            )

    def _existing_receipt(
        self, conn: sqlite3.Connection, result: VerifiedSigLIP2WholeImageResult
    ) -> sqlite3.Row | None:
        return conn.execute(
            f"""SELECT * FROM {SIGLIP2_CURRENT_RECEIPT_TABLE}
                WHERE file_id=? AND model_identity=? AND model_revision=? AND preprocessing_identity=?
                  AND processor_config_identity=?""",
            (
                result.binding.file_id,
                result.policy.model_identity,
                result.policy.model_revision,
                result.policy.preprocessing_identity,
                result.policy.processor_config_identity,
            ),
        ).fetchone()

    def _classify_existing_receipt(
        self, existing: sqlite3.Row, result: VerifiedSigLIP2WholeImageResult
    ) -> SigLIP2PersistenceResult:
        if str(existing["content_sha256"]) != result.provenance.content_sha256:
            return SigLIP2PersistenceResult(
                "stale_existing_requires_explicit_recompute", result.binding.file_id, False, False
            )
        if (
            str(existing["asset_id"]) == result.binding.asset_id
            and int(existing["byte_count"]) == result.provenance.size_bytes
            and existing["normalization_policy"] == result.policy.normalization_policy
            and existing["output_encoding"] == result.policy.output_encoding
            and existing["embedding_dim"] == result.policy.embedding_dim
            and str(existing["embedding_sha256"]) == result.embedding_sha256
            and bytes(existing["embedding"]) == result.embedding
        ):
            return SigLIP2PersistenceResult("already_current", result.binding.file_id, False, False)
        return SigLIP2PersistenceResult("conflicting_current_result", result.binding.file_id, False, False)

    def _insert_receipt(self, conn: sqlite3.Connection, result: VerifiedSigLIP2WholeImageResult) -> None:
        placeholders = ", ".join("?" for _ in _RECEIPT_COLUMNS)
        conn.execute(
            f"INSERT INTO {SIGLIP2_CURRENT_RECEIPT_TABLE} ({', '.join(_RECEIPT_COLUMNS)}) VALUES ({placeholders})",
            (
                result.binding.file_id,
                result.binding.asset_id,
                result.provenance.content_sha256,
                result.provenance.size_bytes,
                result.policy.model_identity,
                result.policy.model_revision,
                result.policy.preprocessing_identity,
                result.policy.processor_config_identity,
                result.policy.output_encoding,
                result.policy.normalization_policy,
                result.policy.embedding_dim,
                result.embedding,
                result.embedding_sha256,
                result.binding.job_id,
                result.processed_at,
            ),
        )

    def _assert_postcondition(self, conn: sqlite3.Connection, result: VerifiedSigLIP2WholeImageResult) -> None:
        row = self._existing_receipt(conn, result)
        if row is None or str(row["embedding_sha256"]) != result.embedding_sha256:
            raise SigLIP2PersistenceError("receipt_postcondition_failed", "Inserted receipt did not verify.")


def persist_verified_siglip2_whole_image_result(
    result: VerifiedSigLIP2WholeImageResult,
    adapter: CurrentModelInputAdapter,
    writer: SigLIP2ResultWriter,
    *,
    confirmation_phrase: str | None = None,
) -> SigLIP2PersistenceResult:
    """Convenience function with no path or raw SQLite connection surface."""

    return writer.persist(result, adapter, confirmation_phrase=confirmation_phrase)


__all__ = [
    "SIGLIP2_CURRENT_RECEIPT_TABLE",
    "SIGLIP2_PRODUCTION_CONFIRMATION",
    "SigLIP2PersistenceError",
    "SigLIP2PersistenceResult",
    "SigLIP2ResultWriter",
    "inspect_siglip2_current_receipt_schema",
    "install_siglip2_current_receipt_schema",
    "persist_verified_siglip2_whole_image_result",
    "siglip2_current_receipt_schema_fingerprint",
]
