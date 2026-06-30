from __future__ import annotations

from collections import Counter, defaultdict
import csv
import html
import json
from pathlib import Path
import re
from typing import Any

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.db.repositories import display_path


SPECIAL_PATH_RE = re.compile(r"[^ -~]")


DECODE_FAILURE_SQL = """
SELECT f.file_id, f.root_name, f.relative_path, f.path AS absolute_path, f.extension,
       f.size_bytes, f.width, f.height, f.read_error,
       fe.status AS face_status, fe.error AS face_error,
       ie.status AS siglip_status, ie.error AS siglip_error,
       fve.status AS dino_status, fve.error_message AS dino_error,
       pfr.status AS pose_status, pfr.error_message AS pose_error,
       ph.status AS phash_status, ph.error AS phash_error,
       dh.status AS dhash_status, dh.error AS dhash_error,
       af.asset_family_id, af.family_type, af.family_key
FROM files f
LEFT JOIN face_embeddings fe ON fe.file_id=f.file_id
LEFT JOIN image_embeddings ie ON ie.file_id=f.file_id AND ie.model='google/siglip2-so400m-patch14-384'
LEFT JOIN file_visual_embeddings fve ON fve.file_id=f.file_id AND fve.target_type='full_image'
LEFT JOIN person_pose_file_runs pfr ON pfr.file_id=f.file_id
LEFT JOIN perceptual_hashes ph ON ph.file_id=f.file_id AND ph.algorithm='phash64'
LEFT JOIN perceptual_hashes dh ON dh.file_id=f.file_id AND dh.algorithm='dhash64'
LEFT JOIN asset_family_members afm ON afm.file_id=f.file_id
LEFT JOIN asset_families af ON af.asset_family_id=afm.asset_family_id
WHERE fe.status='read_error'
   OR ie.status='read_error'
   OR fve.status='read_error'
   OR pfr.status='read_error'
   OR ph.status='decode_error'
   OR dh.status='decode_error'
ORDER BY f.file_id
"""


def list_decode_failures(db: ReadOnlySQLite, limit: int | None = None) -> list[dict[str, Any]]:
    rows = db.fetch_all(DECODE_FAILURE_SQL, limit=limit)
    for row in rows:
        row["display_path"] = display_path(row.get("root_name"), row.get("relative_path"), row.get("absolute_path"))
        text = f"{row.get('relative_path') or ''}{row.get('absolute_path') or ''}"
        row["unicode_or_special_path"] = bool(SPECIAL_PATH_RE.search(text))
        row["failed_pipelines"] = failed_pipelines(row)
        row["failed_all_core_pipelines"] = all(
            name in row["failed_pipelines"]
            for name in ["face", "siglip", "dino", "pose", "phash", "dhash"]
        )
    return rows


def failed_pipelines(row: dict[str, Any]) -> list[str]:
    failed = []
    if row.get("face_status") == "read_error":
        failed.append("face")
    if row.get("siglip_status") == "read_error":
        failed.append("siglip")
    if row.get("dino_status") == "read_error":
        failed.append("dino")
    if row.get("pose_status") == "read_error":
        failed.append("pose")
    if row.get("phash_status") == "decode_error":
        failed.append("phash")
    if row.get("dhash_status") == "decode_error":
        failed.append("dhash")
    return failed


