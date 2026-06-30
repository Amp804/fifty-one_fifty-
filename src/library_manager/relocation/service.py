from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import display_path


@dataclass(frozen=True)
class RelocationPreviewRequest:
    new_base_path: str
    destination_files: list[str] = field(default_factory=list)
    destination_collisions: list[str] = field(default_factory=list)
    max_samples: int = 25


class RelocationService:
    def __init__(self, db: ReadOnlySQLite):
        self.db = db

    def root_locations(self, root_id: str) -> dict[str, Any]:
        if self.db.table_exists("root_locations"):
            rows = self.db.fetch_all(
                """
                SELECT root_location_id, root_id, path, location_status, first_seen,
                       last_seen, notes
                FROM root_locations
                WHERE root_id = ?
                ORDER BY first_seen, root_location_id
                """,
                (root_id,),
            )
        else:
            rows = []
        if not rows:
            root = self._root_row(root_id)
            if root:
                rows = [
                    {
                        "root_location_id": None,
                        "root_id": root_id,
                        "path": root["path"],
                        "location_status": "current",
                        "first_seen": root.get("last_config_seen"),
                        "last_seen": root.get("last_config_seen"),
                        "notes": "Derived from current root table; no location history table exists.",
                    }
                ]
        return {
            "root_id": root_id,
            "locations": rows,
            "authoritative": False,
            "note": "Phase 2 read-only root-location view; production relocation is not implemented.",
        }

    def relocation_readiness(self, root_id: str) -> dict[str, Any]:
        root = self._root_row(root_id)
        if root is None:
            return {"root_id": root_id, "exists": False}
        counts = self._root_counts(root_id)
        stable_checks = self._stable_id_checks(root_id)
        return {
            "root_id": root_id,
            "exists": True,
            "current_path": root.get("path"),
            "file_counts": counts,
            "stable_id_checks": stable_checks,
            "ready_for_preview": True,
            "ready_for_apply": False,
            "notes": [
                "Preview can regenerate absolute paths from root + relative_path.",
                "Apply, rollback, production path updates, and filesystem moves are intentionally unavailable.",
            ],
        }

    def validate_destination(self, root_id: str, request: RelocationPreviewRequest) -> dict[str, Any]:
        preview = self.relocation_preview(root_id, request)
        return {
            "root_id": root_id,
            "new_base_path": request.new_base_path,
            "valid_for_preview": True,
            "valid_for_apply": False,
            "missing_destination_count": preview["missing_destination_count"],
            "collision_count": preview["collision_count"],
            "warnings": preview["warnings"],
        }

    def relocation_preview(self, root_id: str, request: RelocationPreviewRequest) -> dict[str, Any]:
        root = self._root_row(root_id)
        if root is None:
            return {"root_id": root_id, "exists": False, "warnings": ["Root not found"], "apply_enabled": False}
        rows = self._sample_locations(root_id, request.max_samples)
        destination_set = {item.replace("/", "\\").lower() for item in request.destination_files}
        collision_set = {item.replace("/", "\\").lower() for item in request.destination_collisions}
        samples = []
        missing = 0
        collisions = 0
        for row in rows:
            rel = str(row.get("relative_path") or "")
            new_absolute = str(PureWindowsPath(request.new_base_path) / rel)
            destination_key = rel.lower()
            destination_exists = destination_key in destination_set if destination_set else None
            collision = destination_key in collision_set
            if destination_exists is False:
                missing += 1
            if collision:
                collisions += 1
            samples.append(
                {
                    "file_id": row.get("file_id"),
                    "asset_id": row.get("asset_id"),
                    "old_absolute_path": row.get("absolute_path"),
                    "new_absolute_path": new_absolute,
                    "root_name": root_id,
                    "relative_path": rel,
                    "display_path": display_path(root_id, rel, new_absolute),
                    "destination_exists": destination_exists,
                    "destination_collision": collision,
                }
            )
        warnings = []
        if destination_set:
            warnings.append("Destination existence was evaluated from supplied preview inventory only.")
        if collisions:
            warnings.append("Destination collisions were found in the supplied preview inventory.")
        if missing:
            warnings.append("Some sampled destination files were marked missing.")
        return {
            "root_id": root_id,
            "exists": True,
            "operation_type": "relocation_preview",
            "apply_enabled": False,
            "old_base_path": root.get("path"),
            "new_base_path": request.new_base_path,
            "sample_count": len(samples),
            "missing_destination_count": missing,
            "collision_count": collisions,
            "samples": samples,
            "stable_id_checks": self._stable_id_checks(root_id),
            "regenerates_absolute_paths": True,
            "preserves_relative_paths": True,
            "warnings": warnings,
        }

    def _root_row(self, root_id: str) -> dict[str, Any] | None:
        if self.db.table_exists("roots"):
            return self.db.fetch_one("SELECT root_name AS root_id, path FROM roots WHERE root_name = ?", (root_id,))
        if self.db.table_exists("logical_roots"):
            return self.db.fetch_one("SELECT root_id, current_path AS path FROM logical_roots WHERE root_id = ?", (root_id,))
        return None

    def _root_counts(self, root_id: str) -> dict[str, int]:
        if self.db.table_exists("files"):
            row = self.db.fetch_one(
                """
                SELECT COUNT(*) AS file_count,
                       SUM(CASE WHEN missing=1 THEN 1 ELSE 0 END) AS missing_count
                FROM files
                WHERE root_name = ?
                """,
                (root_id,),
            )
            return {"file_count": int(row["file_count"] or 0), "missing_count": int(row["missing_count"] or 0)}
        if self.db.table_exists("asset_locations"):
            row = self.db.fetch_one(
                """
                SELECT COUNT(*) AS file_count,
                       SUM(CASE WHEN missing_status IS NOT NULL THEN 1 ELSE 0 END) AS missing_count
                FROM asset_locations
                WHERE root_id = ? AND is_current = 1
                """,
                (root_id,),
            )
            return {"file_count": int(row["file_count"] or 0), "missing_count": int(row["missing_count"] or 0)}
        return {"file_count": 0, "missing_count": 0}

    def _sample_locations(self, root_id: str, limit: int) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        if self.db.table_exists("files"):
            return self.db.fetch_all(
                """
                SELECT file_id, NULL AS asset_id, path AS absolute_path, relative_path
                FROM files
                WHERE root_name = ?
                ORDER BY file_id
                LIMIT ?
                """,
                (root_id, limit),
            )
        if self.db.table_exists("asset_locations") and self.db.table_exists("logical_roots"):
            return self.db.fetch_all(
                """
                SELECT al.location_id AS file_id, al.asset_id,
                       lr.current_path || '\\' || al.relative_path AS absolute_path,
                       al.relative_path
                FROM asset_locations al
                JOIN logical_roots lr ON lr.root_id = al.root_id
                WHERE al.root_id = ? AND al.is_current = 1
                ORDER BY al.location_id
                LIMIT ?
                """,
                (root_id, limit),
            )
        return []

    def _stable_id_checks(self, root_id: str) -> dict[str, Any]:
        checks: dict[str, Any] = {
            "file_ids_preserved": True,
            "relative_paths_preserved": True,
            "absolute_paths_regenerated": True,
            "ann_keys_by_stable_id": True,
        }
        tables = {
            "assets": "asset_id",
            "face_embeddings": "file_id",
            "file_identity_links": "file_id",
            "image_tags": "file_id",
            "asset_family_members": "file_id",
            "dataset_memberships": None,
            "tombstones": None,
        }
        for table, column in tables.items():
            if not self.db.table_exists(table):
                checks[f"{table}_available"] = False
                continue
            if column == "file_id" and self.db.table_exists("files"):
                row = self.db.fetch_one(
                    f"""
                    SELECT COUNT(*) AS count
                    FROM {table} t
                    JOIN files f ON f.file_id = t.file_id
                    WHERE f.root_name = ?
                    """,
                    (root_id,),
                )
                checks[f"{table}_rows_for_root"] = int(row["count"] or 0)
            else:
                row = self.db.fetch_one(f"SELECT COUNT(*) AS count FROM {table}")
                checks[f"{table}_rows"] = int(row["count"] or 0)
        return checks
