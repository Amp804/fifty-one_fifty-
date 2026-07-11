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
REVIEW_DECISION_FIELDS = (
    "keep",
    "reject",
    "duplicate",
    "near_duplicate",
    "wrong_region",
    "bad_bbox",
    "truncated",
    "blurry",
    "watermark",
    "wrong_person",
    "overfiltered",
    "bad_crop",
    "good_crop",
)

ANNOTATION_FIELDS = (
    "nsfw",
    "suggest_tags",
    "remove_tags",
    "identity_aliases",
    "race_ethnicity_tags",
    "body_type_tags",
    "source_notes",
    "correction_notes",
)

ANNOTATION_CHECKBOX_FIELDS = frozenset({"nsfw"})

FOLDER_ANNOTATION_FIELDS = (
    "applies_to_root_id",
    "applies_to_root_name",
    "applies_to_folder_path",
    "apply_to_subfolders",
    "primary_identity_name_or_alias",
    "folder_global_tags",
    "folder_race_ethnicity_tags",
    "folder_aliases",
    "folder_nsfw",
    "folder_notes",
)

FOLDER_ANNOTATION_CHECKBOX_FIELDS = frozenset({"apply_to_subfolders", "folder_nsfw"})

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

REVIEW_EXPORT_COLUMNS = (
    "search_id",
    "report_generated_at",
    "row_index",
    "file_id",
    "display_path",
    "root_id",
    "root_name",
    "relative_path",
    "path",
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
    *(f"decision_{field}" for field in REVIEW_DECISION_FIELDS),
    "selected_decisions",
    "notes",
)

ANNOTATION_REVIEW_EXPORT_COLUMNS = (
    *REVIEW_EXPORT_COLUMNS,
    *ANNOTATION_FIELDS,
    *(f"folder_{field}" for field in FOLDER_ANNOTATION_FIELDS),
    "row_kind",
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
    include_review_controls: bool = False,
    include_annotation_controls: bool = False,
    review_export_name: str | None = None,
) -> Path:
    """Write a read-only search export to the explicit output path."""
    normalized_format = output_format.lower()
    if normalized_format not in SEARCH_EXPORT_FORMATS:
        raise ValueError(f"Unsupported search export format: {output_format}")
    if thumbnail_options is not None and normalized_format != "html":
        raise ValueError("Thumbnail generation is only supported for HTML search exports")
    if include_review_controls and normalized_format != "html":
        raise ValueError("Review controls are only supported for HTML search exports")
    if include_annotation_controls and normalized_format != "html":
        raise ValueError("Annotation controls are only supported for HTML search exports")
    if include_annotation_controls and not include_review_controls:
        raise ValueError("Annotation controls require review controls")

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
        path.write_text(
            search_manifest_to_html(
                manifest,
                report_path=path,
                include_review_controls=include_review_controls,
                include_annotation_controls=include_annotation_controls,
                review_export_name=review_export_name,
            ),
            encoding="utf-8",
        )
    return path


def search_result_to_html(result: dict[str, Any], *, generated_at: str | None = None) -> str:
    return search_manifest_to_html(build_search_manifest(result, generated_at=generated_at))