def summarize_decode_failures(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_extension: Counter[str] = Counter()
    by_root: Counter[str] = Counter()
    by_pipeline: Counter[str] = Counter()
    by_status: Counter[str] = Counter()
    by_error: Counter[str] = Counter()
    all_core = 0
    heic_heif = 0
    special = 0
    for row in rows:
        by_extension[str(row.get("extension") or "<none>").lower()] += 1
        by_root[str(row.get("root_name") or "<none>")] += 1
        if str(row.get("extension") or "").lower() in {".heic", ".heif"}:
            heic_heif += 1
        if row.get("unicode_or_special_path"):
            special += 1
        if row.get("failed_all_core_pipelines"):
            all_core += 1
        for pipeline in row.get("failed_pipelines") or []:
            by_pipeline[pipeline] += 1
        for key in ["face_status", "siglip_status", "dino_status", "pose_status", "phash_status", "dhash_status"]:
            if row.get(key):
                by_status[f"{key}:{row[key]}"] += 1
        for key in ["face_error", "siglip_error", "dino_error", "pose_error", "phash_error", "dhash_error", "read_error"]:
            value = row.get(key)
            if value:
                by_error[str(value)[:180]] += 1
    return {
        "total_failure_rows": len(rows),
        "failed_all_core_pipelines": all_core,
        "heic_or_heif_failures": heic_heif,
        "unicode_or_special_path_count": special,
        "by_extension": dict(by_extension.most_common()),
        "by_root": dict(by_root.most_common()),
        "by_pipeline": dict(by_pipeline.most_common()),
        "by_status": dict(by_status.most_common()),
        "top_error_text": dict(by_error.most_common(20)),
    }


def write_decode_failure_artifacts(rows: list[dict[str, Any]], output_dir: Path) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / "decode_failures.csv"
    json_path = output_dir / "decode_failures_summary.json"
    html_path = output_dir / "decode_failures.html"
    md_path = output_dir / "decode_failures_report.md"
    summary = summarize_decode_failures(rows)

    fieldnames = sorted({key for row in rows for key in row.keys()})
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    json_path.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    html_path.write_text(_html_report(rows[:500], summary), encoding="utf-8")
    md_path.write_text(_markdown_report(summary), encoding="utf-8")
    return {"csv": csv_path, "summary_json": json_path, "html": html_path, "markdown": md_path}


def _markdown_report(summary: dict[str, Any]) -> str:
    lines = [
        "# Decode Failure Report",
        "",
        "Production data was inspected read-only. No retries or model inference were run.",
        "",
        f"- Total failure rows: `{summary['total_failure_rows']}`",
        f"- Failed all core pipelines: `{summary['failed_all_core_pipelines']}`",
        f"- HEIC/HEIF failures: `{summary['heic_or_heif_failures']}`",
        f"- Unicode/special-character paths: `{summary['unicode_or_special_path_count']}`",
        "",
        "## By Extension",
        "",
    ]
    lines.extend(f"- `{key}`: {value}" for key, value in summary["by_extension"].items())
    lines.extend(["", "## By Root", ""])
    lines.extend(f"- `{key}`: {value}" for key, value in summary["by_root"].items())
    lines.extend(["", "## By Pipeline", ""])
    lines.extend(f"- `{key}`: {value}" for key, value in summary["by_pipeline"].items())
    return "\n".join(lines) + "\n"


def _html_report(rows: list[dict[str, Any]], summary: dict[str, Any]) -> str:
    items = []
    for row in rows:
        items.append(
            "<tr>"
            f"<td>{html.escape(str(row.get('file_id')))}</td>"
            f"<td>{html.escape(str(row.get('extension')))}</td>"
            f"<td>{html.escape(str(row.get('root_name')))}</td>"
            f"<td>{html.escape(str(row.get('relative_path')))}</td>"
            f"<td>{html.escape(', '.join(row.get('failed_pipelines') or []))}</td>"
            f"<td>{html.escape(str(row.get('size_bytes')))}</td>"
            "</tr>"
        )
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Decode failures</title>"
        "<style>body{font-family:Segoe UI,Arial,sans-serif;margin:24px}"
        "table{border-collapse:collapse;width:100%;font-size:12px}"
        "td,th{border:1px solid #ddd;padding:4px;vertical-align:top}"
        "th{background:#f2f2f2}</style></head><body>"
        "<h1>Decode failures</h1>"
        f"<p>Total: {summary['total_failure_rows']} | failed all core: {summary['failed_all_core_pipelines']}</p>"
        "<table><thead><tr><th>file_id</th><th>ext</th><th>root</th><th>relative path</th><th>pipelines</th><th>bytes</th></tr></thead>"
        "<tbody>"
        + "\n".join(items)
        + "</tbody></table></body></html>"
    )

