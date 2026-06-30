from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from library_manager.db.readonly import ReadOnlySQLite


def build_ig_folder_profile(db: ReadOnlySQLite, folder: str, root_name: str = "ig") -> dict[str, Any]:
    """Build a derived, non-authoritative IG folder profile."""

    if db.table_exists("files"):
        counts = db.fetch_one(
            """
            SELECT COUNT(*) AS file_count,
                   SUM(CASE WHEN face_status='face_found' THEN 1 ELSE 0 END) AS face_found_count,
                   SUM(CASE WHEN face_status='read_error' THEN 1 ELSE 0 END) AS face_read_error_count,
                   SUM(CASE WHEN read_error IS NOT NULL THEN 1 ELSE 0 END) AS inventory_read_error_count,
                   MIN(ig_timestamp_ms) AS min_ig_timestamp_ms,
                   MAX(ig_timestamp_ms) AS max_ig_timestamp_ms
            FROM files
            WHERE root_name = ? AND parent_folder = ? AND missing = 0
            """,
            (root_name, folder),
        ) or {}
    else:
        counts = {}

    identity = None
    aliases = []
    if db.table_exists("identities"):
        identity = db.fetch_one(
            """
            SELECT identity_id, canonical_label, home_root, home_folder, status, source_face_count
            FROM identities
            WHERE home_root = ? AND home_folder = ?
            """,
            (root_name, folder),
        )
        if identity and db.table_exists("identity_aliases"):
            aliases = db.fetch_all(
                """
                SELECT alias_text, alias_type, source_root, source_path, confidence
                FROM identity_aliases
                WHERE identity_id = ?
                ORDER BY alias_type, alias_text
                """,
                (identity["identity_id"],),
            )

    tags = []
    if db.table_exists("image_tags") and db.table_exists("files"):
        tags = db.fetch_all(
            """
            SELECT it.tag_norm, it.tag_type, it.source, COUNT(*) AS file_count
            FROM image_tags it
            JOIN files f ON f.file_id = it.file_id
            WHERE f.root_name = ? AND f.parent_folder = ?
            GROUP BY it.tag_norm, it.tag_type, it.source
            ORDER BY file_count DESC, it.tag_norm
            LIMIT 50
            """,
            (root_name, folder),
        )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "authoritative": False,
        "root_name": root_name,
        "folder": folder,
        "candidate_primary_person": identity,
        "aliases": aliases,
        "counts": counts,
        "tag_summary": tags,
        "notes": [
            "Derived export/profile only; SQLite remains authoritative.",
            "Folder evidence is provisional and must not be treated as confirmed identity.",
        ],
    }

