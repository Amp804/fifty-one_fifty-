from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from library_manager.tag_audit.rules import list_profiles
from library_manager.tag_audit.scanner import AuditRunOptions, run_tag_gap_audit
from library_manager.tag_audit.schema import LegacyTagAuditProductionWriteQuarantined


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the metadata-only Tag Gap Auditor.")
    parser.add_argument("--db-path", required=True, help="SQLite database path.")
    parser.add_argument("--profile", required=True, choices=list_profiles(), help="Audit profile to run.")
    parser.add_argument("--dry-run", action="store_true", help="Do not write proposal rows. This is the default unless --write-proposals is supplied.")
    parser.add_argument(
        "--write-proposals",
        action="store_true",
        help="Write only into tag_audit_* tables on a non-production fixture/temporary database.",
    )
    parser.add_argument("--limit", type=int, help="Maximum file rows to scan.")
    parser.add_argument("--resume-run-key", help="Resume or reuse an existing audit run key without duplicating rows.")
    parser.add_argument("--include-root", action="append", default=[], help="Logical root to include. Repeatable.")
    parser.add_argument("--exclude-root", action="append", default=[], help="Logical root to exclude. Repeatable.")
    parser.add_argument("--include-folder-pattern", action="append", default=[], help="Folder/path token or wildcard to include. Repeatable.")
    parser.add_argument("--exclude-folder-pattern", action="append", default=[], help="Folder/path token or wildcard to exclude. Repeatable.")
    parser.add_argument("--review-weak-folders", action="store_true", help="Include weak-folder-only review candidates.")
    parser.add_argument("--export-html", action="store_true", help="Write an HTML review report.")
    parser.add_argument("--export-csv", action="store_true", help="Write candidate and proposal CSV reports.")
    parser.add_argument("--export-json", action="store_true", help="Write evidence JSON report.")
    parser.add_argument("--output-root", default=str(Path("reports") / "tag_audit"), help="Root directory for run reports.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.dry_run and args.write_proposals:
        raise SystemExit("--dry-run and --write-proposals are mutually exclusive")
    options = AuditRunOptions(
        db_path=args.db_path,
        profile=args.profile,
        dry_run=True if args.dry_run or not args.write_proposals else False,
        write_proposals=args.write_proposals,
        limit=args.limit,
        resume_run_key=args.resume_run_key,
        include_roots=tuple(args.include_root),
        exclude_roots=tuple(args.exclude_root),
        include_folder_patterns=tuple(args.include_folder_pattern),
        exclude_folder_patterns=tuple(args.exclude_folder_pattern),
        review_weak_folders=args.review_weak_folders,
        export_html=args.export_html,
        export_csv=args.export_csv,
        export_json=args.export_json,
        output_root=args.output_root,
    )
    try:
        result = run_tag_gap_audit(options)
    except LegacyTagAuditProductionWriteQuarantined as exc:
        print(json.dumps(exc.to_dict(), indent=2, sort_keys=True))
        return 2
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
