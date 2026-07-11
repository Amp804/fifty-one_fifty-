from __future__ import annotations

import copy
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError


SEARCH_EXPORT_FORMATS = frozenset({"json", "csv", "html"})
DEFAULT_THUMBNAIL_SIZE = 256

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


@dataclass(frozen=True)
class SearchThumbnailOptions:
    thumbnail_dir: Path
    size: int = DEFAULT_THUMBNAIL_SIZE

    def normalized(self) -> "SearchThumbnailOptions":
        return SearchThumbnailOptions(
            thumbnail_dir=Path(self.thumbnail_dir),
            size=max(1, int(self.size or DEFAULT_THUMBNAIL_SIZE)),
        )


def build_search_manifest(result: dict[str, Any], *, generated_at: str | None = None) -> dict[str, Any]:
    """Return a JSON-serializable metadata manifest for a read-only search result."""
    manifest = copy.deepcopy(result)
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
        "derivative_thumbnails": False,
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
    thumbnail_options: SearchThumbnailOptions | None = None,
) -> Path:
    """Write a read-only search export to the explicit output path."""
    normalized_format = output_format.lower()
    if normalized_format not in SEARCH_EXPORT_FORMATS:
        raise ValueError(f"Unsupported search export format: {output_format}")
    if thumbnail_options is not None and normalized_format != "html":
        raise ValueError("Thumbnail generation is only supported for HTML search exports")

    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest = build_search_manifest(result, generated_at=generated_at)

    if normalized_format == "json":
        path.write_text(json.dumps(manifest, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    elif normalized_format == "csv":
        _write_csv(path, manifest)
    else:
        if thumbnail_options is not None:
            manifest = attach_search_thumbnails(manifest, report_path=path, options=thumbnail_options)
        path.write_text(search_manifest_to_html(manifest, report_path=path), encoding="utf-8")
    return path


def search_result_to_html(result: dict[str, Any], *, generated_at: str | None = None) -> str:
    return search_manifest_to_html(build_search_manifest(result, generated_at=generated_at))


def search_manifest_to_html(manifest: dict[str, Any], *, report_path: str | Path | None = None) -> str:
    title = f"Search review: {manifest.get('search_id')}"
    thumbnails_enabled = _thumbnails_enabled(manifest)
    rows = "\n".join(
        _html_row(index, item, include_thumbnail=thumbnails_enabled)
        for index, item in enumerate(manifest.get("results") or [], start=1)
    )
    if not rows:
        colspan = 14 if thumbnails_enabled else 13
        rows = f"<tr><td colspan='{colspan}' class='muted'>No result rows returned.</td></tr>"
    parameters = json.dumps(manifest.get("parameters") or {}, indent=2, ensure_ascii=True, sort_keys=True, default=str)
    safety = manifest["export_safety"]
    safety_text = (
        f"metadata_only={str(bool(safety.get('metadata_only'))).lower()}; "
        "images_embedded=false; images_copied=false; "
        f"thumbnails_generated={str(bool(safety.get('thumbnails_generated'))).lower()}; "
        "database_written=false"
    )
    if report_path and safety.get("thumbnail_dir"):
        safety_text += f"; thumbnail_dir={Path(str(safety['thumbnail_dir']))}"
    thumbnail_header = "<th>thumbnail</th>" if thumbnails_enabled else ""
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
        ".thumb img{max-width:160px;max-height:160px;border:1px solid #ccc}.thumb-note{font-size:11px;color:#666}"
        ".warn{color:#8a1f11}"
        "</style></head><body>"
        f"<h1>{_esc(title)}</h1>"
        f"<p class='muted'>{_esc(_report_note(thumbnails_enabled))}</p>"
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
        f"<th>#</th>{thumbnail_header}<th>file_id</th><th>display_path</th><th>root</th><th>relative_path</th>"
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


def attach_search_thumbnails(
    manifest: dict[str, Any],
    *,
    report_path: str | Path,
    options: SearchThumbnailOptions,
) -> dict[str, Any]:
    """Generate local derivative thumbnails for a manifest and attach relative report links."""
    opts = options.normalized()
    report = Path(report_path)
    thumbnail_dir = opts.thumbnail_dir
    thumbnail_dir.mkdir(parents=True, exist_ok=True)

    enriched = copy.deepcopy(manifest)
    safety = dict(enriched.get("export_safety") or {})
    safety.update(
        {
            "metadata_only": False,
            "images_embedded": False,
            "images_copied": False,
            "thumbnails_generated": True,
            "derivative_thumbnails": True,
            "thumbnail_dir": str(thumbnail_dir),
            "thumbnail_size": opts.size,
            "source_images_modified": False,
            "sidecars_written": False,
        }
    )
    enriched["export_safety"] = safety

    results = []
    for index, item in enumerate(enriched.get("results") or [], start=1):
        result_item = dict(item)
        result_item["thumbnail"] = _thumbnail_for_item(result_item, index, report, thumbnail_dir, opts.size)
        results.append(result_item)
    enriched["results"] = results
    return enriched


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


def _html_row(index: int, item: dict[str, Any], *, include_thumbnail: bool) -> str:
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
        f"{_thumbnail_cell(item) if include_thumbnail else ''}"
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


def _thumbnail_for_item(
    item: dict[str, Any],
    index: int,
    report_path: Path,
    thumbnail_dir: Path,
    size: int,
) -> dict[str, Any]:
    source_path = item.get("path")
    thumbnail: dict[str, Any] = {
        "generated": False,
        "source_readonly": True,
        "path": None,
        "relative_path": None,
        "kind": None,
        "fallback_reason": None,
        "error": None,
    }
    if not source_path:
        thumbnail["error"] = "No source path is available for thumbnail generation."
        return thumbnail

    destination = thumbnail_dir / _thumbnail_filename(item, index)
    try:
        with Image.open(Path(str(source_path))) as image:
            image = ImageOps.exif_transpose(image)
            crop, kind, fallback_reason = _thumbnail_source_image(image, item.get("metadata") or {})
            thumb = crop.convert("RGB")
            thumb.thumbnail((size, size))
            thumb.save(destination, "JPEG", quality=85)
    except FileNotFoundError:
        thumbnail["error"] = "Source image not found; source was not modified."
        return thumbnail
    except UnidentifiedImageError as exc:
        thumbnail["error"] = f"Source image could not be decoded: {exc}"
        return thumbnail
    except OSError as exc:
        thumbnail["error"] = f"Source image read failed: {exc}"
        return thumbnail

    thumbnail.update(
        {
            "generated": True,
            "path": str(destination),
            "relative_path": _relative_html_path(report_path, destination),
            "kind": kind,
            "fallback_reason": fallback_reason,
        }
    )
    return thumbnail


def _thumbnail_source_image(image: Image.Image, metadata: dict[str, Any]) -> tuple[Image.Image, str, str | None]:
    bbox = metadata.get("bbox")
    if not bbox:
        return image.copy(), "whole_image", None
    crop_box = _clamped_bbox(image, bbox)
    if crop_box is None:
        return image.copy(), "whole_image", "Invalid bbox; used whole-image thumbnail."
    return image.crop(crop_box), "bbox", None


def _clamped_bbox(image: Image.Image, bbox: Any) -> tuple[int, int, int, int] | None:
    try:
        left = float(bbox["x1"])
        top = float(bbox["y1"])
        right = float(bbox["x2"])
        bottom = float(bbox["y2"])
    except (KeyError, TypeError, ValueError):
        return None
    if right <= left or bottom <= top:
        return None
    width, height = image.size
    clamped_left = max(0, min(int(round(left)), width - 1))
    clamped_top = max(0, min(int(round(top)), height - 1))
    clamped_right = max(0, min(int(round(right)), width))
    clamped_bottom = max(0, min(int(round(bottom)), height))
    if clamped_right <= clamped_left or clamped_bottom <= clamped_top:
        return None
    return clamped_left, clamped_top, clamped_right, clamped_bottom


def _thumbnail_filename(item: dict[str, Any], index: int) -> str:
    metadata = item.get("metadata") or {}
    pieces = ["file", _safe_filename_part(item.get("file_id") or "unknown")]
    region_id = metadata.get("region_id")
    if region_id is not None:
        pieces.extend(["region", _safe_filename_part(region_id)])
    pieces.extend(["row", f"{index:04d}"])
    return "_".join(pieces) + ".jpg"


def _safe_filename_part(value: Any) -> str:
    text = str(value if value is not None else "unknown")
    safe = "".join(char if char.isalnum() or char in ("-", "_") else "_" for char in text)
    safe = safe.strip("._ ")
    return safe or "unknown"


def _relative_html_path(report_path: Path, target_path: Path) -> str:
    relative = os.path.relpath(target_path, start=report_path.parent)
    return relative.replace(os.sep, "/")


def _thumbnails_enabled(manifest: dict[str, Any]) -> bool:
    safety = manifest.get("export_safety") or {}
    return bool(safety.get("thumbnails_generated")) or any(
        (item.get("thumbnail") or {}) for item in manifest.get("results") or []
    )


def _thumbnail_cell(item: dict[str, Any]) -> str:
    thumbnail = item.get("thumbnail") or {}
    if thumbnail.get("generated") and thumbnail.get("relative_path"):
        note = thumbnail.get("kind") or "thumbnail"
        if thumbnail.get("fallback_reason"):
            note = f"{note}; {thumbnail.get('fallback_reason')}"
        return (
            "<td class='thumb'>"
            f"<img src='{_esc(thumbnail.get('relative_path'))}' alt='thumbnail for file {_esc(item.get('file_id'))}'>"
            f"<div class='thumb-note'>{_esc(note)}</div>"
            "</td>"
        )
    message = thumbnail.get("error") or "No generated thumbnail."
    return f"<td class='thumb'><span class='warn'>{_esc(message)}</span></td>"


def _report_note(thumbnails_enabled: bool) -> str:
    if thumbnails_enabled:
        return (
            "Read-only review report with opt-in local derivative thumbnails. "
            "Image tags point only to generated thumbnail files; local source paths are displayed as text."
        )
    return "Read-only metadata report. Local paths are displayed as text only."


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))
