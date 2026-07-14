from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from time import perf_counter
from typing import Any, Sequence


WRITE_RECHECK_BATCH_SIZE = 300

FILE_INSERT_COLUMNS = [
    "path",
    "root_name",
    "role",
    "priority",
    "phase",
    "relative_path",
    "parent_folder",
    "top_folder",
    "filename",
    "stem",
    "extension",
    "size_bytes",
    "mtime_ns",
    "width",
    "height",
    "image_pixels",
    "ig_timestamp_ms",
    "first_seen",
    "last_seen",
    "last_changed",
    "missing",
    "needs_metadata",
    "needs_face_embedding",
    "needs_image_embedding",
    "needs_tag_normalization",
    "read_error",
    "face_status",
    "face_count",
    "primary_face_score",
    "primary_face_area_ratio",
    "primary_face_center_score",
    "extra_face_count",
    "face_processed_at",
]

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


class ControlledSQLiteWriter:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def apply_new_files(self, root_name: str, rows: Sequence[dict[str, Any]]) -> ControlledWriteResult:
        if not rows:
            return ControlledWriteResult([], [], 0, 0, [], 0, [], 0, 0, 0.0)

        start = perf_counter()
        lookup_queries = 0
        insert_queries = 0
        inserted_file_ids: list[int] = []
        inserted_rows: list[dict[str, Any]] = []
        skipped_existing_rows: list[dict[str, Any]] = []
        conflict_rows: list[dict[str, Any]] = []

        with closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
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
                    )

                for row in planned_inserts:
                    cursor = conn.execute(self._insert_sql(), self._registration_row_values(row))
                    insert_queries += 1
                    if cursor.lastrowid is not None:
                        inserted_file_ids.append(int(cursor.lastrowid))
                    inserted_rows.append(dict(row))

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
                SELECT file_id, path, root_name, relative_path, parent_folder, top_folder, filename, size_bytes, mtime_ns
                FROM files
                WHERE path IN ({exact_placeholders})
                   OR lower(path) IN ({lower_placeholders})
                ORDER BY file_id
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
                SELECT file_id, path, root_name, relative_path, parent_folder, top_folder, filename, size_bytes, mtime_ns
                FROM files
                WHERE root_name = ?
                  AND (relative_path IN ({exact_placeholders}) OR lower(relative_path) IN ({lower_placeholders}))
                ORDER BY file_id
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
            return {"status": "skip_existing", "row": payload}

        if relative_matches:
            existing = relative_matches[0]
            if _normalize_identity_key(existing.get("path")) != path_key:
                payload["conflict_reason"] = "The same root-relative path is already registered at a different absolute path."
                payload["existing_row"] = existing
                return {"status": "conflict", "row": payload}
            payload["existing_row"] = existing
            return {"status": "skip_existing", "row": payload}

        return {"status": "insert", "row": payload}

    def _insert_sql(self) -> str:
        placeholders = ",".join("?" for _ in FILE_INSERT_COLUMNS)
        columns = ", ".join(FILE_INSERT_COLUMNS)
        return f"INSERT INTO files ({columns}) VALUES ({placeholders})"

    def _registration_row_values(self, row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row.get(column) for column in FILE_INSERT_COLUMNS)

    def _restore_path_key(self, value: str) -> str:
        return value.replace("/", "\\")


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
