from __future__ import annotations

import csv
from datetime import datetime, timezone
import html
import json
from pathlib import Path
from typing import Any


SEARCH_EXPORT_FORMATS = frozenset({"json", "csv", "html"})

CSV_COLUMNS = (
    "generated_at",
    "search_id",
    "status",
    "read_only",
    "database_written",
    "file_id",
    "display_path",
    "root_id",
    "root_name",
    "relative_path",
    "path",
    "parent_folder",
    "filename",
    "width",
    "height",
    "missing",
    "score",
    "similarity",
    "reason",
    "region_id",
    "region_type",
    "bbox_x1",
    "bbox_y1",
    "bbox_x2",
    "bbox_y2",
    "crop_width",
    "crop_height",
    "region_truncated",
    "usable_for_embedding",
    "source_width",
    "source_height",
    "metadata_json",
)


def build_search_manifest(result: dict[str, Any], *, generated_at: str | None = None) -> dict[str, Any]:
    """Return a JSON-serializable metadata manifest for a read-only search result."""
    manifest = dict(result)
    manifest["manifest_type"] = "library_manager_search_results"
    manifest["manifest_version"] = 1
    manifest["generated_at"] = generated_at or _utc_now()
    manifest["export_safety"] = {
        "metadata_only": True,
        "read_only": bool(result.get("read_only")),
        "database_written": bool(result.get("database_written")),
        "images_embedded": False,
        "images_copied": False,
        "thumbnails_generated": False,
        "source_images_modified": False,
        "sidecars_written": False,
    }
    manifest.setdefault("parameters", {})
    manifest.setdefault("results", [])
    return manifest


