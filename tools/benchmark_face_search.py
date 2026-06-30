from __future__ import annotations

import json

from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.face_search.benchmark import FaceSearchBenchmarkCase, run_benchmark_case, select_anchor_file_ids, write_benchmark_report


def main() -> None:
    config = load_config()
    db = ReadOnlySQLite(config.database.production_path, query_timeout_ms=120_000)
    anchors = select_anchor_file_ids(db, root_name="ig", limit=2)
    cases: list[FaceSearchBenchmarkCase] = []
    for anchor in anchors:
        cases.extend(
            [
                FaceSearchBenchmarkCase(anchor_file_id=anchor, top_k=10, root_filters=["ig"], max_candidates=5_000, label="ig_top10_5k_cold"),
                FaceSearchBenchmarkCase(
                    anchor_file_id=anchor,
                    top_k=25,
                    root_filters=["ig"],
                    exclude_same_folder=True,
                    exclude_exact_duplicates=True,
                    max_candidates=5_000,
                    label="ig_filters_5k",
                ),
            ]
        )
    results = [run_benchmark_case(db, case) for case in cases]
    paths = write_benchmark_report(results, config.paths.reports_dir / "face_search_benchmark")
    print(json.dumps({"paths": {key: str(value) for key, value in paths.items()}, "case_count": len(results)}, indent=2))


if __name__ == "__main__":
    main()
