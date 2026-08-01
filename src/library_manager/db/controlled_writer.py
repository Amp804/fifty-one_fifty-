from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import stat
from time import perf_counter
from typing import Any, Callable, Sequence

from library_manager.asset_identity import (
    FILES_REGISTRATION_INSERT_COLUMNS,
    _insert_asset_identity_prevalidated,
    new_asset_id,
    require_asset_identity_write_ready,
)
from library_manager.image_io.formats import is_image_extension
from library_manager.path_identity import (
    PathIdentityError,
    canonical_absolute_path_key,
    canonicalize_relative_path,
    join_root_relative,
    path_is_equal_or_beneath,
)


WRITE_RECHECK_BATCH_SIZE = 300
SQLITE_MAX_INTEGER = 9_223_372_036_854_775_807

FILE_INSERT_COLUMNS = list(FILES_REGISTRATION_INSERT_COLUMNS)

FILE_REQUIRED_DEFAULTS = {
    "missing": "0",
    "needs_metadata": "1",
    "needs_face_embedding": "0",
    "needs_image_embedding": "0",
    "needs_tag_normalization": "1",
}


@dataclass(frozen=True)
class ControlledWriteResult:
    inserted_file_ids: list[int]
    inserted_rows: list[dict[str, Any]]
    inserted_count: int
    skipped_existing_count: int
    skipped_existing_rows: list[dict[str, Any]]
    conflict_count: int
    conflict_rows: list[dict[str, Any]]
    lookup_queries: int
    insert_queries: int
    transaction_ms: float
    inserted_asset_ids: list[str]
    identity_rows: list[dict[str, Any]]


HASH_INSERT_COLUMNS = [
    "file_id",
    "hash_algorithm",
    "content_hash",
    "size_bytes",
    "source_mtime_ns",
    "processed_at",
    "status",
    "error",
]


@dataclass(frozen=True)
class ControlledHashWriteResult:
    inserted_file_ids: list[int]
    inserted_hash_ids: list[int]
    inserted_rows: list[dict[str, Any]]
    inserted_count: int
    already_present_count: int
    conflict_count: int
    conflict_rows: list[dict[str, Any]]
    lookup_queries: int
    insert_queries: int
    lookup_ms: float
    insert_ms: float
    transaction_ms: float


