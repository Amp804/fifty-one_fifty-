from __future__ import annotations

import json
from pathlib import Path

from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.image_io.decode_report import list_decode_failures, summarize_decode_failures, write_decode_failure_artifacts


def main() -> None:
    config = load_config()
    db = ReadOnlySQLite(config.database.production_path, query_timeout_ms=120_000)
    rows = list_decode_failures(db)
    output_dir = config.paths.reports_dir / "decode_failures"
    paths = write_decode_failure_artifacts(rows, output_dir)
    summary = summarize_decode_failures(rows)
    print(json.dumps({"summary": summary, "paths": {key: str(value) for key, value in paths.items()}}, indent=2))


if __name__ == "__main__":
    main()
