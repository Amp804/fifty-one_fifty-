from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.tag_audit.reports import write_run_reports
from library_manager.tag_audit.scanner import load_run_candidates


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Export review reports for an existing Tag Gap Auditor run.")
    parser.add_argument("--db-path", required=True, help="SQLite database path.")
    parser.add_argument("--run-key", required=True, help="Existing tag_audit_runs.run_key.")
    parser.add_argument("--export-html", action="store_true", help="Write an HTML review report.")
    parser.add_argument("--export-csv", action="store_true", help="Write candidate and proposal CSV reports.")
    parser.add_argument("--export-json", action="store_true", help="Write evidence JSON report.")
    parser.add_argument("--output-root", default=str(Path("reports") / "tag_audit"), help="Root directory for run reports.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    export_html = args.export_html or not (args.export_html or args.export_csv or args.export_json)
    export_csv = args.export_csv or not (args.export_html or args.export_csv or args.export_json)
    export_json = args.export_json or not (args.export_html or args.export_csv or args.export_json)
    db = ReadOnlySQLite(args.db_path)
    candidates = load_run_candidates(db, args.run_key)
    paths = write_run_reports(
        candidates,
        Path(args.output_root) / args.run_key,
        run_key=args.run_key,
        export_html=export_html,
        export_csv=export_csv,
        export_json=export_json,
    )
    print(
        json.dumps(
            {
                "run_key": args.run_key,
                "candidate_count": len(candidates),
                "proposal_count": sum(len(candidate.proposals) for candidate in candidates),
                "paths": {key: str(value) for key, value in paths.items()},
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