class ControlledSQLiteWriter:
    def __init__(
        self,
        db_path: str | Path,
        *,
        asset_id_factory: Callable[[], str] = new_asset_id,
    ):
        self.db_path = Path(db_path)
        self.asset_id_factory = asset_id_factory

    def apply_new_files(self, root_name: str, rows: Sequence[dict[str, Any]]) -> ControlledWriteResult:
        if not rows:
            return ControlledWriteResult([], [], 0, 0, [], 0, [], 0, 0, 0.0, [], [])

        start = perf_counter()
        lookup_queries = 0
        insert_queries = 0
        inserted_file_ids: list[int] = []
        inserted_asset_ids: list[str] = []
        identity_rows: list[dict[str, Any]] = []
        inserted_rows: list[dict[str, Any]] = []
        skipped_existing_rows: list[dict[str, Any]] = []
        conflict_rows: list[dict[str, Any]] = []

        with closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                require_asset_identity_write_ready(conn)
                existing_by_path, path_lookup_queries = self._lookup_existing_paths(conn, [str(row["path"]) for row in rows])
                existing_by_relative, relative_lookup_queries = self._lookup_existing_relative_paths(
                    conn,
                    root_name,
                    [str(row.get("relative_path") or "") for row in rows],
                )
                lookup_queries += path_lookup_queries + relative_lookup_queries

                planned_inserts: list[dict[str, Any]] = []
                for row in rows:
                    classification = self._classify_row(
                        root_name,
                        row,
                        existing_by_path=existing_by_path,
                        existing_by_relative=existing_by_relative,
                    )
                    if classification["status"] == "conflict":
                        conflict_rows.append(classification["row"])
                        continue
                    if classification["status"] == "skip_existing":
                        skipped_existing_rows.append(classification["row"])
                        continue
                    planned_inserts.append(classification["row"])

                if conflict_rows:
                    conn.rollback()
                    transaction_ms = round((perf_counter() - start) * 1000.0, 3)
                    return ControlledWriteResult(
                        inserted_file_ids=[],
                        inserted_rows=[],
                        inserted_count=0,
                        skipped_existing_count=len(skipped_existing_rows),
                        skipped_existing_rows=skipped_existing_rows,
                        conflict_count=len(conflict_rows),
                        conflict_rows=conflict_rows,
                        lookup_queries=lookup_queries,
                        insert_queries=0,
                        transaction_ms=transaction_ms,
                        inserted_asset_ids=[],
                        identity_rows=[],
                    )

                next_file_id = (
                    self._next_file_id(
                        conn,
                        requested_count=len(planned_inserts),
                    )
                    if planned_inserts
                    else 0
                )
                for row in planned_inserts:
                    file_id = next_file_id
                    next_file_id += 1
                    cursor = conn.execute(
                        self._insert_sql(),
                        (file_id, *self._registration_row_values(row)),
                    )
                    insert_queries += 1
                    if (
                        cursor.lastrowid is None
                        or int(cursor.lastrowid) != file_id
                    ):
                        raise RuntimeError(
                            "files insert did not preserve the reserved file_id"
                        )
                    asset_id = _insert_asset_identity_prevalidated(
                        conn,
                        file_id,
                        asset_id_factory=self.asset_id_factory,
                    )
                    insert_queries += 1
                    inserted_file_ids.append(file_id)
                    inserted_asset_ids.append(asset_id)
                    identity_rows.append({"file_id": file_id, "asset_id": asset_id})
                    inserted_row = dict(row)
                    inserted_row["file_id"] = file_id
                    inserted_row["asset_id"] = asset_id
                    inserted_rows.append(inserted_row)

                conn.commit()
            except Exception:
                conn.rollback()
                raise

        transaction_ms = round((perf_counter() - start) * 1000.0, 3)
        return ControlledWriteResult(
            inserted_file_ids=inserted_file_ids,
            inserted_rows=inserted_rows,
            inserted_count=len(inserted_file_ids),
            skipped_existing_count=len(skipped_existing_rows),
            skipped_existing_rows=skipped_existing_rows,
            conflict_count=0,
            conflict_rows=[],
            lookup_queries=lookup_queries,
            insert_queries=insert_queries,
            transaction_ms=transaction_ms,
            inserted_asset_ids=inserted_asset_ids,
            identity_rows=identity_rows,
        )

    def _connect(self) -> sqlite3.Connection:
        if not self.db_path.exists():
            raise FileNotFoundError(f"SQLite database not found: {self.db_path}")
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _lookup_existing_paths(
        self,
        conn: sqlite3.Connection,
        paths: Sequence[str],
    ) -> tuple[dict[str, list[dict[str, Any]]], int]:
        by_key: dict[str, list[dict[str, Any]]] = {}
        query_count = 0
        unique_paths = list(dict.fromkeys(_normalize_identity_key(path) for path in paths if str(path)))
        for start in range(0, len(unique_paths), WRITE_RECHECK_BATCH_SIZE):
            batch = unique_paths[start : start + WRITE_RECHECK_BATCH_SIZE]
            if not batch:
                continue
            exact_paths = []
            lower_paths = []
            for key in batch:
                exact_paths.extend(_identity_query_variants(key))
                lower_paths.extend(variant.casefold() for variant in _identity_query_variants(key))
            exact_placeholders = ",".join("?" for _ in exact_paths)
            lower_placeholders = ",".join("?" for _ in lower_paths)
            rows = conn.execute(
                f"""
                SELECT
                    f.file_id,
                    ai.asset_id,
                    f.path,
                    f.root_name,
                    f.relative_path,
                    f.parent_folder,
                    f.top_folder,
                    f.filename,
                    f.size_bytes,
                    f.mtime_ns
                FROM files AS f
                LEFT JOIN asset_identities AS ai ON ai.file_id = f.file_id
                WHERE f.path COLLATE BINARY IN ({exact_placeholders})
                   OR lower(f.path) COLLATE BINARY IN ({lower_placeholders})
                ORDER BY f.file_id
                """,
                (*exact_paths, *lower_paths),
            ).fetchall()
            query_count += 1
            for row in rows:
                payload = dict(row)
                by_key.setdefault(_normalize_identity_key(payload.get("path")), []).append(payload)
        return by_key, query_count

    def _lookup_existing_relative_paths(
        self,
        conn: sqlite3.Connection,
        root_name: str,
        relative_paths: Sequence[str],
    ) -> tuple[dict[str, list[dict[str, Any]]], int]:
        by_key: dict[str, list[dict[str, Any]]] = {}
        query_count = 0
        unique_paths = list(dict.fromkeys(_normalize_identity_key(path) for path in relative_paths if str(path)))
        for start in range(0, len(unique_paths), WRITE_RECHECK_BATCH_SIZE):
            batch = unique_paths[start : start + WRITE_RECHECK_BATCH_SIZE]
            if not batch:
                continue
            exact_paths = []
            lower_paths = []
            for key in batch:
                exact_paths.extend(_identity_query_variants(key))
                lower_paths.extend(variant.casefold() for variant in _identity_query_variants(key))
            exact_placeholders = ",".join("?" for _ in exact_paths)
            lower_placeholders = ",".join("?" for _ in lower_paths)
            rows = conn.execute(
                f"""
                SELECT
                    f.file_id,
                    ai.asset_id,
                    f.path,
                    f.root_name,
                    f.relative_path,
                    f.parent_folder,
                    f.top_folder,
                    f.filename,
                    f.size_bytes,
                    f.mtime_ns
                FROM files AS f
                LEFT JOIN asset_identities AS ai ON ai.file_id = f.file_id
                WHERE f.root_name COLLATE BINARY = ?
                  AND (
                      f.relative_path COLLATE BINARY IN ({exact_placeholders})
                      OR lower(f.relative_path) COLLATE BINARY
                         IN ({lower_placeholders})
                  )
                ORDER BY f.file_id
                """,
                (root_name, *exact_paths, *lower_paths),
            ).fetchall()
            query_count += 1
            for row in rows:
                payload = dict(row)
                by_key.setdefault(_normalize_identity_key(payload.get("relative_path")), []).append(payload)
        return by_key, query_count

    def _classify_row(
        self,
        root_name: str,
        row: dict[str, Any],
        *,
        existing_by_path: dict[str, list[dict[str, Any]]],
        existing_by_relative: dict[str, list[dict[str, Any]]],
    ) -> dict[str, Any]:
        path_key = _normalize_identity_key(row.get("path"))
        relative_key = _normalize_identity_key(row.get("relative_path"))
        path_matches = existing_by_path.get(path_key, [])
        relative_matches = existing_by_relative.get(relative_key, [])
        payload = dict(row)

        if len(path_matches) > 1 or len(relative_matches) > 1:
            payload["conflict_reason"] = "More than one existing file row matched the same identity evidence."
            return {"status": "conflict", "row": payload}

        if path_matches:
            existing = path_matches[0]
            if str(existing.get("root_name") or "") != root_name:
                payload["conflict_reason"] = "The absolute path is already registered under another root."
                payload["existing_row"] = existing
                return {"status": "conflict", "row": payload}
            if _normalize_identity_key(existing.get("relative_path")) != relative_key:
                payload["conflict_reason"] = "The same absolute path is already registered with a different root-relative path."
                payload["existing_row"] = existing
                return {"status": "conflict", "row": payload}
            payload["existing_row"] = existing
            payload["file_id"] = existing.get("file_id")
            payload["asset_id"] = existing.get("asset_id")
            return {"status": "skip_existing", "row": payload}

        if relative_matches:
            existing = relative_matches[0]
            if _normalize_identity_key(existing.get("path")) != path_key:
                payload["conflict_reason"] = "The same root-relative path is already registered at a different absolute path."
                payload["existing_row"] = existing
                return {"status": "conflict", "row": payload}
            payload["existing_row"] = existing
            payload["file_id"] = existing.get("file_id")
            payload["asset_id"] = existing.get("asset_id")
            return {"status": "skip_existing", "row": payload}

        return {"status": "insert", "row": payload}

    def _insert_sql(self) -> str:
        placeholders = ",".join("?" for _ in ("file_id", *FILE_INSERT_COLUMNS))
        columns = ", ".join(("file_id", *FILE_INSERT_COLUMNS))
        return f"INSERT INTO files ({columns}) VALUES ({placeholders})"

    def _registration_row_values(self, row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row.get(column) for column in FILE_INSERT_COLUMNS)

    def _next_file_id(
        self,
        conn: sqlite3.Connection,
        *,
        requested_count: int,
    ) -> int:
        row = conn.execute(
            """
            SELECT MAX(candidate_id)
            FROM (
                SELECT file_id AS candidate_id
                FROM main.files
                UNION ALL
                SELECT retired_file_id AS candidate_id
                FROM main.asset_identity_retirements
            )
            """
        ).fetchone()
        maximum = int(row[0]) if row and row[0] is not None else 0
        sequence_table_exists = (
            conn.execute(
                """
                SELECT 1
                FROM main.sqlite_schema
                WHERE type = 'table'
                  AND name = 'sqlite_sequence' COLLATE NOCASE
                LIMIT 1
                """
            ).fetchone()
            is not None
        )
        if sequence_table_exists:
            sequence_row = conn.execute(
                """
                SELECT MAX(seq)
                FROM main.sqlite_sequence
                WHERE name = 'files' COLLATE NOCASE
                """
            ).fetchone()
            if sequence_row and sequence_row[0] is not None:
                sequence_maximum = sequence_row[0]
                if type(sequence_maximum) is not int:
                    raise RuntimeError(
                        "main.sqlite_sequence contains a non-integer files high-water mark"
                    )
                maximum = max(maximum, sequence_maximum)
        count = max(0, int(requested_count))
        if maximum >= SQLITE_MAX_INTEGER or maximum + count > SQLITE_MAX_INTEGER:
            raise OverflowError(
                "no permanent SQLite file_id values remain for registration"
            )
        return maximum + 1

    def _restore_path_key(self, value: str) -> str:
        return value.replace("/", "\\")

