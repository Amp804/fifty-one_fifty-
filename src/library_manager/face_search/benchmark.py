from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import time
import tracemalloc
from typing import Any

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.face_search.filters import same_folder
from library_manager.face_search.repository import parse_bbox
from library_manager.face_search.schemas import SimilarFaceRequest
from library_manager.face_search.similarity import cosine_similarity, decode_float32_vector, normalize


@dataclass(frozen=True)
class FaceSearchBenchmarkCase:
    anchor_file_id: int
    top_k: int = 25
    minimum_similarity: float = 0.0
    root_filters: list[str] = field(default_factory=list)
    exclude_same_folder: bool = False
    exclude_exact_duplicates: bool = False
    unassigned_only: bool = False
    batch_size: int = 2048
    max_candidates: int = 10_000
    label: str = "bounded_exact"

    def request(self) -> SimilarFaceRequest:
        return SimilarFaceRequest(
            anchor_file_id=self.anchor_file_id,
            top_k=self.top_k,
            minimum_similarity=self.minimum_similarity,
            root_filters=self.root_filters or None,
            exclude_same_folder=self.exclude_same_folder,
            exclude_exact_duplicates=self.exclude_exact_duplicates,
            unassigned_only=self.unassigned_only,
        )


def select_anchor_file_ids(db: ReadOnlySQLite, *, root_name: str = "ig", limit: int = 3) -> list[int]:
    rows = db.fetch_all(
        """
        SELECT f.file_id
        FROM face_embeddings fe
        JOIN files f ON f.file_id = fe.file_id
        WHERE fe.status = 'face_found'
          AND fe.embedding IS NOT NULL
          AND f.root_name = ?
        ORDER BY f.file_id
        LIMIT ?
        """,
        (root_name, max(1, int(limit))),
    )
    return [int(row["file_id"]) for row in rows]


def run_benchmark_case(db: ReadOnlySQLite, case: FaceSearchBenchmarkCase) -> dict[str, Any]:
    tracemalloc.start()
    started = time.perf_counter()
    anchor_started = time.perf_counter()
    anchor = _load_anchor(db, case.anchor_file_id)
    anchor_db_ms = (time.perf_counter() - anchor_started) * 1000.0
    decode_ms = 0.0
    similarity_ms = 0.0
    filter_ms = 0.0
    db_iter_ms = 0.0
    scanned = 0
    malformed = 0
    kept: list[tuple[float, int, dict[str, Any]]] = []

    t = time.perf_counter()
    anchor_vec = normalize(decode_float32_vector(anchor["embedding"], int(anchor["embedding_dim"])))
    decode_ms += (time.perf_counter() - t) * 1000.0
    anchor_families = _family_ids(db, int(anchor["file_id"])) if case.exclude_exact_duplicates else set()

    sql, params = _candidate_sql(anchor, case)
    db_started = time.perf_counter()
    rows = db.iter_all(sql, params, batch_size=case.batch_size)
    for row in rows:
        db_iter_ms += (time.perf_counter() - db_started) * 1000.0
        scanned += 1
        file_id = int(row["file_id"])
        t = time.perf_counter()
        if file_id == int(anchor["file_id"]):
            filter_ms += (time.perf_counter() - t) * 1000.0
            db_started = time.perf_counter()
            continue
        if case.exclude_same_folder and same_folder(anchor.get("root_name"), anchor.get("parent_folder"), row.get("root_name"), row.get("parent_folder")):
            filter_ms += (time.perf_counter() - t) * 1000.0
            db_started = time.perf_counter()
            continue
        if case.exclude_exact_duplicates and anchor_families.intersection(_family_ids(db, file_id)):
            filter_ms += (time.perf_counter() - t) * 1000.0
            db_started = time.perf_counter()
            continue
        if case.unassigned_only and _has_identity_evidence(db, file_id):
            filter_ms += (time.perf_counter() - t) * 1000.0
            db_started = time.perf_counter()
            continue
        filter_ms += (time.perf_counter() - t) * 1000.0
        try:
            t = time.perf_counter()
            candidate_vec = normalize(decode_float32_vector(row["embedding"], int(row["embedding_dim"])))
            decode_ms += (time.perf_counter() - t) * 1000.0
        except ValueError:
            malformed += 1
            db_started = time.perf_counter()
            continue
        t = time.perf_counter()
        score = cosine_similarity(anchor_vec, candidate_vec)
        similarity_ms += (time.perf_counter() - t) * 1000.0
        if score >= case.minimum_similarity:
            kept.append((score, file_id, _candidate_preview(row, score)))
            kept.sort(key=lambda item: (item[0], -item[1]), reverse=True)
            del kept[case.top_k :]
        db_started = time.perf_counter()

    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return {
        "case": asdict(case),
        "anchor": _anchor_preview(anchor),
        "bounded": True,
        "total_elapsed_ms": elapsed_ms,
        "anchor_db_ms": anchor_db_ms,
        "db_read_iteration_ms": db_iter_ms,
        "vector_decode_ms": decode_ms,
        "similarity_ms": similarity_ms,
        "filter_ms": filter_ms,
        "candidate_rows_scanned": scanned,
        "max_candidates": case.max_candidates,
        "result_count": len(kept),
        "malformed_embedding_count": malformed,
        "peak_memory_bytes": peak,
        "results": [item[2] for item in kept],
    }


