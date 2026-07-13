from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from time import perf_counter
from typing import Any, Sequence


WRITE_RECHECK_BATCH_SIZE = 400


@dataclass(frozen=True)
class ControlledWriteResult:
    inserted_file_ids: list[int]
    inserted_rows: list[dict[str, Any]]
    inserted_count: int
    skipped_existing_count: int
    skipped_existing_rows: list[dict[str, Any]]
    lookup_queries: int
    insert_queries: int
    transaction_ms: float


class ControlledSQLiteWriter:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def apply_new_files(self, root_name: str, rows: Sequence[dict[str, Any]]) -> ControlledWriteResult:
        if not rows:
            return ControlledWriteResult([], [], 0, 0, [], 0, 0, 0.0)

        start = perf_counter()
        lookup_queries = 0
        insert_queries = 0
        inserted_file_ids: list[int] = []
        inserted_rows: list[dict[str, Any]] = []
        skipped_existing = 0
        skipped_existing_rows: list[dict[str, Any]] = []

        with closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing_paths = self._lookup_existing_paths(conn, root_name, [str(row["path"]) for row in rows])
                lookup_queries += existing_paths["query_count"]
                existing_paths_map = existing_paths["by_path"]
                insert_sql = (
                    "INSERT INTO files ("
                    "path, root_name, role, priority, phase, relative_path, parent_folder, top_folder, filename, stem, "
                    "extension, size_bytes, mtime_ns, width, height, image_pixels, ig_timestamp_ms, first_seen, last_seen, "
                    "last_changed, missing, needs_metadata, needs_face_embedding, needs_image_embedding, "
                    "needs_tag_normalization, read_error, face_status, face_count, primary_face_score, "
                    "primary_face_area_ratio, primary_face_center_score, extra_face_count, face_processed_at"
                    ") VALUES ("
                    + ",".join("?" for _ in range(33))
                    + ")"
                )
                for row in rows:
                    absolute_path = str(row["path"])
                    existing = existing_paths_map.get(absolute_path)
                    if existing:
                        skipped_existing += 1
                        skipped_existing_rows.extend(existing)
                        continue
                    cursor = conn.execute(insert_sql, _registration_row_values(row))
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
            skipped_existing_count=skipped_existing,
            skipped_existing_rows=skipped_existing_rows,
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
        root_name: str,
        paths: Sequence[str],
    ) -> dict[str, Any]:
        by_path: dict[str, list[dict[str, Any]]] = {str(path): [] for path in paths}
        query_count = 0
        unique_paths = list(dict.fromkeys(str(path) for path in paths if str(path)))
        for start in range(0, len(unique_paths), WRITE_RECHECK_BATCH_SIZE):
            batch = unique_paths[start : start + WRITE_RECHECK_BATCH_SIZE]
            if not batch:
                continue
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"""
                SELECT file_id, path, root_name, relative_path, parent_folder, filename, size_bytes, mtime_ns, missing
                FROM files
                WHERE root_name = ?
                  AND path IN ({placeholders})
                ORDER BY file_id
                """,
                (root_name, *batch),
            ).fetchall()
            query_count += 1
            for row in rows:
                payload = dict(row)
                by_path.setdefault(str(payload.get("path") or ""), []).append(payload)
        return {"by_path": by_path, "query_count": query_count}


def _registration_row_values(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row.get("path"),
        row.get("root_name"),
        row.get("role"),
        row.get("priority"),
        row.get("phase"),
        row.get("relative_path"),
        row.get("parent_folder"),
        row.get("top_folder"),
        row.get("filename"),
        row.get("stem"),
        row.get("extension"),
        row.get("size_bytes"),
        row.get("mtime_ns"),
        row.get("width"),
        row.get("height"),
        row.get("image_pixels"),
        row.get("ig_timestamp_ms"),
        row.get("first_seen"),
        row.get("last_seen"),
        row.get("last_changed"),
        row.get("missing"),
        row.get("needs_metadata"),
        row.get("needs_face_embedding"),
        row.get("needs_image_embedding"),
        row.get("needs_tag_normalization"),
        row.get("read_error"),
        row.get("face_status"),
        row.get("face_count"),
        row.get("primary_face_score"),
        row.get("primary_face_area_ratio"),
        row.get("primary_face_center_score"),
        row.get("extra_face_count"),
        row.get("face_processed_at"),
    )
