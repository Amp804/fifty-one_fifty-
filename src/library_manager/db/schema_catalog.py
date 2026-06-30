from __future__ import annotations

from typing import Any

from .readonly import ReadOnlySQLite


def schema_summary(db: ReadOnlySQLite) -> dict[str, Any]:
    rows = db.fetch_all(
        """
        SELECT type, name, tbl_name, sql
        FROM sqlite_schema
        WHERE name NOT LIKE 'sqlite_%'
        ORDER BY type, name
        """
    )
    counts: dict[str, int] = {}
    objects = []
    for row in rows:
        kind = str(row["type"])
        counts[kind] = counts.get(kind, 0) + 1
        sql = row.get("sql") or ""
        objects.append(
            {
                "type": kind,
                "name": row["name"],
                "table_name": row["tbl_name"],
                "sql_preview": " ".join(str(sql).split())[:400],
            }
        )
    return {"counts": counts, "objects": objects}


def describe_object(db: ReadOnlySQLite, name: str) -> dict[str, Any]:
    row = db.fetch_one(
        """
        SELECT type, name, tbl_name, sql
        FROM sqlite_schema
        WHERE name = ? AND name NOT LIKE 'sqlite_%'
        """,
        (name,),
    )
    if row is None:
        return {"name": name, "exists": False}
    columns = db.fetch_all(f"PRAGMA table_info({quote_identifier(name)})")
    return {"exists": True, "object": row, "columns": columns}


def find_columns(db: ReadOnlySQLite, pattern: str) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    objects = db.fetch_all(
        "SELECT type, name FROM sqlite_schema WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'"
    )
    needle = pattern.lower()
    for obj in objects:
        name = str(obj["name"])
        for col in db.fetch_all(f"PRAGMA table_info({quote_identifier(name)})"):
            col_name = str(col["name"])
            if needle in col_name.lower():
                matches.append({"object_type": obj["type"], "object_name": name, "column": col})
    return matches


def quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'

