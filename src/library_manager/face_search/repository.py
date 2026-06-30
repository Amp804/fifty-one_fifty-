from __future__ import annotations

import heapq
import json
from typing import Any, Iterable

from library_manager.db.query_limits import MAX_FACE_SEARCH_TOP_K
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import display_path
from library_manager.face_search.filters import same_folder
from library_manager.face_search.schemas import SimilarFaceRequest
from library_manager.face_search.similarity import cosine_similarity, decode_float32_vector, normalize


class FaceSearchRepository:
    def __init__(self, db: ReadOnlySQLite, batch_size: int = 2048):
        self.db = db
        self.batch_size = int(batch_size)

    def list_faces_for_file(self, file_id: int) -> list[dict[str, Any]]:
        if not self.db.table_exists("face_embeddings"):
            return []
        rows = self.db.fetch_all(
            """
            SELECT f.file_id, fe.file_id AS face_id, 0 AS face_index, f.root_name,
                   f.relative_path, f.path AS absolute_path, f.parent_folder,
                   fe.model, fe.embedding_dim, fe.bbox_json, fe.face_count,
                   fe.primary_face_score, fe.primary_face_area_ratio,
                   fe.primary_face_center_score, fe.extra_face_count,
                   fe.status, fe.error
            FROM face_embeddings fe
            JOIN files f ON f.file_id = fe.file_id
            WHERE fe.file_id = ?
            """,
            (file_id,),
        )
        for row in rows:
            row["display_path"] = display_path(row.get("root_name"), row.get("relative_path"), row.get("absolute_path"))
            row.pop("embedding", None)
        return rows

    def find_similar(self, request: SimilarFaceRequest) -> dict[str, Any]:
        anchor = self._load_anchor(request)
        anchor_vec = normalize(decode_float32_vector(anchor["embedding"], int(anchor["embedding_dim"] or 0)))
        anchor_family_ids = self._family_ids(int(anchor["file_id"]))
        anchor_identity_ids = self._confirmed_identity_ids(int(anchor["file_id"]))
        top_k = min(int(request.top_k), MAX_FACE_SEARCH_TOP_K)
        heap: list[tuple[float, int, dict[str, Any]]] = []
        scanned = 0
        warnings: list[str] = []

        for row in self._iter_candidates(anchor, request):
            scanned += 1
            file_id = int(row["file_id"])
            if request.exclude_same_file and file_id == int(anchor["file_id"]):
                continue
            if request.exclude_same_folder and same_folder(
                anchor.get("root_name"),
                anchor.get("parent_folder"),
                row.get("root_name"),
                row.get("parent_folder"),
            ):
                continue
            candidate_family_ids = self._family_ids(file_id) if request.exclude_exact_duplicates else set()
            if request.exclude_exact_duplicates and anchor_family_ids.intersection(candidate_family_ids):
                continue
            if request.exclude_confirmed_same_identity:
                candidate_identity_ids = self._confirmed_identity_ids(file_id)
                if anchor_identity_ids.intersection(candidate_identity_ids):
                    continue
            if request.unassigned_only and self._identity_evidence(file_id):
                continue
            try:
                candidate_vec = normalize(decode_float32_vector(row["embedding"], int(row["embedding_dim"] or 0)))
            except ValueError as exc:
                warnings.append(f"Skipped malformed embedding for file_id={file_id}: {exc}")
                continue
            similarity = cosine_similarity(anchor_vec, candidate_vec)
            if similarity < float(request.minimum_similarity):
                continue
            payload = self._candidate_payload(row, anchor, similarity)
            item = (similarity, file_id, payload)
            if len(heap) < top_k:
                heapq.heappush(heap, item)
            elif similarity > heap[0][0]:
                heapq.heapreplace(heap, item)

        candidates = [item[2] for item in sorted(heap, key=lambda pair: (pair[0], -pair[1]), reverse=True)]
        anchor_public = self._public_face(anchor)
        anchor_public.pop("embedding", None)
        return {
            "anchor": anchor_public,
            "method": "exact_cosine_streaming",
            "candidates_scanned": scanned,
            "candidates_returned": len(candidates),
            "candidates": candidates,
            "warnings": warnings[:20],
        }

    def _load_anchor(self, request: SimilarFaceRequest) -> dict[str, Any]:
        if request.anchor_file_id is None and not request.anchor_path:
            raise ValueError("anchor_file_id or anchor_path is required")
        where = "f.file_id = ?"
        params: list[Any] = [request.anchor_file_id]
        if request.anchor_file_id is None:
            where = "f.path = ?"
            params = [request.anchor_path]
        row = self.db.fetch_one(
            f"""
            SELECT f.file_id, f.path AS absolute_path, f.root_name, f.relative_path,
                   f.parent_folder, f.filename, fe.file_id AS face_id, fe.model,
                   fe.embedding, fe.embedding_dim, fe.bbox_json, fe.face_count,
                   fe.primary_face_score, fe.primary_face_area_ratio,
                   fe.primary_face_center_score, fe.extra_face_count,
                   fe.status, fe.error
            FROM files f
            JOIN face_embeddings fe ON fe.file_id = f.file_id
            WHERE {where}
              AND fe.status = 'face_found'
              AND fe.embedding IS NOT NULL
            """,
            params,
        )
        if row is None:
            raise ValueError("Anchor face embedding was not found")
        return row

    def _iter_candidates(self, anchor: dict[str, Any], request: SimilarFaceRequest) -> Iterable[dict[str, Any]]:
        where = [
            "fe.status = 'face_found'",
            "fe.embedding IS NOT NULL",
            "fe.model = ?",
            "fe.embedding_dim = ?",
        ]
        params: list[Any] = [anchor["model"], anchor["embedding_dim"]]
        if request.root_filters:
            placeholders = ",".join("?" for _ in request.root_filters)
            where.append(f"f.root_name IN ({placeholders})")
            params.extend(request.root_filters)
        sql = f"""
            SELECT f.file_id, f.path AS absolute_path, f.root_name, f.relative_path,
                   f.parent_folder, f.filename, fe.file_id AS face_id, fe.model,
                   fe.embedding, fe.embedding_dim, fe.bbox_json, fe.face_count,
                   fe.primary_face_score, fe.primary_face_area_ratio,
                   fe.primary_face_center_score, fe.extra_face_count, fe.status, fe.error
            FROM face_embeddings fe
            JOIN files f ON f.file_id = fe.file_id
            WHERE {" AND ".join(where)}
            ORDER BY f.file_id
        """
        # The adapter returns all rows for a read. Keep the implementation simple and deterministic
        # while still scoring in a streaming shape at the repository boundary.
        for row in self.db.iter_all(sql, params, batch_size=self.batch_size):
            yield row

    def _candidate_payload(self, row: dict[str, Any], anchor: dict[str, Any], similarity: float) -> dict[str, Any]:
        file_id = int(row["file_id"])
        bbox = parse_bbox(row.get("bbox_json"))
        identity = self._identity_evidence(file_id)
        duplicate = self._duplicate_evidence(file_id)
        return {
            "file_id": file_id,
            "face_id": file_id,
            "face_index": 0,
            "root_name": row.get("root_name"),
            "relative_path": row.get("relative_path"),
            "absolute_path": row.get("absolute_path"),
            "display_path": display_path(row.get("root_name"), row.get("relative_path"), row.get("absolute_path")),
            "similarity": float(similarity),
            "face_detection_confidence": row.get("primary_face_score"),
            "face_bounding_box": bbox,
            "face_quality_metrics": {
                "face_count": row.get("face_count"),
                "primary_face_score": row.get("primary_face_score"),
                "primary_face_area_ratio": row.get("primary_face_area_ratio"),
                "primary_face_center_score": row.get("primary_face_center_score"),
                "extra_face_count": row.get("extra_face_count"),
            },
            "current_identity_evidence": identity,
            "duplicate_family_evidence": duplicate,
            "same_folder": same_folder(anchor.get("root_name"), anchor.get("parent_folder"), row.get("root_name"), row.get("parent_folder")),
            "same_source_event": None,
            "embedding_model": row.get("model"),
            "embedding_model_version": None,
            "processing_status": row.get("status"),
        }

    def _public_face(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        out["display_path"] = display_path(out.get("root_name"), out.get("relative_path"), out.get("absolute_path"))
        out["face_index"] = 0
        out["face_bounding_box"] = parse_bbox(out.get("bbox_json"))
        return out

    def _family_ids(self, file_id: int) -> set[int]:
        if not self.db.table_exists("asset_family_members"):
            return set()
        rows = self.db.fetch_all(
            "SELECT asset_family_id FROM asset_family_members WHERE file_id = ?",
            (file_id,),
        )
        return {int(row["asset_family_id"]) for row in rows}

    def _duplicate_evidence(self, file_id: int) -> list[dict[str, Any]]:
        if not self.db.table_exists("asset_family_members") or not self.db.table_exists("asset_families"):
            return []
        return self.db.fetch_all(
            """
            SELECT af.asset_family_id, af.family_type, af.family_key, af.member_count,
                   afm.member_role
            FROM asset_family_members afm
            JOIN asset_families af ON af.asset_family_id = afm.asset_family_id
            WHERE afm.file_id = ?
            ORDER BY af.family_type, af.asset_family_id
            """,
            (file_id,),
        )

    def _identity_evidence(self, file_id: int) -> list[dict[str, Any]]:
        if not self.db.table_exists("file_identity_links"):
            return []
        return self.db.fetch_all(
            """
            SELECT fil.identity_id, fil.link_type, fil.source, fil.confidence,
                   fil.face_similarity, fil.notes, i.canonical_label,
                   'provisional unless link_type/source indicates manual confirmation' AS evidence_note
            FROM file_identity_links fil
            LEFT JOIN identities i ON i.identity_id = fil.identity_id
            WHERE fil.file_id = ?
            ORDER BY fil.confidence DESC
            """,
            (file_id,),
        )

    def _confirmed_identity_ids(self, file_id: int) -> set[int]:
        rows = self._identity_evidence(file_id)
        confirmed = set()
        for row in rows:
            source = str(row.get("source") or "").lower()
            link_type = str(row.get("link_type") or "").lower()
            if "manual" in source or "confirmed" in link_type:
                confirmed.add(int(row["identity_id"]))
        return confirmed


def parse_bbox(value: Any) -> list[float] | None:
    if not value:
        return None
    try:
        payload = json.loads(str(value))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, list) or len(payload) != 4:
        return None
    return [float(item) for item in payload]
