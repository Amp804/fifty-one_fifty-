from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from .query_limits import clamp_limit, clamp_offset
from .readonly import ReadOnlySQLite
from .schema_catalog import quote_identifier


def display_path(root_name: str | None, relative_path: str | None, absolute_path: str | None = None) -> str:
    if root_name and relative_path:
        return f"{root_name}:{relative_path}"
    return str(absolute_path or relative_path or "")


class LibraryRepository:
    def __init__(self, db: ReadOnlySQLite):
        self.db = db

    def health(self) -> dict[str, Any]:
        return {
            "database_path": str(self.db.db_path),
            "database_uri": self.db.uri,
            "query_only": self.db.is_query_only(),
        }

    def model_inventory(self) -> dict[str, Any]:
        inventory: dict[str, Any] = {}
        if self.db.table_exists("face_embeddings"):
            inventory["face_embeddings"] = self.db.fetch_all(
                """
                SELECT model, embedding_dim, status, COUNT(*) AS row_count,
                       MIN(length(embedding)) AS min_embedding_bytes,
                       MAX(length(embedding)) AS max_embedding_bytes
                FROM face_embeddings
                GROUP BY model, embedding_dim, status
                ORDER BY model, status
                """
            )
        if self.db.table_exists("identity_centroids"):
            inventory["identity_centroids"] = self.db.fetch_all(
                """
                SELECT centroid_model, source_embedding_model, embedding_dim,
                       COUNT(*) AS row_count,
                       MIN(length(centroid)) AS min_embedding_bytes,
                       MAX(length(centroid)) AS max_embedding_bytes
                FROM identity_centroids
                GROUP BY centroid_model, source_embedding_model, embedding_dim
                ORDER BY centroid_model
                """
            )
        if self.db.table_exists("file_visual_embeddings"):
            inventory["file_visual_embeddings"] = self.db.fetch_all(
                """
                SELECT target_type, model_name, model_version, embedding_dim,
                       l2_normalized, status, COUNT(*) AS row_count
                FROM file_visual_embeddings
                GROUP BY target_type, model_name, model_version, embedding_dim, l2_normalized, status
                ORDER BY target_type, model_name, model_version, status
                """
            )
        if self.db.table_exists("image_embeddings"):
            inventory["image_embeddings"] = self.db.fetch_all(
                """
                SELECT model, model_kind, embedding_dim, status, COUNT(*) AS row_count
                FROM image_embeddings
                GROUP BY model, model_kind, embedding_dim, status
                ORDER BY model, status
                """
            )
        return inventory

    def roots(self) -> list[dict[str, Any]]:
        if self.db.table_exists("roots"):
            rows = self.db.fetch_all(
                """
                SELECT root_name, root_name AS root_id, path, role, priority, enabled,
                       face_default, build_identity_centroids, read_exif_tags, last_config_seen
                FROM roots
                ORDER BY priority, root_name
                """
            )
        elif self.db.table_exists("logical_roots"):
            rows = self.db.fetch_all(
                """
                SELECT root_id, root_id AS root_name, current_path AS path, role, 999 AS priority,
                       enabled, NULL AS face_default, NULL AS build_identity_centroids,
                       NULL AS read_exif_tags, created_at AS last_config_seen
                FROM logical_roots
                ORDER BY root_id
                """
            )
        else:
            return []
        return rows

    def root(self, root_id: str) -> dict[str, Any] | None:
        for row in self.roots():
            if row.get("root_id") == root_id or row.get("root_name") == root_id:
                return row
        return None

    def files(self, limit: int | None = None, offset: int | None = None, root: str | None = None) -> dict[str, Any]:
        limit_value = clamp_limit(limit)
        offset_value = clamp_offset(offset)
        if self.db.table_exists("files"):
            where = []
            params: list[Any] = []
            if root:
                where.append("root_name = ?")
                params.append(root)
            where_sql = "WHERE " + " AND ".join(where) if where else ""
            rows = self.db.fetch_all(
                f"""
                SELECT file_id, path AS absolute_path, root_name, relative_path, parent_folder,
                       filename, extension, size_bytes, width, height, image_pixels, missing,
                       face_status, face_count
                FROM files
                {where_sql}
                ORDER BY file_id
                LIMIT ? OFFSET ?
                """,
                [*params, limit_value, offset_value],
            )
            for row in rows:
                row["display_path"] = display_path(row.get("root_name"), row.get("relative_path"), row.get("absolute_path"))
            return {"limit": limit_value, "offset": offset_value, "items": rows}
        rows = self.db.fetch_all(
            """
            SELECT al.location_id AS file_id, al.relative_path, lr.root_id AS root_name,
                   lr.current_path || '\\' || al.relative_path AS absolute_path,
                   al.missing_status AS missing
            FROM asset_locations al
            JOIN logical_roots lr ON lr.root_id = al.root_id
            WHERE al.is_current = 1
            ORDER BY al.location_id
            LIMIT ? OFFSET ?
            """,
            (limit_value, offset_value),
        )
        for row in rows:
            row["display_path"] = display_path(row.get("root_name"), row.get("relative_path"), row.get("absolute_path"))
        return {"limit": limit_value, "offset": offset_value, "items": rows}

    def file(self, file_id: int | str) -> dict[str, Any] | None:
        if self.db.table_exists("files"):
            row = self.db.fetch_one(
                """
                SELECT file_id, path AS absolute_path, root_name, relative_path, parent_folder,
                       top_folder, filename, stem, extension, size_bytes, mtime_ns,
                       width, height, image_pixels, missing, read_error, face_status,
                       face_count, primary_face_score, primary_face_area_ratio,
                       primary_face_center_score, extra_face_count
                FROM files
                WHERE file_id = ?
                """,
                (file_id,),
            )
            if row:
                row["display_path"] = display_path(row.get("root_name"), row.get("relative_path"), row.get("absolute_path"))
            return row
        return None

    def file_faces(self, file_id: int | str) -> list[dict[str, Any]]:
        if not self.db.table_exists("face_embeddings"):
            return []
        rows = self.db.fetch_all(
            """
            SELECT fe.file_id, fe.file_id AS face_id, fe.model, fe.embedding_dim,
                   fe.bbox_json, fe.face_count, fe.primary_face_score,
                   fe.primary_face_area_ratio, fe.primary_face_center_score,
                   fe.extra_face_count, fe.processed_at, fe.status, fe.error
            FROM face_embeddings fe
            WHERE fe.file_id = ?
            """,
            (file_id,),
        )
        for row in rows:
            row["face_index"] = 0
            row["primary_face"] = row.get("status") == "face_found"
            row.pop("embedding", None)
        return rows

    def processing_gaps(self, limit: int | None = None) -> list[dict[str, Any]]:
        limit_value = clamp_limit(limit)
        if self.db.view_exists("v_search_processing_gaps"):
            return self.db.fetch_all("SELECT * FROM v_search_processing_gaps ORDER BY file_id LIMIT ?", (limit_value,))
        if self.db.table_exists("files"):
            return self.db.fetch_all(
                """
                SELECT file_id, path, root_name, relative_path, missing, needs_face_embedding,
                       needs_image_embedding, read_error, face_status
                FROM files
                WHERE missing = 1 OR read_error IS NOT NULL OR needs_face_embedding = 1 OR needs_image_embedding = 1
                ORDER BY file_id
                LIMIT ?
                """,
                (limit_value,),
            )
        return []

    def people(self, limit: int | None = None, offset: int | None = None) -> dict[str, Any]:
        limit_value = clamp_limit(limit)
        offset_value = clamp_offset(offset)
        if self.db.table_exists("identities"):
            rows = self.db.fetch_all(
                """
                SELECT i.identity_id AS person_id, i.canonical_label AS primary_display_name,
                       i.identity_type, i.identity_source, i.home_root, i.home_folder,
                       i.status, i.source_face_count,
                       COUNT(DISTINCT fil.file_id) AS current_link_count,
                       'folder/model evidence; not manual confirmation' AS evidence_note
                FROM identities i
                LEFT JOIN file_identity_links fil ON fil.identity_id = i.identity_id
                GROUP BY i.identity_id
                ORDER BY i.canonical_label
                LIMIT ? OFFSET ?
                """,
                (limit_value, offset_value),
            )
            return {"limit": limit_value, "offset": offset_value, "items": rows}
        if self.db.table_exists("people"):
            rows = self.db.fetch_all(
                """
                SELECT person_id, primary_display_name, status, created_at
                FROM people
                ORDER BY primary_display_name
                LIMIT ? OFFSET ?
                """,
                (limit_value, offset_value),
            )
            return {"limit": limit_value, "offset": offset_value, "items": rows}
        return {"limit": limit_value, "offset": offset_value, "items": []}

    def person(self, person_id: int | str) -> dict[str, Any] | None:
        if self.db.table_exists("identities"):
            row = self.db.fetch_one(
                """
                SELECT identity_id AS person_id, canonical_label AS primary_display_name,
                       identity_type, identity_source, home_root, home_folder, status,
                       source_face_count, notes, created_at, updated_at,
                       'identity table row; manual People facade not yet implemented' AS evidence_note
                FROM identities
                WHERE identity_id = ?
                """,
                (person_id,),
            )
            if row and self.db.table_exists("identity_aliases"):
                row["aliases"] = self.db.fetch_all(
                    """
                    SELECT alias_text, alias_type, source_root, source_path, confidence
                    FROM identity_aliases
                    WHERE identity_id = ?
                    ORDER BY alias_type, alias_text
                    """,
                    (person_id,),
                )
            return row
        if self.db.table_exists("people"):
            row = self.db.fetch_one("SELECT * FROM people WHERE person_id = ?", (person_id,))
            if row and self.db.table_exists("person_aliases"):
                row["aliases"] = self.db.fetch_all(
                    "SELECT alias_text, alias_type, source, status FROM person_aliases WHERE person_id=?",
                    (person_id,),
                )
            return row
        return None

    def person_candidates(self, person_id: int | str, limit: int | None = None) -> list[dict[str, Any]]:
        limit_value = clamp_limit(limit)
        if not self.db.table_exists("face_identity_matches"):
            return []
        rows = self.db.fetch_all(
            """
            SELECT m.file_id, m.identity_id AS person_id, m.identity_label,
                   m.similarity, m.match_rank, m.match_tier, m.review_status,
                   m.candidate_root AS root_name, f.relative_path, f.path AS absolute_path,
                   m.candidate_parent_folder, m.candidate_face_model, m.centroid_model
            FROM face_identity_matches m
            JOIN files f ON f.file_id = m.file_id
            WHERE m.identity_id = ?
            ORDER BY m.similarity DESC
            LIMIT ?
            """,
            (person_id, limit_value),
        )
        for row in rows:
            row["display_path"] = display_path(row.get("root_name"), row.get("relative_path"), row.get("absolute_path"))
            row["evidence_note"] = "unreviewed model candidate unless review_status says otherwise"
        return rows

    def exact_families(self, limit: int | None = None) -> list[dict[str, Any]]:
        limit_value = clamp_limit(limit)
        if not self.db.table_exists("asset_families"):
            return []
        return self.db.fetch_all(
            """
            SELECT asset_family_id, family_type, family_key, representative_file_id,
                   member_count, total_bytes, created_at, updated_at
            FROM asset_families
            ORDER BY member_count DESC, asset_family_id
            LIMIT ?
            """,
            (limit_value,),
        )

    def perceptual_candidates(self, limit: int | None = None) -> list[dict[str, Any]]:
        limit_value = clamp_limit(limit)
        if not self.db.table_exists("perceptual_duplicate_candidates"):
            return []
        return self.db.fetch_all(
            """
            SELECT perceptual_duplicate_candidate_id, file_id_a, file_id_b,
                   phash_distance, dhash_distance, aspect_ratio_delta, dimension_ratio,
                   relationship_tier, confidence, review_status, created_at, updated_at
            FROM perceptual_duplicate_candidates
            ORDER BY confidence DESC, perceptual_duplicate_candidate_id
            LIMIT ?
            """,
            (limit_value,),
        )

    def datasets(self) -> dict[str, Any]:
        if self.db.table_exists("datasets"):
            return {
                "registry_exists": True,
                "items": self.db.fetch_all("SELECT * FROM datasets ORDER BY name"),
                "note": "Fixture/future dataset registry read model.",
            }
        hints = []
        if self.db.table_exists("path_role_rules"):
            hints = self.db.fetch_all("SELECT * FROM path_role_rules ORDER BY project_name, root_name")
        return {
            "registry_exists": False,
            "items": [],
            "path_role_hints": hints,
            "note": "No production dataset registry tables exist yet; path-role hints are provisional.",
        }

    def tag_search(self, query: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        limit_value = clamp_limit(limit)
        if not self.db.table_exists("image_tags"):
            return []
        params: list[Any] = []
        where = ""
        if query:
            where = "WHERE tag_norm LIKE ? OR tag LIKE ?"
            params.extend([f"%{query.lower()}%", f"%{query}%"])
        return self.db.fetch_all(
            f"""
            SELECT tag, tag_norm, tag_type, source, is_manual, COUNT(*) AS file_count,
                   'current production tags are provisional source evidence unless is_manual=1' AS evidence_note
            FROM image_tags
            {where}
            GROUP BY tag, tag_norm, tag_type, source, is_manual
            ORDER BY file_count DESC, tag_norm
            LIMIT ?
            """,
            [*params, limit_value],
        )

    def table_counts(self, table_names: list[str]) -> dict[str, int | None]:
        counts: dict[str, int | None] = {}
        for name in table_names:
            if self.db.table_exists(name):
                row = self.db.fetch_one(f"SELECT COUNT(*) AS count FROM {quote_identifier(name)}")
                counts[name] = int(row["count"]) if row else 0
            else:
                counts[name] = None
        return counts

    def extension_counts_for_tree(self, root_path: Path, max_files: int | None = None) -> dict[str, int]:
        counter: Counter[str] = Counter()
        seen = 0
        for path in root_path.rglob("*"):
            if path.is_file():
                counter[path.suffix.lower() or "<none>"] += 1
                seen += 1
                if max_files and seen >= max_files:
                    break
        return dict(sorted(counter.items()))