def write_search_export(
    result: dict[str, Any],
    output_path: str | Path,
    output_format: str,
    *,
    generated_at: str | None = None,
) -> Path:
    """Write a read-only search export to the explicit output path."""
    normalized_format = output_format.lower()
    if normalized_format not in SEARCH_EXPORT_FORMATS:
        raise ValueError(f"Unsupported search export format: {output_format}")

    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest = build_search_manifest(result, generated_at=generated_at)

    if normalized_format == "json":
        path.write_text(json.dumps(manifest, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    elif normalized_format == "csv":
        _write_csv(path, manifest)
    else:
        path.write_text(search_result_to_html(result, generated_at=manifest["generated_at"]), encoding="utf-8")
    return path


def search_result_to_html(result: dict[str, Any], *, generated_at: str | None = None) -> str:
    manifest = build_search_manifest(result, generated_at=generated_at)
    title = f"Search review: {manifest.get('search_id')}"
    rows = "\n".join(_html_row(index, item) for index, item in enumerate(manifest.get("results") or [], start=1))
    if not rows:
        rows = "<tr><td colspan='13' class='muted'>No result rows returned.</td></tr>"
    parameters = json.dumps(manifest.get("parameters") or {}, indent=2, ensure_ascii=True, sort_keys=True, default=str)
    safety = manifest["export_safety"]
    safety_text = (
        "metadata_only=true; images_embedded=false; images_copied=false; "
        "thumbnails_generated=false; database_written=false"
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{_esc(title)}</title>"
        "<style>"
        "body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#222;line-height:1.35}"
        "h1{font-size:22px;margin:0 0 12px}h2{font-size:16px;margin:22px 0 8px}"
        "table{border-collapse:collapse;width:100%;font-size:12px}"
        "td,th{border:1px solid #ddd;padding:6px;vertical-align:top}"
        "th{background:#f5f5f5;text-align:left;position:sticky;top:0}"
        ".muted{color:#666}.path{font-family:Consolas,monospace;white-space:pre-wrap;word-break:break-word}"
        ".nowrap{white-space:nowrap}pre{background:#f7f7f7;border:1px solid #ddd;padding:10px;overflow:auto}"
        "</style></head><body>"
        f"<h1>{_esc(title)}</h1>"
        "<p class='muted'>Read-only metadata report. Local paths are displayed as text only.</p>"
        "<h2>Run</h2>"
        "<table><tbody>"
        f"<tr><th>generated_at</th><td>{_esc(manifest.get('generated_at'))}</td></tr>"
        f"<tr><th>search_id</th><td>{_esc(manifest.get('search_id'))}</td></tr>"
        f"<tr><th>status</th><td>{_esc(manifest.get('status'))}</td></tr>"
        f"<tr><th>read_only</th><td>{_esc(manifest.get('read_only'))}</td></tr>"
        f"<tr><th>database_written</th><td>{_esc(manifest.get('database_written'))}</td></tr>"
        f"<tr><th>returned</th><td>{_esc(manifest.get('returned'))}</td></tr>"
        f"<tr><th>scanned</th><td>{_esc(manifest.get('scanned'))}</td></tr>"
        f"<tr><th>safety</th><td>{_esc(safety_text)}</td></tr>"
        "</tbody></table>"
        "<h2>Parameters</h2>"
        f"<pre>{_esc(parameters)}</pre>"
        "<h2>Results</h2>"
        "<table><thead><tr>"
        "<th>#</th><th>file_id</th><th>display_path</th><th>root</th><th>relative_path</th>"
        "<th>missing</th><th>score</th><th>similarity</th><th>region</th><th>bbox</th>"
        "<th>crop</th><th>flags</th><th>reason</th>"
        "</tr></thead><tbody>"
        f"{rows}"
        "</tbody></table>"
        f"<script type='application/json' id='search-export-safety'>{_esc(json.dumps(safety, sort_keys=True))}</script>"
        "</body></html>"
    )


def infer_search_export_format(output_path: str | Path, requested_format: str | None) -> str:
    if requested_format:
        return requested_format.lower()
    suffix = Path(output_path).suffix.lower().lstrip(".")
    return suffix if suffix in SEARCH_EXPORT_FORMATS else "json"


def _write_csv(path: Path, manifest: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for item in manifest.get("results") or []:
            writer.writerow(_csv_row(manifest, item))


def _csv_row(manifest: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    metadata = item.get("metadata") or {}
    bbox = metadata.get("bbox") or {}
    return {
        "generated_at": manifest.get("generated_at"),
        "search_id": manifest.get("search_id"),
        "status": manifest.get("status"),
        "read_only": manifest.get("read_only"),
        "database_written": manifest.get("database_written"),
        "file_id": item.get("file_id"),
        "display_path": item.get("display_path"),
        "root_id": item.get("root_id"),
        "root_name": item.get("root_name"),
        "relative_path": item.get("relative_path"),
        "path": item.get("path"),
        "parent_folder": item.get("parent_folder"),
        "filename": item.get("filename"),
        "width": item.get("width"),
        "height": item.get("height"),
        "missing": item.get("missing"),
        "score": item.get("score"),
        "similarity": item.get("similarity"),
        "reason": item.get("reason"),
        "region_id": metadata.get("region_id"),
        "region_type": metadata.get("region_type"),
        "bbox_x1": bbox.get("x1"),
        "bbox_y1": bbox.get("y1"),
        "bbox_x2": bbox.get("x2"),
        "bbox_y2": bbox.get("y2"),
        "crop_width": metadata.get("crop_width"),
        "crop_height": metadata.get("crop_height"),
        "region_truncated": metadata.get("region_truncated"),
        "usable_for_embedding": metadata.get("usable_for_embedding"),
        "source_width": metadata.get("source_width"),
        "source_height": metadata.get("source_height"),
        "metadata_json": json.dumps(metadata, ensure_ascii=True, sort_keys=True, default=str),
    }


def _html_row(index: int, item: dict[str, Any]) -> str:
    metadata = item.get("metadata") or {}
    bbox = metadata.get("bbox") or {}
    bbox_text = ""
    if bbox:
        bbox_text = f"{bbox.get('x1')}, {bbox.get('y1')}, {bbox.get('x2')}, {bbox.get('y2')}"
    crop_text = ""
    if metadata.get("crop_width") is not None or metadata.get("crop_height") is not None:
        crop_text = f"{metadata.get('crop_width', '')} x {metadata.get('crop_height', '')}"
    flags = []
    if metadata.get("region_truncated") is not None:
        flags.append(f"truncated={metadata.get('region_truncated')}")
    if metadata.get("usable_for_embedding") is not None:
        flags.append(f"usable_for_embedding={metadata.get('usable_for_embedding')}")
    return (
        "<tr>"
        f"<td class='nowrap'>{_esc(index)}</td>"
        f"<td class='nowrap'>{_esc(item.get('file_id'))}</td>"
        f"<td><div>{_esc(item.get('display_path'))}</div><div class='muted path'>{_esc(item.get('path'))}</div></td>"
        f"<td>{_esc(item.get('root_name') or item.get('root_id'))}</td>"
        f"<td class='path'>{_esc(item.get('relative_path'))}</td>"
        f"<td>{_esc(item.get('missing'))}</td>"
        f"<td>{_esc(item.get('score'))}</td>"
        f"<td>{_esc(item.get('similarity'))}</td>"
        f"<td>{_esc(metadata.get('region_id'))}<br>{_esc(metadata.get('region_type'))}</td>"
        f"<td>{_esc(bbox_text)}</td>"
        f"<td>{_esc(crop_text)}</td>"
        f"<td>{_esc('; '.join(flags))}</td>"
        f"<td>{_esc(item.get('reason'))}</td>"
        "</tr>"
    )


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))