def search_manifest_to_html(
    manifest: dict[str, Any],
    *,
    report_path: str | Path | None = None,
    include_review_controls: bool = False,
    include_annotation_controls: bool = False,
    review_export_name: str | None = None,
) -> str:
    if include_annotation_controls and not include_review_controls:
        raise ValueError("Annotation controls require review controls")
    title = f"Search review: {manifest.get('search_id')}"
    thumbnails_enabled = _thumbnails_enabled(manifest)
    review_export_base = _review_export_base_name(report_path, review_export_name) if include_review_controls else None
    rows = "\n".join(
        _html_row(
            index,
            item,
            include_thumbnail=thumbnails_enabled,
            include_review_controls=include_review_controls,
            include_annotation_controls=include_annotation_controls,
        )
        for index, item in enumerate(manifest.get("results") or [], start=1)
    )
    if not rows:
        colspan = (
            19
            + (1 if thumbnails_enabled else 0)
            + (1 if include_review_controls else 0)
            + (1 if include_annotation_controls else 0)
        )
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
    if include_review_controls:
        safety_text += "; review_controls=browser_local_only"
    if include_annotation_controls:
        safety_text += "; annotation_controls=browser_local_only"
    thumbnail_header = "<th>thumbnail</th>" if thumbnails_enabled else ""
    review_header = "<th>review</th>" if include_review_controls else ""
    annotation_header = "<th>annotations</th>" if include_annotation_controls else ""
    review_toolbar = _review_toolbar() if include_review_controls else ""
    folder_annotation_section = _folder_annotation_section() if include_annotation_controls else ""
    review_scripts = (
        _review_controls_script(
            manifest,
            review_export_base or "search_review_decisions",
            include_annotation_controls=include_annotation_controls,
        )
        if include_review_controls
        else ""
    )
    review_styles = ""
    if include_review_controls:
        review_styles += (
            ".review-toolbar{display:flex;gap:8px;align-items:center;margin:10px 0 12px;flex-wrap:wrap}"
            ".review-toolbar button{border:1px solid #999;background:#fff;padding:5px 9px;border-radius:4px;cursor:pointer}"
            ".review-toolbar button:hover{background:#f5f5f5}.review-controls{min-width:230px}"
            ".review-grid{display:grid;grid-template-columns:repeat(2,minmax(92px,1fr));gap:3px 8px}"
            ".review-option{white-space:nowrap}.review-notes{margin-top:6px;width:100%;box-sizing:border-box}"
        )
    if include_annotation_controls:
        review_styles += (
            ".annotation-controls{min-width:260px}.annotation-grid{display:grid;grid-template-columns:1fr;gap:5px}"
            ".annotation-field{display:grid;grid-template-columns:110px minmax(120px,1fr);align-items:center;gap:6px}"
            ".annotation-field input[type=text]{width:100%;box-sizing:border-box}"
            ".folder-proposal{border:1px solid #ddd;padding:10px;margin:10px 0 12px}"
            ".folder-grid{display:grid;grid-template-columns:repeat(2,minmax(260px,1fr));gap:8px 12px}"
            ".folder-field{display:grid;grid-template-columns:150px minmax(120px,1fr);align-items:center;gap:6px}"
            ".folder-field input[type=text],.folder-field textarea{width:100%;box-sizing:border-box}"
            ".folder-field-wide{grid-column:1/-1}.folder-field textarea{min-height:54px}"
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
        ".thumb img{max-width:160px;max-height:160px;border:1px solid #ccc}.thumb-note{font-size:11px;color:#666}"
        f"{review_styles}"
        ".warn{color:#8a1f11}"
        "</style></head><body>"
        f"<h1>{_esc(title)}</h1>"
        f"<p class='muted'>{_esc(_report_note(thumbnails_enabled, include_review_controls, include_annotation_controls))}</p>"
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
        f"{review_toolbar}"
        f"{folder_annotation_section}"
        "<table><thead><tr>"
        f"{thumbnail_header}<th>row_index</th><th>file_id</th><th>display_path</th><th>root</th>"
        "<th>score</th><th>similarity</th><th>reason</th>"
        "<th>region_id</th><th>region_type</th><th>bbox_x1</th><th>bbox_y1</th><th>bbox_x2</th><th>bbox_y2</th>"
        "<th>crop_width</th><th>crop_height</th><th>region_truncated</th><th>usable_for_embedding</th>"
        f"<th>source_width</th><th>source_height</th>{review_header}{annotation_header}"
        "</tr></thead><tbody>"
        f"{rows}"
        "</tbody></table>"
        f"<script type='application/json' id='search-export-safety'>{_esc(json.dumps(safety, sort_keys=True))}</script>"
        f"{review_scripts}"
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


def _html_row(
    index: int,
    item: dict[str, Any],
    *,
    include_thumbnail: bool,
    include_review_controls: bool,
    include_annotation_controls: bool,
) -> str:
    metadata = item.get("metadata") or {}
    bbox = metadata.get("bbox") or {}
    return (
        "<tr>"
        f"{_thumbnail_cell(item) if include_thumbnail else ''}"
        f"<td class='nowrap'>{_esc(index)}</td>"
        f"<td class='nowrap'>{_esc(item.get('file_id'))}</td>"
        f"<td><div>{_esc(item.get('display_path'))}</div><div class='muted path'>{_esc(item.get('relative_path'))}</div><div class='muted path'>{_esc(item.get('path'))}</div></td>"
        f"<td>{_esc(item.get('root_name'))}<br><span class='muted'>{_esc(item.get('root_id'))}</span></td>"
        f"<td>{_esc(item.get('score'))}</td>"
        f"<td>{_esc(item.get('similarity'))}</td>"
        f"<td>{_esc(item.get('reason'))}</td>"
        f"<td>{_esc(metadata.get('region_id'))}</td>"
        f"<td>{_esc(metadata.get('region_type'))}</td>"
        f"<td>{_esc(bbox.get('x1'))}</td>"
        f"<td>{_esc(bbox.get('y1'))}</td>"
        f"<td>{_esc(bbox.get('x2'))}</td>"
        f"<td>{_esc(bbox.get('y2'))}</td>"
        f"<td>{_esc(metadata.get('crop_width'))}</td>"
        f"<td>{_esc(metadata.get('crop_height'))}</td>"
        f"<td>{_esc(metadata.get('region_truncated'))}</td>"
        f"<td>{_esc(metadata.get('usable_for_embedding'))}</td>"
        f"<td>{_esc(metadata.get('source_width'))}</td>"
        f"<td>{_esc(metadata.get('source_height'))}</td>"
        f"{_review_cell(index) if include_review_controls else ''}"
        f"{_annotation_cell(index) if include_annotation_controls else ''}"
        "</tr>"
    )


def _review_cell(index: int) -> str:
    options = "".join(
        "<label class='review-option'>"
        f"<input type='checkbox' data-row-index='{_esc(index)}' data-review-field='{_esc(field)}'> "
        f"{_esc(field)}"
        "</label>"
        for field in REVIEW_DECISION_FIELDS
    )
    return (
        f"<td class='review-controls' data-review-row='{_esc(index)}'>"
        f"<div class='review-grid'>{options}</div>"
        f"<input class='review-notes' type='text' data-row-index='{_esc(index)}' data-review-notes "
        "placeholder='notes'>"
        "</td>"
    )


def _annotation_cell(index: int) -> str:
    fields = [
        _annotation_checkbox(index, "nsfw"),
        *(_annotation_text_field(index, field) for field in ANNOTATION_FIELDS if field not in ANNOTATION_CHECKBOX_FIELDS),
    ]
    return (
        f"<td class='annotation-controls' data-annotation-row='{_esc(index)}'>"
        f"<div class='annotation-grid'>{''.join(fields)}</div>"
        "</td>"
    )


def _annotation_checkbox(index: int, field: str) -> str:
    return (
        "<label class='annotation-field'>"
        f"<span>{_esc(field)}</span>"
        f"<input type='checkbox' data-row-index='{_esc(index)}' data-annotation-field='{_esc(field)}'>"
        "</label>"
    )


def _annotation_text_field(index: int, field: str) -> str:
    return (
        "<label class='annotation-field'>"
        f"<span>{_esc(field)}</span>"
        f"<input type='text' data-row-index='{_esc(index)}' data-annotation-field='{_esc(field)}'>"
        "</label>"
    )


def _folder_annotation_section() -> str:
    fields = []
    for field in FOLDER_ANNOTATION_FIELDS:
        if field in FOLDER_ANNOTATION_CHECKBOX_FIELDS:
            fields.append(_folder_checkbox(field))
        elif field == "folder_notes":
            fields.append(_folder_textarea(field))
        else:
            fields.append(_folder_text_field(field))
    return (
        "<section class='folder-proposal' id='folder-annotation-proposal'>"
        "<h3>Folder annotation proposal</h3>"
        f"<div class='folder-grid'>{''.join(fields)}</div>"
        "</section>"
    )


def _folder_text_field(field: str) -> str:
    return (
        "<label class='folder-field'>"
        f"<span>{_esc(field)}</span>"
        f"<input type='text' data-folder-field='{_esc(field)}'>"
        "</label>"
    )


def _folder_checkbox(field: str) -> str:
    return (
        "<label class='folder-field'>"
        f"<span>{_esc(field)}</span>"
        f"<input type='checkbox' data-folder-field='{_esc(field)}'>"
        "</label>"
    )


def _folder_textarea(field: str) -> str:
    return (
        "<label class='folder-field folder-field-wide'>"
        f"<span>{_esc(field)}</span>"
        f"<textarea data-folder-field='{_esc(field)}'></textarea>"
        "</label>"
    )
    return (
        f"<td class='review-controls' data-review-row='{_esc(index)}'>"
        f"<div class='review-grid'>{options}</div>"
        f"<input class='review-notes' type='text' data-row-index='{_esc(index)}' data-review-notes "
        "placeholder='notes'>"
        "</td>"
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


def _report_note(
    thumbnails_enabled: bool,
    review_controls_enabled: bool = False,
    annotation_controls_enabled: bool = False,
) -> str:
    if annotation_controls_enabled and thumbnails_enabled:
        return (
            "Read-only review report with opt-in local derivative thumbnails, browser-side review controls, "
            "and browser-side annotation proposals. Image tags point only to generated thumbnail files; "
            "downloaded decisions and annotations are not database truth."
        )
    if annotation_controls_enabled:
        return (
            "Read-only metadata report with browser-side review controls and annotation proposals. "
            "Downloaded decisions and annotations are not database truth."
        )
    if review_controls_enabled and thumbnails_enabled:
        return (
            "Read-only review report with opt-in local derivative thumbnails and browser-side review controls. "
            "Image tags point only to generated thumbnail files; review decisions download locally and are not database truth."
        )
    if review_controls_enabled:
        return (
            "Read-only metadata report with browser-side review controls. "
            "Review decisions download locally and are not database truth."
        )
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


def _review_toolbar() -> str:
    return (
        "<div class='review-toolbar' id='search-review-controls'>"
        "<button type='button' id='export-review-json'>Export review JSON</button>"
        "<button type='button' id='export-review-csv'>Export review CSV</button>"
        "<button type='button' id='clear-review-decisions'>Clear decisions</button>"
        "</div>"
    )


def _review_controls_script(
    manifest: dict[str, Any],
    review_export_base: str,
    *,
    include_annotation_controls: bool = False,
) -> str:
    rows = [
        _review_export_row(
            manifest,
            item,
            index,
            include_annotation_controls=include_annotation_controls,
        )
        for index, item in enumerate(manifest.get("results") or [], start=1)
    ]
    export_columns = ANNOTATION_REVIEW_EXPORT_COLUMNS if include_annotation_controls else REVIEW_EXPORT_COLUMNS
    annotation_fields = ANNOTATION_FIELDS if include_annotation_controls else ()
    annotation_checkbox_fields = tuple(sorted(ANNOTATION_CHECKBOX_FIELDS)) if include_annotation_controls else ()
    folder_fields = FOLDER_ANNOTATION_FIELDS if include_annotation_controls else ()
    folder_checkbox_fields = tuple(sorted(FOLDER_ANNOTATION_CHECKBOX_FIELDS)) if include_annotation_controls else ()
    context = {
        "manifest_type": "library_manager_search_review_decisions",
        "manifest_version": 1,
        "search_id": manifest.get("search_id"),
        "report_generated_at": manifest.get("generated_at"),
        "review_export_name": review_export_base,
        "storage_key": _review_storage_key(manifest, review_export_base),
    }
    if not include_annotation_controls:
        return _basic_review_controls_script(rows, context)
    context["annotations_enabled"] = True
    annotation_scripts = ""
    annotation_scripts = (
        f"<script type='application/json' id='search-review-annotation-fields'>{_json_for_script(annotation_fields)}</script>"
        f"<script type='application/json' id='search-review-annotation-checkbox-fields'>{_json_for_script(annotation_checkbox_fields)}</script>"
        f"<script type='application/json' id='search-review-folder-fields'>{_json_for_script(folder_fields)}</script>"
        f"<script type='application/json' id='search-review-folder-checkbox-fields'>{_json_for_script(folder_checkbox_fields)}</script>"
    )
    return (
        f"<script type='application/json' id='search-review-context'>{_json_for_script(context)}</script>"
        f"<script type='application/json' id='search-review-rows'>{_json_for_script(rows)}</script>"
        f"<script type='application/json' id='search-review-export-fields'>{_json_for_script(export_columns)}</script>"
        f"<script type='application/json' id='search-review-decision-fields'>{_json_for_script(REVIEW_DECISION_FIELDS)}</script>"
        f"{annotation_scripts}"
        "<script>"
        "(function(){"
        "'use strict';"
        "const context=JSON.parse(document.getElementById('search-review-context').textContent);"
        "const rows=JSON.parse(document.getElementById('search-review-rows').textContent);"
        "const exportFields=JSON.parse(document.getElementById('search-review-export-fields').textContent);"
        "const decisionFields=JSON.parse(document.getElementById('search-review-decision-fields').textContent);"
        "const annotationFields=context.annotations_enabled?JSON.parse(document.getElementById('search-review-annotation-fields').textContent):[];"
        "const annotationCheckboxFields=new Set(context.annotations_enabled?JSON.parse(document.getElementById('search-review-annotation-checkbox-fields').textContent):[]);"
        "const folderFields=context.annotations_enabled?JSON.parse(document.getElementById('search-review-folder-fields').textContent):[];"
        "const folderCheckboxFields=new Set(context.annotations_enabled?JSON.parse(document.getElementById('search-review-folder-checkbox-fields').textContent):[]);"
        "const rowByIndex=new Map(rows.map((row)=>[String(row.row_index),row]));"
        "function controlsFor(rowIndex){"
        "return Array.from(document.querySelectorAll('[data-row-index=\"'+rowIndex+'\"]'));"
        "}"
        "function selectedFields(rowIndex){"
        "return controlsFor(rowIndex)"
        ".filter((input)=>input.hasAttribute('data-review-field')&&input.checked)"
        ".map((input)=>input.getAttribute('data-review-field'));"
        "}"
        "function notesFor(rowIndex){"
        "const input=document.querySelector('[data-row-index=\"'+rowIndex+'\"][data-review-notes]');"
        "return input?input.value.trim():'';"
        "}"
        "function annotationsFor(rowIndex){"
        "const out={};"
        "for(const field of annotationFields){"
        "const input=document.querySelector('[data-row-index=\"'+rowIndex+'\"][data-annotation-field=\"'+field+'\"]');"
        "out[field]=annotationCheckboxFields.has(field)?Boolean(input&&input.checked):(input?input.value.trim():'');"
        "}"
        "return out;"
        "}"
        "function hasAnnotations(annotations){"
        "return Object.values(annotations).some((value)=>value===true||(typeof value==='string'&&value.length>0));"
        "}"
        "function rowHasAnnotation(row){"
        "return annotationFields.some((field)=>row[field]===true||(typeof row[field]==='string'&&row[field].length>0));"
        "}"
        "function decisionRow(row){"
        "const selected=selectedFields(row.row_index);"
        "const annotations=annotationsFor(row.row_index);"
        "const out=Object.assign({},row);"
        "for(const field of decisionFields){out['decision_'+field]=selected.includes(field);}"
        "out.selected_decisions=selected;"
        "out.notes=notesFor(row.row_index);"
        "for(const [field,value] of Object.entries(annotations)){out[field]=value;}"
        "out.row_kind='result_review';"
        "return out;"
        "}"
        "function collectDecisions(){"
        "return rows.map(decisionRow).filter((row)=>row.selected_decisions.length>0||row.notes.length>0||rowHasAnnotation(row));"
        "}"
        "function folderProposal(){"
        "if(!context.annotations_enabled){return null;}"
        "const out={};"
        "for(const field of folderFields){"
        "const input=document.querySelector('[data-folder-field=\"'+field+'\"]');"
        "out[field]=folderCheckboxFields.has(field)?Boolean(input&&input.checked):(input?input.value.trim():'');"
        "}"
        "return Object.values(out).some((value)=>value===true||(typeof value==='string'&&value.length>0))?out:null;"
        "}"
        "function withFolderColumns(row, proposal){"
        "const out=Object.assign({},row);"
        "for(const field of folderFields){out['folder_'+field]=proposal?proposal[field]:'';}"
        "if(!out.row_kind){out.row_kind='result_review';}"
        "return out;"
        "}"
        "function folderOnlyCsvRow(proposal){"
        "const out={row_kind:'folder_annotation_proposal',search_id:context.search_id,report_generated_at:context.report_generated_at};"
        "for(const field of annotationFields){out[field]=annotationCheckboxFields.has(field)?false:'';}"
        "for(const field of decisionFields){out['decision_'+field]=false;}"
        "out.selected_decisions=[];out.notes='';"
        "for(const field of folderFields){out['folder_'+field]=proposal?proposal[field]:'';}"
        "return out;"
        "}"
        "function reviewPayload(){"
        "const decisions=collectDecisions();"
        "const proposal=folderProposal();"
        "return {manifest_type:context.manifest_type,manifest_version:context.manifest_version,"
        "search_id:context.search_id,report_generated_at:context.report_generated_at,"
        "review_exported_at:new Date().toISOString(),decision_count:decisions.length,decisions:decisions,"
        "folder_annotation_proposal:proposal};"
        "}"
        "function csvEscape(value){"
        "if(value===null||value===undefined){return '';}"
        "const text=Array.isArray(value)?value.join('|'):String(value);"
        "return /[\",\\r\\n]/.test(text)?'\"'+text.replace(/\"/g,'\"\"')+'\"':text;"
        "}"
        "function toCsv(rowsForExport){"
        "const lines=[exportFields.join(',')];"
        "for(const row of rowsForExport){lines.push(exportFields.map((field)=>csvEscape(row[field])).join(','));}"
        "return lines.join('\\r\\n')+'\\r\\n';"
        "}"
        "function downloadText(filename,text,type){"
        "const blob=new Blob([text],{type:type});"
        "const url=URL.createObjectURL(blob);"
        "const link=document.createElement('a');"
        "link.href=url;link.download=filename;document.body.appendChild(link);link.click();link.remove();"
        "setTimeout(()=>URL.revokeObjectURL(url),0);"
        "}"
        "function exportReviewJson(){"
        "downloadText(context.review_export_name+'.json',JSON.stringify(reviewPayload(),null,2)+'\\n','application/json');"
        "}"
        "function exportReviewCsv(){"
        "const proposal=folderProposal();"
        "let rowsForExport=collectDecisions().map((row)=>withFolderColumns(row,proposal));"
        "if(rowsForExport.length===0&&proposal){rowsForExport=[folderOnlyCsvRow(proposal)];}"
        "downloadText(context.review_export_name+'.csv',toCsv(rowsForExport),'text/csv');"
        "}"
        "function currentState(){"
        "const state={rows:{},folder_annotation_proposal:folderProposal()};"
        "for(const row of rows){const selected=selectedFields(row.row_index);const notes=notesFor(row.row_index);"
        "const annotations=annotationsFor(row.row_index);"
        "if(selected.length>0||notes.length>0||hasAnnotations(annotations)){state.rows[row.row_index]={selected_decisions:selected,notes:notes,annotations:annotations};}}"
        "return state;"
        "}"
        "function saveState(){"
        "try{window.localStorage.setItem(context.storage_key,JSON.stringify(currentState()));}catch(error){}"
        "}"
        "function restoreState(){"
        "let state={};"
        "try{state=JSON.parse(window.localStorage.getItem(context.storage_key)||'{}')||{};}catch(error){state={};}"
        "const rowState=state.rows||state;"
        "for(const [rowIndex,decision] of Object.entries(rowState)){"
        "if(!rowByIndex.has(String(rowIndex))){continue;}"
        "const selected=new Set(decision.selected_decisions||[]);"
        "const annotations=decision.annotations||{};"
        "for(const input of controlsFor(rowIndex)){"
        "if(input.hasAttribute('data-review-field')){input.checked=selected.has(input.getAttribute('data-review-field'));}"
        "if(input.hasAttribute('data-review-notes')){input.value=decision.notes||'';}"
        "if(input.hasAttribute('data-annotation-field')){const field=input.getAttribute('data-annotation-field');"
        "if(annotationCheckboxFields.has(field)){input.checked=Boolean(annotations[field]);}else{input.value=annotations[field]||'';}}"
        "}"
        "}"
        "const proposal=state.folder_annotation_proposal||{};"
        "for(const input of document.querySelectorAll('[data-folder-field]')){const field=input.getAttribute('data-folder-field');"
        "if(folderCheckboxFields.has(field)){input.checked=Boolean(proposal[field]);}else{input.value=proposal[field]||'';}}"
        "}"
        "function clearDecisions(){"
        "for(const input of document.querySelectorAll('[data-review-field]')){input.checked=false;}"
        "for(const input of document.querySelectorAll('[data-review-notes]')){input.value='';}"
        "for(const input of document.querySelectorAll('[data-annotation-field]')){if(input.type==='checkbox'){input.checked=false;}else{input.value='';}}"
        "for(const input of document.querySelectorAll('[data-folder-field]')){if(input.type==='checkbox'){input.checked=false;}else{input.value='';}}"
        "try{window.localStorage.removeItem(context.storage_key);}catch(error){}"
        "}"
        "document.getElementById('export-review-json').addEventListener('click',exportReviewJson);"
        "document.getElementById('export-review-csv').addEventListener('click',exportReviewCsv);"
        "document.getElementById('clear-review-decisions').addEventListener('click',clearDecisions);"
        "document.addEventListener('change',(event)=>{if(event.target.matches('[data-review-field]')){saveState();}});"
        "document.addEventListener('change',(event)=>{if(event.target.matches('[data-annotation-field]')){saveState();}});"
        "document.addEventListener('change',(event)=>{if(event.target.matches('[data-folder-field]')){saveState();}});"
        "document.addEventListener('input',(event)=>{if(event.target.matches('[data-review-notes]')){saveState();}});"
        "document.addEventListener('input',(event)=>{if(event.target.matches('[data-annotation-field]')){saveState();}});"
        "document.addEventListener('input',(event)=>{if(event.target.matches('[data-folder-field]')){saveState();}});"
        "restoreState();"
        "})();"
        "</script>"
    )


def _basic_review_controls_script(rows: list[dict[str, Any]], context: dict[str, Any]) -> str:
    return (
        f"<script type='application/json' id='search-review-context'>{_json_for_script(context)}</script>"
        f"<script type='application/json' id='search-review-rows'>{_json_for_script(rows)}</script>"
        f"<script type='application/json' id='search-review-export-fields'>{_json_for_script(REVIEW_EXPORT_COLUMNS)}</script>"
        f"<script type='application/json' id='search-review-decision-fields'>{_json_for_script(REVIEW_DECISION_FIELDS)}</script>"
        "<script>"
        "(function(){"
        "'use strict';"
        "const context=JSON.parse(document.getElementById('search-review-context').textContent);"
        "const rows=JSON.parse(document.getElementById('search-review-rows').textContent);"
        "const exportFields=JSON.parse(document.getElementById('search-review-export-fields').textContent);"
        "const decisionFields=JSON.parse(document.getElementById('search-review-decision-fields').textContent);"
        "const rowByIndex=new Map(rows.map((row)=>[String(row.row_index),row]));"
        "function controlsFor(rowIndex){"
        "return Array.from(document.querySelectorAll('[data-row-index=\"'+rowIndex+'\"]'));"
        "}"
        "function selectedFields(rowIndex){"
        "return controlsFor(rowIndex)"
        ".filter((input)=>input.hasAttribute('data-review-field')&&input.checked)"
        ".map((input)=>input.getAttribute('data-review-field'));"
        "}"
        "function notesFor(rowIndex){"
        "const input=document.querySelector('[data-row-index=\"'+rowIndex+'\"][data-review-notes]');"
        "return input?input.value.trim():'';"
        "}"
        "function decisionRow(row){"
        "const selected=selectedFields(row.row_index);"
        "const out=Object.assign({},row);"
        "for(const field of decisionFields){out['decision_'+field]=selected.includes(field);}"
        "out.selected_decisions=selected;"
        "out.notes=notesFor(row.row_index);"
        "return out;"
        "}"
        "function collectDecisions(){"
        "return rows.map(decisionRow).filter((row)=>row.selected_decisions.length>0||row.notes.length>0);"
        "}"
        "function reviewPayload(){"
        "const decisions=collectDecisions();"
        "return {manifest_type:context.manifest_type,manifest_version:context.manifest_version,"
        "search_id:context.search_id,report_generated_at:context.report_generated_at,"
        "review_exported_at:new Date().toISOString(),decision_count:decisions.length,decisions:decisions};"
        "}"
        "function csvEscape(value){"
        "if(value===null||value===undefined){return '';}"
        "const text=Array.isArray(value)?value.join('|'):String(value);"
        "return /[\",\\r\\n]/.test(text)?'\"'+text.replace(/\"/g,'\"\"')+'\"':text;"
        "}"
        "function toCsv(rowsForExport){"
        "const lines=[exportFields.join(',')];"
        "for(const row of rowsForExport){lines.push(exportFields.map((field)=>csvEscape(row[field])).join(','));}"
        "return lines.join('\\r\\n')+'\\r\\n';"
        "}"
        "function downloadText(filename,text,type){"
        "const blob=new Blob([text],{type:type});"
        "const url=URL.createObjectURL(blob);"
        "const link=document.createElement('a');"
        "link.href=url;link.download=filename;document.body.appendChild(link);link.click();link.remove();"
        "setTimeout(()=>URL.revokeObjectURL(url),0);"
        "}"
        "function exportReviewJson(){"
        "downloadText(context.review_export_name+'.json',JSON.stringify(reviewPayload(),null,2)+'\\n','application/json');"
        "}"
        "function exportReviewCsv(){"
        "downloadText(context.review_export_name+'.csv',toCsv(collectDecisions()),'text/csv');"
        "}"
        "function currentState(){"
        "const state={};"
        "for(const row of rows){const selected=selectedFields(row.row_index);const notes=notesFor(row.row_index);"
        "if(selected.length>0||notes.length>0){state[row.row_index]={selected_decisions:selected,notes:notes};}}"
        "return state;"
        "}"
        "function saveState(){"
        "try{window.localStorage.setItem(context.storage_key,JSON.stringify(currentState()));}catch(error){}"
        "}"
        "function restoreState(){"
        "let state={};"
        "try{state=JSON.parse(window.localStorage.getItem(context.storage_key)||'{}')||{};}catch(error){state={};}"
        "for(const [rowIndex,decision] of Object.entries(state)){"
        "if(!rowByIndex.has(String(rowIndex))){continue;}"
        "const selected=new Set(decision.selected_decisions||[]);"
        "for(const input of controlsFor(rowIndex)){"
        "if(input.hasAttribute('data-review-field')){input.checked=selected.has(input.getAttribute('data-review-field'));}"
        "if(input.hasAttribute('data-review-notes')){input.value=decision.notes||'';}"
        "}"
        "}"
        "}"
        "function clearDecisions(){"
        "for(const input of document.querySelectorAll('[data-review-field]')){input.checked=false;}"
        "for(const input of document.querySelectorAll('[data-review-notes]')){input.value='';}"
        "try{window.localStorage.removeItem(context.storage_key);}catch(error){}"
        "}"
        "document.getElementById('export-review-json').addEventListener('click',exportReviewJson);"
        "document.getElementById('export-review-csv').addEventListener('click',exportReviewCsv);"
        "document.getElementById('clear-review-decisions').addEventListener('click',clearDecisions);"
        "document.addEventListener('change',(event)=>{if(event.target.matches('[data-review-field]')){saveState();}});"
        "document.addEventListener('input',(event)=>{if(event.target.matches('[data-review-notes]')){saveState();}});"
        "restoreState();"
        "})();"
        "</script>"
    )


def _review_export_row(
    manifest: dict[str, Any],
    item: dict[str, Any],
    index: int,
    *,
    include_annotation_controls: bool = False,
) -> dict[str, Any]:
    metadata = item.get("metadata") or {}
    bbox = metadata.get("bbox") or {}
    row = {
        "search_id": manifest.get("search_id"),
        "report_generated_at": manifest.get("generated_at"),
        "row_index": index,
        "file_id": item.get("file_id"),
        "display_path": item.get("display_path"),
        "root_id": item.get("root_id"),
        "root_name": item.get("root_name"),
        "relative_path": item.get("relative_path"),
        "path": item.get("path"),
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
        "selected_decisions": [],
        "notes": "",
    }
    for field in REVIEW_DECISION_FIELDS:
        row[f"decision_{field}"] = False
    if include_annotation_controls:
        for field in ANNOTATION_FIELDS:
            row[field] = False if field in ANNOTATION_CHECKBOX_FIELDS else ""
        row["row_kind"] = "result_review"
    return row


def _review_export_base_name(report_path: str | Path | None, requested_name: str | None) -> str:
    if requested_name:
        base = Path(requested_name).name
    elif report_path:
        stem = Path(report_path).stem
        base = f"{stem}_review_decisions" if stem else "search_review_decisions"
    else:
        base = "search_review_decisions"
    lower = base.lower()
    for suffix in (".json", ".csv"):
        if lower.endswith(suffix):
            base = base[: -len(suffix)]
            break
    safe = "".join(char if char.isalnum() or char in ("-", "_", ".") else "_" for char in base).strip("._")
    return safe or "search_review_decisions"


def _review_storage_key(manifest: dict[str, Any], review_export_base: str) -> str:
    search_id = _safe_filename_part(manifest.get("search_id") or "search")
    generated_at = _safe_filename_part(manifest.get("generated_at") or "unknown")
    return f"library_manager_search_review:{search_id}:{review_export_base}:{generated_at}"


def _json_for_script(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=True, sort_keys=True, default=str)
    return (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