class ControlledExactHashWriter:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def apply_sha256_hashes(
        self,
        root_name: str,
        scope: str,
        root_real: Path,
        rows: Sequence[dict[str, Any]],
    ) -> ControlledHashWriteResult:
        if not rows:
            return ControlledHashWriteResult([], [], [], 0, 0, 0, [], 0, 0, 0.0, 0.0, 0.0)

        start = perf_counter()
        lookup_queries = 0
        insert_queries = 0
        inserted_file_ids: list[int] = []
        inserted_hash_ids: list[int] = []
        inserted_rows: list[dict[str, Any]] = []
        conflict_rows: list[dict[str, Any]] = []
        already_present_count = 0
        planned_inserts: list[dict[str, Any]] = []

        with closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                lookup_start = perf_counter()
                existing_files, file_lookup_queries = self._lookup_files_by_id(conn, [int(row["file_id"]) for row in rows])
                existing_hashes, hash_lookup_queries = self._lookup_existing_hashes_by_file_id(
                    conn,
                    [int(row["file_id"]) for row in rows],
                )
                lookup_queries += file_lookup_queries + hash_lookup_queries
                lookup_ms = round((perf_counter() - lookup_start) * 1000.0, 3)
                for row in rows:
                    payload = dict(row)
                    file_id = int(payload["file_id"])
                    existing_file = existing_files.get(file_id)
                    if not existing_file:
                        payload["reason"] = "The file disappeared before hash persistence could start."
                        conflict_rows.append(payload)
                        continue
                    if str(existing_file.get("root_name") or "") != root_name:
                        payload["reason"] = "The file is registered under a different root."
                        conflict_rows.append(payload)
                        continue
                    if not all(
                        str(payload.get(field) or "").strip()
                        for field in ("legacy_path", "hashed_path", "resolved_filesystem_root")
                    ):
                        payload["reason"] = "Current-location hash evidence is incomplete."
                        conflict_rows.append(payload)
                        continue
                    if self._normalize_path(existing_file.get("path")) != self._normalize_path(payload.get("legacy_path")):
                        payload["reason"] = "The stored legacy path changed between preview and transaction."
                        conflict_rows.append(payload)
                        continue
                    if not self._relative_path_in_scope(existing_file.get("relative_path"), scope):
                        payload["reason"] = "The file is outside the requested root-relative scope."
                        conflict_rows.append(payload)
                        continue
                    if not self._is_valid_current_file(existing_file):
                        payload["reason"] = "The registered file row is not stable enough for exact hash persistence."
                        conflict_rows.append(payload)
                        continue
                    try:
                        current_path = self._authoritative_current_path(
                            Path(root_real),
                            existing_file,
                            payload,
                        )
                    except (OSError, RuntimeError, ValueError, PathIdentityError):
                        payload["reason"] = "Preview current-location evidence disagrees with the authoritative transaction location."
                        conflict_rows.append(payload)
                        continue
                    if not self._revalidate_current_file(
                        current_path,
                        existing_file,
                        payload,
                        root_real=Path(root_real),
                    ):
                        payload["reason"] = "The file changed or became unavailable during hash persistence recheck."
                        conflict_rows.append(payload)
                        continue
                    existing_hash = existing_hashes.get(file_id)
                    current_hash = str(payload.get("content_hash") or "").lower()
                    if existing_hash:
                        existing_content_hash = str(existing_hash.get("content_hash") or "").lower()
                        existing_status = str(existing_hash.get("status") or "").lower()
                        if self._is_acceptable_hash(existing_hash.get("hash_algorithm"), existing_content_hash, existing_status) and existing_content_hash == current_hash:
                            already_present_count += 1
                            continue
                        payload["existing_hash_row"] = existing_hash
                        payload["reason"] = "A SHA-256 row already occupies this file slot with different or invalid evidence."
                        conflict_rows.append(payload)
                        continue
                    if not self._is_valid_sha256(current_hash):
                        payload["reason"] = "The computed hash is not a valid SHA-256 value."
                        conflict_rows.append(payload)
                        continue
                    payload["status"] = "ok"
                    payload["processed_at"] = payload.get("processed_at") or datetime.now(timezone.utc).isoformat()
                    planned_inserts.append(payload)

                if conflict_rows:
                    conn.rollback()
                    return ControlledHashWriteResult(
                        inserted_file_ids=[],
                        inserted_hash_ids=[],
                        inserted_rows=[],
                        inserted_count=0,
                        already_present_count=already_present_count,
                        conflict_count=len(conflict_rows),
                        conflict_rows=conflict_rows,
                        lookup_queries=lookup_queries,
                        insert_queries=0,
                        lookup_ms=lookup_ms,
                        insert_ms=0.0,
                        transaction_ms=round((perf_counter() - start) * 1000.0, 3),
                    )

                insert_start = perf_counter()
                for row in planned_inserts:
                    cursor = conn.execute(self._insert_sql(), self._row_values(row))
                    insert_queries += 1
                    if cursor.lastrowid is not None:
                        inserted_hash_ids.append(int(cursor.lastrowid))
                    inserted_file_ids.append(int(row["file_id"]))
                    inserted_row = dict(row)
                    inserted_row["inserted_hash_id"] = int(cursor.lastrowid) if cursor.lastrowid is not None else None
                    inserted_row["inserted_file_id"] = int(row["file_id"])
                    inserted_rows.append(inserted_row)
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        transaction_ms = round((perf_counter() - start) * 1000.0, 3)
        return ControlledHashWriteResult(
            inserted_file_ids=inserted_file_ids,
            inserted_hash_ids=inserted_hash_ids,
            inserted_rows=inserted_rows,
            inserted_count=len(inserted_hash_ids),
            already_present_count=already_present_count,
            conflict_count=0,
            conflict_rows=[],
            lookup_queries=lookup_queries,
            insert_queries=insert_queries,
            lookup_ms=lookup_ms,
            insert_ms=round((perf_counter() - insert_start) * 1000.0, 3) if planned_inserts else 0.0,
            transaction_ms=transaction_ms,
        )

    def _connect(self) -> sqlite3.Connection:
        if not self.db_path.exists():
            raise FileNotFoundError(f"SQLite database not found: {self.db_path}")
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _lookup_files_by_id(self, conn: sqlite3.Connection, file_ids: Sequence[int]) -> tuple[dict[int, dict[str, Any]], int]:
        result: dict[int, dict[str, Any]] = {}
        query_count = 0
        unique_ids = list(dict.fromkeys(int(file_id) for file_id in file_ids))
        for start in range(0, len(unique_ids), WRITE_RECHECK_BATCH_SIZE):
            batch = unique_ids[start : start + WRITE_RECHECK_BATCH_SIZE]
            if not batch:
                continue
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"""
                SELECT file_id, root_name, relative_path, path, filename, extension, size_bytes, mtime_ns, missing, read_error
                FROM files
                WHERE file_id IN ({placeholders})
                ORDER BY file_id
                """,
                tuple(batch),
            ).fetchall()
            query_count += 1
            for row in rows:
                result[int(row["file_id"])] = dict(row)
        return result, query_count

    def _lookup_existing_hashes_by_file_id(
        self,
        conn: sqlite3.Connection,
        file_ids: Sequence[int],
    ) -> tuple[dict[int, dict[str, Any]], int]:
        result: dict[int, dict[str, Any]] = {}
        query_count = 0
        unique_ids = list(dict.fromkeys(int(file_id) for file_id in file_ids))
        for start in range(0, len(unique_ids), WRITE_RECHECK_BATCH_SIZE):
            batch = unique_ids[start : start + WRITE_RECHECK_BATCH_SIZE]
            if not batch:
                continue
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"""
                SELECT hash_id, file_id, hash_algorithm, content_hash, size_bytes, source_mtime_ns, processed_at, status, error
                FROM asset_hashes
                WHERE file_id IN ({placeholders})
                  AND hash_algorithm = 'sha256'
                ORDER BY file_id, hash_id
                """,
                tuple(batch),
            ).fetchall()
            query_count += 1
            for row in rows:
                result[int(row["file_id"])] = dict(row)
        return result, query_count

    def _normalize_path(self, value: Any) -> str:
        return str(value or "").replace("/", "\\").casefold()

    def _insert_sql(self) -> str:
        placeholders = ",".join("?" for _ in HASH_INSERT_COLUMNS)
        columns = ", ".join(HASH_INSERT_COLUMNS)
        return f"INSERT INTO asset_hashes ({columns}) VALUES ({placeholders})"

    def _row_values(self, row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row.get(column) for column in HASH_INSERT_COLUMNS)

    def _relative_path_in_scope(self, relative_path: Any, scope: str) -> bool:
        path = str(relative_path or "").replace("/", "\\").casefold()
        scope_key = str(scope or "").replace("/", "\\").casefold()
        if not scope_key:
            return True
        return path == scope_key or path.startswith(scope_key.rstrip("\\") + "\\")

    def _is_valid_current_file(self, row: dict[str, Any]) -> bool:
        if row.get("missing"):
            return False
        if row.get("read_error") not in (None, ""):
            return False
        if not is_image_extension(str(row.get("extension") or "")):
            return False
        return True

    def _authoritative_current_path(
        self,
        root_real: Path,
        row: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> Path:
        if not root_real.is_absolute():
            raise ValueError("The authoritative root must be absolute.")
        stored_relative = canonicalize_relative_path(row.get("relative_path"))
        preview_relative = canonicalize_relative_path(snapshot.get("hashed_relative_path"))
        if stored_relative.identity_key != preview_relative.identity_key:
            raise ValueError("The preview relative path changed before the transaction.")

        expected_path = join_root_relative(root_real, stored_relative.canonical_path)
        if not path_is_equal_or_beneath(expected_path, root_real):
            raise ValueError("The transaction-derived path escapes the authoritative root.")

        preview_root = Path(str(snapshot.get("resolved_filesystem_root") or ""))
        preview_path = Path(str(snapshot.get("hashed_path") or ""))
        if canonical_absolute_path_key(preview_root) != canonical_absolute_path_key(root_real):
            raise ValueError("The preview root is not the authoritative root.")
        if canonical_absolute_path_key(preview_path) != canonical_absolute_path_key(expected_path):
            raise ValueError("The preview path is not the transaction-derived path.")
        return expected_path

    def _revalidate_current_file(
        self,
        path: Path,
        row: dict[str, Any],
        snapshot: dict[str, Any],
        *,
        root_real: Path | None = None,
    ) -> bool:
        try:
            if root_real is None or not root_real.is_absolute():
                return False
            root_before = os.lstat(root_real)
            if _is_reparse_stat(root_before) or not stat.S_ISDIR(root_before.st_mode):
                return False
            resolved_root = root_real.resolve(strict=True)
            if canonical_absolute_path_key(resolved_root) != canonical_absolute_path_key(root_real):
                return False
            if not path_is_equal_or_beneath(path, root_real):
                return False
            relative_parts = path.relative_to(root_real).parts
            current = root_real
            file_before = root_before
            for index, part in enumerate(relative_parts):
                current = current / part
                file_before = os.lstat(current)
                if _is_reparse_stat(file_before):
                    return False
                if index < len(relative_parts) - 1 and not stat.S_ISDIR(file_before.st_mode):
                    return False
            if not stat.S_ISREG(file_before.st_mode):
                return False
            resolved_path = path.resolve(strict=True)
            if not path_is_equal_or_beneath(resolved_path, root_real):
                return False
            if canonical_absolute_path_key(resolved_path) != canonical_absolute_path_key(path):
                return False
            root_after = os.lstat(root_real)
            current_stat = os.lstat(path)
            if _is_reparse_stat(root_after) or not _same_stat(root_before, root_after):
                return False
            if _is_reparse_stat(current_stat) or not _same_stat(file_before, current_stat):
                return False
        except (OSError, RuntimeError, ValueError, PathIdentityError):
            return False
        expected_size = snapshot.get("hashed_size_bytes", row.get("size_bytes"))
        expected_mtime = snapshot.get("hashed_mtime_ns", row.get("mtime_ns"))
        if int(current_stat.st_size) != int(expected_size) or int(current_stat.st_mtime_ns) != int(expected_mtime):
            return False
        return int(current_stat.st_size) == int(row.get("size_bytes") or 0) and int(current_stat.st_mtime_ns) == int(row.get("mtime_ns") or 0)

    def _is_valid_sha256(self, content_hash: str) -> bool:
        return len(content_hash) == 64 and all(char in "0123456789abcdef" for char in content_hash.lower())

    def _is_acceptable_hash(self, algorithm: Any, content_hash: str, status: str) -> bool:
        return str(algorithm or "").lower() == "sha256" and self._is_valid_sha256(content_hash) and status in {"ok", "ready", "verified"}


def _normalize_identity_key(value: Any) -> str:
    return str(value or "").replace("/", "\\").casefold()


def _identity_query_variants(value: str) -> list[str]:
    text = str(value or "")
    variants = [
        text,
        text.replace("\\", "/"),
        text.replace("/", "\\"),
    ]
    variants.extend(variant.casefold() for variant in list(variants))
    return list(dict.fromkeys(variants))


def _is_reparse_stat(details: os.stat_result) -> bool:
    if stat.S_ISLNK(details.st_mode):
        return True
    attributes = int(getattr(details, "st_file_attributes", 0) or 0)
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400) or 0x400)
    return bool(attributes & reparse_flag)


def _same_stat(first: os.stat_result, second: os.stat_result) -> bool:
    return (
        int(first.st_dev),
        int(first.st_ino),
        int(first.st_mode),
        int(first.st_size),
        int(first.st_mtime_ns),
    ) == (
        int(second.st_dev),
        int(second.st_ino),
        int(second.st_mode),
        int(second.st_size),
        int(second.st_mtime_ns),
    )
