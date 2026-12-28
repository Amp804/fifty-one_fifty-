"""Bounded, read-only metadata assessment. Keep its output outside source control."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time

from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.metadata_discovery import bounded_sample, extract_batch, summarize


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Existing read-only library configuration")
    parser.add_argument("--output", type=Path, required=True, help="Private aggregate report path")
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--exiftool")
    parser.add_argument("--known-tagged", action="append", type=Path, default=[],
                        help="Optional known tagged image; may be repeated")
    args = parser.parse_args()
    config = load_config(args.config)
    roots = [root.path for root in config.library_roots if root.enabled]
    paths, walk = bounded_sample(roots, limit=args.limit, known_tagged=args.known_tagged)
    if not paths: raise SystemExit("No images found in the bounded configured-root sample")
    catalog_count = None
    if config.database.production_path.is_file():
        try:
            row = ReadOnlySQLite(config.database.production_path, query_timeout_ms=15_000).fetch_one("SELECT count(*) AS n FROM files")
            catalog_count = int(row["n"]) if row else None
        except Exception:
            pass
    started = time.monotonic()
    records = []
    for offset in range(0, len(paths), 64):
        records.extend(extract_batch(paths[offset:offset + 64], exiftool=args.exiftool))
    report = summarize(records, time.monotonic() - started, catalog_count=catalog_count)
    report["bounded_walk"] = walk
    report["sampling_note"] = "Capped breadth-first traversal, balanced across observed roots and formats; not a random full-catalog sample."
    report["known_tagged_supplied"] = len(args.known_tagged)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(f"Read-only assessment: {len(records)} images; {report['files_per_second']} files/second. Private report: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
