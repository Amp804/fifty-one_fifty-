from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from library_manager.config import load_config
from library_manager.tag_audit.schema import LegacyTagAuditProductionWriteQuarantined, setup_tag_audit_schema


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Plan the Tag Gap Auditor schema or apply it only to a fixture/temporary database."
    )
    parser.add_argument("--db-path", required=True, help="SQLite database path.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print and report planned schema statements without applying them.")
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Create only tag_audit_* tables and indexes on a non-production fixture/temporary database.",
    )
    parser.add_argument(
        "--allow-db-path",
        action="store_true",
        help="Allow a reviewed alternate fixture/temporary database path; this never bypasses production quarantine.",
    )
    parser.add_argument(
        "--reports-dir",
        default=str(Path("reports") / "tag_audit_schema"),
        help="Directory for timestamped setup reports.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()
    try:
        result = setup_tag_audit_schema(
            args.db_path,
            apply=args.apply,
            dry_run=args.dry_run or not args.apply,
            allow_db_path=args.allow_db_path,
            expected_db_paths=[config.database.production_path],
            reports_dir=args.reports_dir,
        )
    except LegacyTagAuditProductionWriteQuarantined as exc:
        print(json.dumps(exc.to_dict(), indent=2, sort_keys=True))
        return 2
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