def write_benchmark_report(results: list[dict[str, Any]], output_dir: Path) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "face_search_benchmark.json"
    md_path = output_dir / "face_search_benchmark.md"
    json_path.write_text(json.dumps({"results": results, "recommendation": benchmark_recommendation(results)}, indent=2, sort_keys=True), encoding="utf-8")
    md_path.write_text(_markdown_report(results), encoding="utf-8")
    return {"json": json_path, "markdown": md_path}


def benchmark_recommendation(results: list[dict[str, Any]]) -> str:
    if not results:
        return "No benchmark results were produced."
    max_elapsed = max(float(row["total_elapsed_ms"]) for row in results)
    max_scanned = max(int(row["candidate_rows_scanned"]) for row in results)
    if max_scanned < 50_000:
        return "Bounded benchmark only. Keep exact search as authoritative baseline; benchmark full-root samples before deciding ANN."
    if max_elapsed > 2_000:
        return "Add a rebuildable FAISS/HNSW cache in a later phase while keeping SQLite authoritative."
    return "Exact search appears sufficient for the tested bounds; keep ANN deferred."


def _load_anchor(db: ReadOnlySQLite, file_id: int) -> dict[str, Any]:
    row = db.fetch_one(
        """
        SELECT f.file_id, f.path AS absolute_path, f.root_name, f.relative_path, f.parent_folder,
               fe.model, fe.embedding, fe.embedding_dim, fe.bbox_json
        FROM face_embeddings fe
        JOIN files f ON f.file_id = fe.file_id
        WHERE f.file_id = ? AND fe.status='face_found' AND fe.embedding IS NOT NULL
        """,
        (file_id,),
    )
    if row is None:
        raise ValueError(f"Anchor file_id={file_id} has no usable face embedding")
    return row


def _candidate_sql(anchor: dict[str, Any], case: FaceSearchBenchmarkCase) -> tuple[str, list[Any]]:
    where = ["fe.status='face_found'", "fe.embedding IS NOT NULL", "fe.model=?", "fe.embedding_dim=?"]
    params: list[Any] = [anchor["model"], anchor["embedding_dim"]]
    if case.root_filters:
        placeholders = ",".join("?" for _ in case.root_filters)
        where.append(f"f.root_name IN ({placeholders})")
        params.extend(case.root_filters)
    params.append(case.max_candidates)
    return (
        f"""
        SELECT f.file_id, f.path AS absolute_path, f.root_name, f.relative_path, f.parent_folder,
               fe.model, fe.embedding, fe.embedding_dim, fe.bbox_json, fe.primary_face_score
        FROM face_embeddings fe
        JOIN files f ON f.file_id = fe.file_id
        WHERE {" AND ".join(where)}
        ORDER BY f.file_id
        LIMIT ?
        """,
        params,
    )


def _family_ids(db: ReadOnlySQLite, file_id: int) -> set[int]:
    if not db.table_exists("asset_family_members"):
        return set()
    rows = db.fetch_all("SELECT asset_family_id FROM asset_family_members WHERE file_id=?", (file_id,))
    return {int(row["asset_family_id"]) for row in rows}


def _has_identity_evidence(db: ReadOnlySQLite, file_id: int) -> bool:
    if not db.table_exists("file_identity_links"):
        return False
    return db.fetch_one("SELECT 1 AS present FROM file_identity_links WHERE file_id=?", (file_id,)) is not None


def _anchor_preview(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "file_id": row["file_id"],
        "root_name": row.get("root_name"),
        "relative_path": row.get("relative_path"),
        "model": row.get("model"),
        "bbox": parse_bbox(row.get("bbox_json")),
    }


def _candidate_preview(row: dict[str, Any], score: float) -> dict[str, Any]:
    return {
        "file_id": row["file_id"],
        "root_name": row.get("root_name"),
        "relative_path": row.get("relative_path"),
        "similarity": score,
        "face_detection_confidence": row.get("primary_face_score"),
        "bbox": parse_bbox(row.get("bbox_json")),
    }


def _markdown_report(results: list[dict[str, Any]]) -> str:
    lines = [
        "# Face Search Benchmark",
        "",
        "Production/fixture SQLite is opened through the read-only adapter. Benchmarks are bounded and do not build ANN indexes.",
        "",
        f"Recommendation: {benchmark_recommendation(results)}",
        "",
        "| case | anchor | scanned | elapsed ms | decode ms | similarity ms | peak bytes | results |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for result in results:
        case = result["case"]
        lines.append(
            f"| {case['label']} | {result['anchor']['file_id']} | {result['candidate_rows_scanned']} | "
            f"{result['total_elapsed_ms']:.2f} | {result['vector_decode_ms']:.2f} | "
            f"{result['similarity_ms']:.2f} | {result['peak_memory_bytes']} | {result['result_count']} |"
        )
    return "\n".join(lines) + "\n"
