from __future__ import annotations

import heapq
import json
from time import perf_counter
from typing import Any, Iterable, Sequence

from pydantic import BaseModel, ValidationError

from library_manager.db.query_limits import (
    DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD,
    MAX_FACE_SEARCH_CANDIDATES,
    MAX_FACE_SEARCH_TOP_K,
)
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import display_path
from library_manager.face_search.filters import same_folder
from library_manager.face_search.schemas import CompatibleFaceRequest, SimilarFaceRequest
from library_manager.face_search.similarity import cosine_similarity, decode_float32_vector, normalize


SQL_IN_CHUNK_SIZE = 900
DIVERSIFIED_POOL_MULTIPLIER = 5


class FaceSearchRepository:
    def __init__(self, db: ReadOnlySQLite, batch_size: int = 2048):
        self.db = db
        self.batch_size = int(batch_size)
        self._table_exists_cache: dict[str, bool] = {}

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
        started_at = perf_counter()
        normalized, validation_errors = self._normalize_request(request)
        if normalized is None:
            return self._blocked_response(
                None,
                validation_errors,
                validation_errors=[{"code": "invalid_request", "message": validation_errors[0]}],
                started_at=started_at,
            )
        request = normalized
        validation_errors = self._validate_request(request)
        if validation_errors:
            return self._blocked_response(
                request,
                validation_errors,
                validation_errors=[{"code": "invalid_request", "message": reason} for reason in validation_errors],
                started_at=started_at,
            )

        anchor_metadata = self._load_anchor(request, include_embedding=False)
        if anchor_metadata is None:
            return self._blocked_response(
                request,
                ["The requested anchor does not have a usable face embedding."],
                started_at=started_at,
            )

        count_started_at = perf_counter()
        candidate_count = self._candidate_count(anchor_metadata, request)
        count_ms = (perf_counter() - count_started_at) * 1000.0
        effective_candidate_cap = self._effective_candidate_cap(request)
        threshold = int(request.large_search_threshold)
        threshold_exceeded = candidate_count > threshold
        candidate_pool_truncated = candidate_count > effective_candidate_cap

        if request.estimate_only:
            return self._estimate_response(
                request,
                anchor_metadata,
                candidate_count=candidate_count,
                effective_candidate_cap=effective_candidate_cap,
                threshold_exceeded=threshold_exceeded,
                candidate_pool_truncated=candidate_pool_truncated,
                count_ms=count_ms,
                started_at=started_at,
            )
        if threshold_exceeded and not request.allow_large_search:
            return self._blocked_response(
                request,
                [f"Eligible face candidate count {candidate_count} exceeds large_search_threshold={threshold}."],
                anchor=anchor_metadata,
                candidate_count=candidate_count,
                threshold_exceeded=True,
                candidate_pool_truncated=candidate_pool_truncated,
                count_ms=count_ms,
                suggestions=[
                    "Narrow the existing root or exclusion criteria, or explicitly set allow_large_search=true; the hard candidate cap still applies."
                ],
                started_at=started_at,
            )

        anchor = self._load_anchor(request, include_embedding=True)
        if anchor is None:
            return self._blocked_response(
                request,
                ["The requested anchor does not have a usable face embedding."],
                candidate_count=candidate_count,
                count_ms=count_ms,
                started_at=started_at,
            )
        anchor_file_id = int(anchor["file_id"])
        anchor_vec = self._anchor_vector(anchor)
        anchor_family_ids = self._family_ids_for_files([anchor_file_id]).get(anchor_file_id, set()) if request.exclude_exact_duplicates else set()
        anchor_identity_evidence = self._identity_evidence_for_files([anchor_file_id]).get(anchor_file_id, []) if request.exclude_confirmed_same_identity else []
        anchor_identity_ids = self._confirmed_identity_ids_from_rows(anchor_identity_evidence)
        top_k = min(int(request.top_k), MAX_FACE_SEARCH_TOP_K)
        candidate_pool_size = self._candidate_pool_size(request, top_k)
        minimum_similarity = float(request.minimum_similarity)
        maximum_similarity = request.maximum_similarity
        heap: list[tuple[float, int, dict[str, Any]]] = []
        scanned = 0
        warnings: list[str] = []

        for batch in self._iter_candidate_batches(anchor, request, effective_candidate_cap):
            batch_file_ids = [int(row["file_id"]) for row in batch]
            batch_family_ids = self._family_ids_for_files(batch_file_ids) if request.exclude_exact_duplicates else {}
            batch_identity_evidence = (
                self._identity_evidence_for_files(batch_file_ids)
                if request.exclude_confirmed_same_identity or request.unassigned_only or request.diversify_by_person_or_folder
                else {}
            )
            batch_confirmed_identity_ids = (
                {
                    file_id: self._confirmed_identity_ids_from_rows(rows)
                    for file_id, rows in batch_identity_evidence.items()
                }
                if request.exclude_confirmed_same_identity
                else {}
            )

            for row in batch:
                scanned += 1
                file_id = int(row["file_id"])
                if request.exclude_same_file and file_id == anchor_file_id:
                    continue
                if request.exclude_same_folder and same_folder(
                    anchor.get("root_name"),
                    anchor.get("parent_folder"),
                    row.get("root_name"),
                    row.get("parent_folder"),
                ):
                    continue
                if request.exclude_exact_duplicates and anchor_family_ids.intersection(batch_family_ids.get(file_id, set())):
                    continue
                if request.exclude_confirmed_same_identity and anchor_identity_ids.intersection(batch_confirmed_identity_ids.get(file_id, set())):
                    continue
                if request.unassigned_only and batch_identity_evidence.get(file_id):
                    continue
                try:
                    candidate_vec = normalize(decode_float32_vector(row["embedding"], int(row["embedding_dim"] or 0)))
                except ValueError as exc:
                    warnings.append(f"Skipped malformed embedding for file_id={file_id}: {exc}")
                    continue
                similarity = cosine_similarity(anchor_vec, candidate_vec)
                if similarity < minimum_similarity:
                    continue
                if maximum_similarity is not None and similarity > float(maximum_similarity):
                    continue
                item = (similarity, file_id, row)
                if len(heap) < candidate_pool_size:
                    heapq.heappush(heap, item)
                elif similarity > heap[0][0]:
                    heapq.heapreplace(heap, item)

        candidate_pool = sorted(heap, key=lambda pair: (pair[0], -pair[1]), reverse=True)
        if request.diversify_by_person_or_folder:
            candidate_pool = self._diversify_candidate_pool(candidate_pool, top_k)
        final_items = candidate_pool[:top_k]
        final_file_ids = [item[1] for item in final_items]
        final_identity_evidence = self._identity_evidence_for_files(final_file_ids)
        final_duplicate_evidence = self._duplicate_evidence_for_files(final_file_ids)
        candidates = [
            self._candidate_payload(row, anchor, similarity, final_identity_evidence, final_duplicate_evidence)
            for similarity, _, row in final_items
        ]
        anchor_public = self._public_face(anchor)
        anchor_public.pop("embedding", None)
        response_warnings = warnings[:20]
        if candidate_pool_truncated:
            response_warnings.insert(
                0,
                f"Eligible pool contains {candidate_count} faces; only the first {effective_candidate_cap} by file_id were scored, so results are not exhaustive.",
            )
        result = {
            "status": "partial" if candidate_pool_truncated else "ok",
            "read_only": True,
            "database_written": False,
            "anchor": anchor_public,
            "method": "exact_cosine_compatibility_band" if request.search_mode == "compatible" else "exact_cosine_streaming",
            "search_mode": request.search_mode,
            "compatibility_band": (
                {"minimum_similarity": minimum_similarity, "maximum_similarity": maximum_similarity}
                if request.search_mode == "compatible" or maximum_similarity is not None
                else None
            ),
            "candidates_scanned": scanned,
            "candidates_returned": len(candidates),
            "candidate_count": candidate_count,
            "candidate_count_estimate": candidate_count,
            "candidate_limit": effective_candidate_cap,
            "effective_candidate_cap": effective_candidate_cap,
            "large_search_threshold": threshold,
            "would_run": True,
            "would_exceed_threshold": threshold_exceeded,
            "candidate_pool_truncated": candidate_pool_truncated,
            "scanned": scanned,
            "returned": len(candidates),
            "candidates": candidates,
            "blocked_reasons": [],
            "validation_errors": [],
            "warnings": response_warnings[:20],
            "suggestions": [],
            "timing_ms": {
                "candidate_count": count_ms,
                "total": (perf_counter() - started_at) * 1000.0,
            },
        }
        return result

    def find_compatible(self, request: CompatibleFaceRequest) -> dict[str, Any]:
        return self.find_similar(request)

    def _load_anchor(self, request: SimilarFaceRequest, *, include_embedding: bool) -> dict[str, Any] | None:
        if request.anchor_file_id is None and not request.anchor_path:
            raise ValueError("anchor_file_id or anchor_path is required")
        where = "f.file_id = ?"
        params: list[Any] = [request.anchor_file_id]
        if request.anchor_file_id is None:
            where = "f.path = ?"
            params = [request.anchor_path]
        embedding_column = ", fe.embedding" if include_embedding else ""
        return self.db.fetch_one(
            f"""
            SELECT f.file_id, f.path AS absolute_path, f.root_name, f.relative_path,
                   f.parent_folder, f.filename, fe.file_id AS face_id, fe.model,
                   fe.embedding_dim, fe.bbox_json, fe.face_count,
                   fe.primary_face_score, fe.primary_face_area_ratio,
                   fe.primary_face_center_score, fe.extra_face_count,
                   fe.status, fe.error{embedding_column}
            FROM files f
            JOIN face_embeddings fe ON fe.file_id = f.file_id
            WHERE {where}
              AND fe.status = 'face_found'
              AND fe.embedding IS NOT NULL
            """,
            params,
        )

    def _iter_candidates(
        self,
        anchor: dict[str, Any],
        request: SimilarFaceRequest,
        effective_candidate_cap: int,
    ) -> Iterable[dict[str, Any]]:
        where, params = self._candidate_predicates(anchor, request)
        params.append(effective_candidate_cap)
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
            LIMIT ?
        """
        # The adapter returns all rows for a read. Keep the implementation simple and deterministic
        # while still scoring in a streaming shape at the repository boundary.
        for row in self.db.iter_all(sql, params, batch_size=self.batch_size):
            yield row

    def _iter_candidate_batches(
        self,
        anchor: dict[str, Any],
        request: SimilarFaceRequest,
        effective_candidate_cap: int,
    ) -> Iterable[list[dict[str, Any]]]:
        batch: list[dict[str, Any]] = []
        for row in self._iter_candidates(anchor, request, effective_candidate_cap):
            batch.append(row)
            if len(batch) >= self.batch_size:
                yield batch
                batch = []
        if batch:
            yield batch

    def _candidate_payload(
        self,
        row: dict[str, Any],
        anchor: dict[str, Any],
        similarity: float,
        identity_evidence_by_file: dict[int, list[dict[str, Any]]] | None = None,
        duplicate_evidence_by_file: dict[int, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        file_id = int(row["file_id"])
        bbox = parse_bbox(row.get("bbox_json"))
        if identity_evidence_by_file is None:
            identity = self._identity_evidence(file_id)
        else:
            identity = identity_evidence_by_file.get(file_id, [])
        if duplicate_evidence_by_file is None:
            duplicate = self._duplicate_evidence(file_id)
        else:
            duplicate = duplicate_evidence_by_file.get(file_id, [])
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
        return self._family_ids_for_files([file_id]).get(int(file_id), set())

    def _family_ids_for_files(self, file_ids: Sequence[int]) -> dict[int, set[int]]:
        ids = self._normalized_file_ids(file_ids)
        if not ids or not self._table_exists("asset_family_members"):
            return {}
        out: dict[int, set[int]] = {}
        for chunk in _chunks(ids, SQL_IN_CHUNK_SIZE):
            placeholders = ",".join("?" for _ in chunk)
            rows = self.db.fetch_all(
                f"""
                SELECT file_id, asset_family_id
                FROM asset_family_members
                WHERE file_id IN ({placeholders})
                ORDER BY file_id, asset_family_id
                """,
                chunk,
            )
            for row in rows:
                file_id = int(row["file_id"])
                out.setdefault(file_id, set()).add(int(row["asset_family_id"]))
        return out

    def _duplicate_evidence(self, file_id: int) -> list[dict[str, Any]]:
        return self._duplicate_evidence_for_files([file_id]).get(int(file_id), [])

    def _duplicate_evidence_for_files(self, file_ids: Sequence[int]) -> dict[int, list[dict[str, Any]]]:
        ids = self._normalized_file_ids(file_ids)
        if not ids or not self._table_exists("asset_family_members") or not self._table_exists("asset_families"):
            return {}
        out: dict[int, list[dict[str, Any]]] = {}
        for chunk in _chunks(ids, SQL_IN_CHUNK_SIZE):
            placeholders = ",".join("?" for _ in chunk)
            rows = self.db.fetch_all(
                f"""
                SELECT afm.file_id, af.asset_family_id, af.family_type, af.family_key,
                       af.member_count, afm.member_role
                FROM asset_family_members afm
                JOIN asset_families af ON af.asset_family_id = afm.asset_family_id
                WHERE afm.file_id IN ({placeholders})
                ORDER BY afm.file_id, af.family_type, af.asset_family_id
                """,
                chunk,
            )
            for row in rows:
                file_id = int(row.pop("file_id"))
                out.setdefault(file_id, []).append(row)
        return out

    def _identity_evidence(self, file_id: int) -> list[dict[str, Any]]:
        return self._identity_evidence_for_files([file_id]).get(int(file_id), [])

    def _identity_evidence_for_files(self, file_ids: Sequence[int]) -> dict[int, list[dict[str, Any]]]:
        ids = self._normalized_file_ids(file_ids)
        if not ids or not self._table_exists("file_identity_links"):
            return {}
        has_identities = self._table_exists("identities")
        out: dict[int, list[dict[str, Any]]] = {}
        for chunk in _chunks(ids, SQL_IN_CHUNK_SIZE):
            placeholders = ",".join("?" for _ in chunk)
            if has_identities:
                sql = f"""
                    SELECT fil.file_id, fil.identity_id, fil.link_type, fil.source,
                           fil.confidence, fil.face_similarity, fil.notes,
                           i.canonical_label,
                           'provisional unless link_type/source indicates manual confirmation' AS evidence_note
                    FROM file_identity_links fil
                    LEFT JOIN identities i ON i.identity_id = fil.identity_id
                    WHERE fil.file_id IN ({placeholders})
                    ORDER BY fil.file_id, fil.confidence DESC
                """
            else:
                sql = f"""
                    SELECT fil.file_id, fil.identity_id, fil.link_type, fil.source,
                           fil.confidence, fil.face_similarity, fil.notes,
                           NULL AS canonical_label,
                           'provisional unless link_type/source indicates manual confirmation' AS evidence_note
                    FROM file_identity_links fil
                    WHERE fil.file_id IN ({placeholders})
                    ORDER BY fil.file_id, fil.confidence DESC
                """
            rows = self.db.fetch_all(sql, chunk)
            for row in rows:
                file_id = int(row.pop("file_id"))
                out.setdefault(file_id, []).append(row)
        return out

    def _confirmed_identity_ids(self, file_id: int) -> set[int]:
        rows = self._identity_evidence(file_id)
        return self._confirmed_identity_ids_from_rows(rows)

    def _confirmed_identity_ids_from_rows(self, rows: Sequence[dict[str, Any]]) -> set[int]:
        confirmed = set()
        for row in rows:
            source = str(row.get("source") or "").lower()
            link_type = str(row.get("link_type") or "").lower()
            if "manual" in source or "confirmed" in link_type:
                confirmed.add(int(row["identity_id"]))
        return confirmed

    def _anchor_vector(self, anchor: dict[str, Any]):
        # Kept separate so a later multi-anchor mode can average or vote before scoring.
        return normalize(decode_float32_vector(anchor["embedding"], int(anchor["embedding_dim"] or 0)))

    def _normalize_request(self, request: SimilarFaceRequest) -> tuple[SimilarFaceRequest | None, list[str]]:
        try:
            if isinstance(request, BaseModel):
                payload = dict(request.__dict__)
                model_type = CompatibleFaceRequest if isinstance(request, CompatibleFaceRequest) else SimilarFaceRequest
            elif isinstance(request, dict):
                payload = dict(request)
                model_type = CompatibleFaceRequest if payload.get("search_mode") == "compatible" else SimilarFaceRequest
            else:
                return None, ["Face search request could not be normalized."]
            return model_type.model_validate(payload), []
        except (TypeError, ValueError, ValidationError):
            return None, ["Face search request could not be normalized."]

    def _validate_request(self, request: SimilarFaceRequest) -> list[str]:
        errors: list[str] = []
        has_anchor_file_id = request.anchor_file_id is not None
        has_anchor_path = bool(request.anchor_path)
        if not has_anchor_file_id and not has_anchor_path:
            errors.append("anchor_file_id or anchor_path is required.")
        elif has_anchor_file_id and has_anchor_path:
            errors.append("anchor_file_id and anchor_path are mutually exclusive.")
        if request.maximum_similarity is not None and float(request.maximum_similarity) < float(request.minimum_similarity):
            errors.append("maximum_similarity must be greater than or equal to minimum_similarity.")
        if request.face_index != 0:
            errors.append("Only face_index=0 is available for the current primary-face embedding source.")
        if int(request.top_k) > self._effective_candidate_cap(request):
            errors.append("top_k cannot exceed the effective candidate cap.")
        return errors

    def _effective_candidate_cap(self, request: SimilarFaceRequest) -> int:
        if request.candidate_limit is None:
            return MAX_FACE_SEARCH_CANDIDATES
        return min(int(request.candidate_limit), MAX_FACE_SEARCH_CANDIDATES)

    def _candidate_predicates(
        self,
        anchor: dict[str, Any],
        request: SimilarFaceRequest,
    ) -> tuple[list[str], list[Any]]:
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
        if request.exclude_same_file:
            where.append("f.file_id <> ?")
            params.append(int(anchor["file_id"]))
        if request.exclude_same_folder and anchor.get("root_name") and anchor.get("parent_folder"):
            where.append("NOT (f.root_name IS ? AND f.parent_folder IS ?)")
            params.extend([anchor["root_name"], anchor["parent_folder"]])
        if request.exclude_exact_duplicates and self._table_exists("asset_family_members"):
            where.append(
                """
                NOT EXISTS (
                    SELECT 1
                    FROM asset_family_members candidate_family
                    JOIN asset_family_members anchor_family
                      ON anchor_family.asset_family_id = candidate_family.asset_family_id
                    WHERE candidate_family.file_id = f.file_id
                      AND anchor_family.file_id = ?
                )
                """
            )
            params.append(int(anchor["file_id"]))
        if request.exclude_confirmed_same_identity and self._table_exists("file_identity_links"):
            where.append(
                """
                NOT EXISTS (
                    SELECT 1
                    FROM file_identity_links candidate_identity
                    JOIN file_identity_links anchor_identity
                      ON anchor_identity.identity_id = candidate_identity.identity_id
                    WHERE candidate_identity.file_id = f.file_id
                      AND anchor_identity.file_id = ?
                      AND (
                          LOWER(COALESCE(anchor_identity.source, '')) LIKE '%manual%'
                          OR LOWER(COALESCE(anchor_identity.link_type, '')) LIKE '%confirmed%'
                      )
                      AND (
                          LOWER(COALESCE(candidate_identity.source, '')) LIKE '%manual%'
                          OR LOWER(COALESCE(candidate_identity.link_type, '')) LIKE '%confirmed%'
                      )
                )
                """
            )
            params.append(int(anchor["file_id"]))
        if request.unassigned_only and self._table_exists("file_identity_links"):
            where.append("NOT EXISTS (SELECT 1 FROM file_identity_links assigned WHERE assigned.file_id = f.file_id)")
        return where, params

    def _candidate_count(self, anchor: dict[str, Any], request: SimilarFaceRequest) -> int:
        where, params = self._candidate_predicates(anchor, request)
        row = self.db.fetch_one(
            f"""
            SELECT COUNT(*) AS candidate_count
            FROM face_embeddings fe
            JOIN files f ON f.file_id = fe.file_id
            WHERE {" AND ".join(where)}
            """,
            params,
        )
        return int(row["candidate_count"]) if row else 0

    def _estimate_response(
        self,
        request: SimilarFaceRequest,
        anchor: dict[str, Any],
        *,
        candidate_count: int,
        effective_candidate_cap: int,
        threshold_exceeded: bool,
        candidate_pool_truncated: bool,
        count_ms: float,
        started_at: float,
    ) -> dict[str, Any]:
        would_run = not threshold_exceeded or request.allow_large_search
        blocked_reasons = []
        suggestions = []
        if not would_run:
            blocked_reasons.append(
                f"Eligible face candidate count {candidate_count} exceeds large_search_threshold={request.large_search_threshold}."
            )
            suggestions.append(
                "Narrow the existing root or exclusion criteria, or explicitly set allow_large_search=true; the hard candidate cap still applies."
            )
        warnings = []
        if candidate_pool_truncated:
            warnings.append(
                f"Execution would score at most {effective_candidate_cap} candidates selected by ascending file_id; results would not be exhaustive."
            )
        return self._response_base(
            request,
            status="estimated",
            anchor=anchor,
            method="count_only_face_candidate_estimate",
            candidate_count=candidate_count,
            threshold_exceeded=threshold_exceeded,
            candidate_pool_truncated=candidate_pool_truncated,
            would_run=would_run,
            blocked_reasons=blocked_reasons,
            warnings=warnings,
            suggestions=suggestions,
            count_ms=count_ms,
            started_at=started_at,
        )

    def _blocked_response(
        self,
        request: Any,
        reasons: Sequence[str],
        *,
        anchor: dict[str, Any] | None = None,
        candidate_count: int | None = None,
        threshold_exceeded: bool = False,
        candidate_pool_truncated: bool = False,
        count_ms: float = 0.0,
        suggestions: Sequence[str] = (),
        validation_errors: Sequence[dict[str, str]] = (),
        started_at: float,
    ) -> dict[str, Any]:
        result = self._response_base(
            request,
            status="blocked",
            anchor=anchor,
            method=None,
            candidate_count=candidate_count,
            threshold_exceeded=threshold_exceeded,
            candidate_pool_truncated=candidate_pool_truncated,
            would_run=False,
            blocked_reasons=reasons,
            warnings=[],
            suggestions=suggestions,
            count_ms=count_ms,
            started_at=started_at,
        )
        if validation_errors:
            result["validation_errors"] = [dict(error) for error in validation_errors]
        return result

    def _response_base(
        self,
        request: Any,
        *,
        status: str,
        anchor: dict[str, Any] | None,
        method: str | None,
        candidate_count: int | None,
        threshold_exceeded: bool,
        candidate_pool_truncated: bool,
        would_run: bool,
        blocked_reasons: Sequence[str],
        warnings: Sequence[str],
        suggestions: Sequence[str],
        count_ms: float,
        started_at: float,
    ) -> dict[str, Any]:
        normalized_request = request if isinstance(request, SimilarFaceRequest) else None
        search_mode = normalized_request.search_mode if normalized_request else "identity"
        effective_candidate_cap = (
            self._effective_candidate_cap(normalized_request) if normalized_request else MAX_FACE_SEARCH_CANDIDATES
        )
        threshold = (
            int(normalized_request.large_search_threshold)
            if normalized_request
            else DEFAULT_FACE_SEARCH_LARGE_SEARCH_THRESHOLD
        )
        maximum_similarity = normalized_request.maximum_similarity if normalized_request else None
        minimum_similarity = normalized_request.minimum_similarity if normalized_request else 0.0
        public_anchor = self._public_face(anchor) if anchor else {}
        public_anchor.pop("embedding", None)
        return {
            "status": status,
            "read_only": True,
            "database_written": False,
            "anchor": public_anchor,
            "method": method,
            "search_mode": search_mode,
            "compatibility_band": (
                {"minimum_similarity": minimum_similarity, "maximum_similarity": maximum_similarity}
                if search_mode == "compatible" or maximum_similarity is not None
                else None
            ),
            "candidate_count": candidate_count,
            "candidate_count_estimate": candidate_count,
            "candidate_limit": effective_candidate_cap,
            "effective_candidate_cap": effective_candidate_cap,
            "large_search_threshold": threshold,
            "would_run": would_run,
            "would_exceed_threshold": threshold_exceeded,
            "candidate_pool_truncated": candidate_pool_truncated,
            "scanned": 0,
            "returned": 0,
            "candidates_scanned": 0,
            "candidates_returned": 0,
            "candidates": [],
            "blocked_reasons": list(blocked_reasons),
            "validation_errors": [],
            "warnings": list(warnings),
            "suggestions": list(suggestions),
            "timing_ms": {
                "candidate_count": count_ms,
                "total": (perf_counter() - started_at) * 1000.0,
            },
        }

    def _candidate_pool_size(self, request: SimilarFaceRequest, top_k: int) -> int:
        if not request.diversify_by_person_or_folder:
            return top_k
        return max(top_k, top_k * DIVERSIFIED_POOL_MULTIPLIER)

    def _diversify_candidate_pool(
        self,
        items: list[tuple[float, int, dict[str, Any]]],
        top_k: int,
    ) -> list[tuple[float, int, dict[str, Any]]]:
        if not items:
            return []
        file_ids = [file_id for _, file_id, _ in items]
        identity_evidence = self._identity_evidence_for_files(file_ids)
        selected: list[tuple[float, int, dict[str, Any]]] = []
        seen_groups: set[tuple[Any, ...]] = set()
        selected_file_ids: set[int] = set()

        for item in items:
            _, file_id, row = item
            group = self._diversity_group(file_id, row, identity_evidence.get(file_id, []))
            if group in seen_groups:
                continue
            selected.append(item)
            selected_file_ids.add(file_id)
            seen_groups.add(group)
            if len(selected) >= top_k:
                return selected

        for item in items:
            _, file_id, _ = item
            if file_id in selected_file_ids:
                continue
            selected.append(item)
            if len(selected) >= top_k:
                break
        return selected

    def _diversity_group(self, file_id: int, row: dict[str, Any], identity_rows: Sequence[dict[str, Any]]) -> tuple[Any, ...]:
        confirmed = sorted(self._confirmed_identity_ids_from_rows(identity_rows))
        if confirmed:
            return ("identity", confirmed[0])
        root = row.get("root_name")
        folder = row.get("parent_folder")
        if root or folder:
            return ("folder", root, folder)
        return ("file", file_id)

    def _table_exists(self, name: str) -> bool:
        if name not in self._table_exists_cache:
            self._table_exists_cache[name] = self.db.table_exists(name)
        return self._table_exists_cache[name]

    def _normalized_file_ids(self, file_ids: Sequence[int]) -> list[int]:
        return sorted({int(file_id) for file_id in file_ids})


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


def _chunks(values: Sequence[int], size: int) -> Iterable[list[int]]:
    chunk_size = max(1, int(size))
    for index in range(0, len(values), chunk_size):
        yield list(values[index : index + chunk_size])
