from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from library_manager.db.readonly import ReadOnlySQLite
from library_manager.file_location import (
    CurrentFileLocationError,
    CurrentFileLocationResolver,
    VerifiedCurrentFileRead,
)
from library_manager.image_io.decode_report import list_decode_failures


@dataclass(frozen=True)
class BrokenFileClassification:
    path: str
    extension: str
    size_bytes: int | None
    category: str
    signature: str
    first_bytes_hex: str
    pillow_ok: bool
    pillow_error: str | None
    opencv_ok: bool | None
    opencv_error: str | None
    notes: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "extension": self.extension,
            "size_bytes": self.size_bytes,
            "category": self.category,
            "signature": self.signature,
            "first_bytes_hex": self.first_bytes_hex,
            "pillow_ok": self.pillow_ok,
            "pillow_error": self.pillow_error,
            "opencv_ok": self.opencv_ok,
            "opencv_error": self.opencv_error,
            "notes": self.notes,
        }


def classify_file(path: str | Path, extension: str | None = None) -> BrokenFileClassification:
    path_obj = Path(path)
    ext = (extension or path_obj.suffix or "").lower()
    notes: list[str] = []
    size = _safe_size(path_obj)
    first = _first_bytes(path_obj)
    first_hex = first.hex()
    signature = signature_name(first)
    pillow_ok, pillow_error = _pillow_decode(path_obj)
    opencv_ok, opencv_error = _opencv_decode(path_obj)
    category = category_from_evidence(ext, size, first, signature, pillow_ok, opencv_ok)
    if ext and signature != "unknown" and not _extension_matches_signature(ext, signature):
        notes.append("Extension does not match detected signature.")
    if pillow_ok is False and opencv_ok is True:
        notes.append("OpenCV decoded but Pillow did not.")
    if pillow_ok is True and opencv_ok is False:
        notes.append("Pillow decoded but OpenCV did not.")
    return BrokenFileClassification(
        path=str(path_obj),
        extension=ext,
        size_bytes=size,
        category=category,
        signature=signature,
        first_bytes_hex=first_hex,
        pillow_ok=pillow_ok,
        pillow_error=pillow_error,
        opencv_ok=opencv_ok,
        opencv_error=opencv_error,
        notes=notes,
    )


def classify_verified_file(
    verified: VerifiedCurrentFileRead,
    extension: str | None = None,
) -> BrokenFileClassification:
    path = verified.location.path
    ext = (extension or path.suffix or "").lower()
    notes: list[str] = []
    size = verified.size_bytes
    first = _first_bytes_handle(verified)
    signature = signature_name(first)
    pillow_ok, pillow_error = _pillow_decode_handle(verified)
    opencv_ok, opencv_error = _opencv_decode_handle(verified)
    category = category_from_evidence(ext, size, first, signature, pillow_ok, opencv_ok)
    if ext and signature != "unknown" and not _extension_matches_signature(ext, signature):
        notes.append("Extension does not match detected signature.")
    if pillow_ok is False and opencv_ok is True:
        notes.append("OpenCV decoded but Pillow did not.")
    if pillow_ok is True and opencv_ok is False:
        notes.append("Pillow decoded but OpenCV did not.")
    return BrokenFileClassification(
        path=str(path),
        extension=ext,
        size_bytes=size,
        category=category,
        signature=signature,
        first_bytes_hex=first.hex(),
        pillow_ok=pillow_ok,
        pillow_error=pillow_error,
        opencv_ok=opencv_ok,
        opencv_error=opencv_error,
        notes=notes,
    )


def category_from_evidence(
    extension: str,
    size: int | None,
    first: bytes,
    signature: str,
    pillow_ok: bool,
    opencv_ok: bool | None,
) -> str:
    if size == 0:
        return "zero_byte"
    if first.lstrip().lower().startswith((b"<!doctype html", b"<html")):
        return "html_or_error_page"
    if extension and signature != "unknown" and not _extension_matches_signature(extension, signature):
        return "extension_mismatch"
    if size is not None and size <= 512:
        return "tiny_file"
    if extension in {".jpg", ".jpeg", ".jfif"} and first.startswith(b"\xff\xd8") and not first.endswith(b"\xff\xd9") and not pillow_ok:
        return "truncated_jpeg"
    if extension == ".webp" and signature == "webp" and not pillow_ok:
        return "corrupt_webp"
    if signature == "unknown" and not pillow_ok:
        return "invalid_signature"
    if pillow_ok != bool(opencv_ok):
        return "decoder_specific"
    if not pillow_ok:
        return "unknown_broken"
    return "decodable"


def signature_name(first: bytes) -> str:
    if first.startswith(b"\xff\xd8"):
        return "jpeg"
    if first.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if first.startswith(b"RIFF") and first[8:12] == b"WEBP":
        return "webp"
    if first.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    if first.startswith(b"BM"):
        return "bmp"
    if len(first) >= 12 and first[4:12] in {b"ftypheic", b"ftypheif", b"ftypmif1", b"ftypmsf1"}:
        return "heif"
    if first.lstrip().lower().startswith((b"<!doctype html", b"<html")):
        return "html"
    return "unknown"


def classify_decode_failure_rows(
    rows: list[dict[str, Any]],
    *,
    location_resolver: CurrentFileLocationResolver,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    out = []
    selected_rows = rows[: limit or len(rows)]
    file_ids = [
        int(row["file_id"])
        for row in selected_rows
        if not isinstance(row.get("file_id"), bool) and str(row.get("file_id") or "").isdigit()
    ]
    batch = location_resolver.resolve_file_ids_with_errors(file_ids)
    for row in selected_rows:
        payload = dict(row)
        try:
            file_id = int(row.get("file_id"))
        except (TypeError, ValueError):
            file_id = -1
        error = batch.errors.get(file_id)
        current = batch.locations.get(file_id)
        if error is not None or current is None:
            exc = error or CurrentFileLocationError("invalid_file_id", "A valid integer file_id is required.")
            payload["broken_file_classification"] = {
                "path": None,
                "extension": str(row.get("extension") or "").lower(),
                "size_bytes": None,
                "category": "current_location_unavailable",
                "signature": "unknown",
                "first_bytes_hex": "",
                "pillow_ok": False,
                "pillow_error": str(exc),
                "opencv_ok": None,
                "opencv_error": None,
                "notes": [f"Current location resolution failed: {exc.code}."],
            }
        else:
            try:
                with location_resolver.open_resolved(current) as verified:
                    classification = classify_verified_file(verified, row.get("extension"))
                payload["broken_file_classification"] = classification.to_dict()
            except CurrentFileLocationError as exc:
                payload["broken_file_classification"] = {
                    "path": None,
                    "extension": str(row.get("extension") or "").lower(),
                    "size_bytes": None,
                    "category": "current_location_unavailable",
                    "signature": "unknown",
                    "first_bytes_hex": "",
                    "pillow_ok": False,
                    "pillow_error": str(exc),
                    "opencv_ok": None,
                    "opencv_error": None,
                    "notes": [f"Verified read failed: {exc.code}."],
                }
        out.append(payload)
    return out


def split_shared_and_face_only(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    shared = [row for row in rows if row.get("failed_all_core_pipelines")]
    face_only = [
        row
        for row in rows
        if row.get("face_status") == "read_error"
        and not row.get("failed_all_core_pipelines")
        and not any(name in (row.get("failed_pipelines") or []) for name in ["siglip", "dino", "pose", "phash", "dhash"])
    ]
    return {"shared_all_core": shared, "face_only": face_only}


def write_broken_file_report(
    db: ReadOnlySQLite,
    output_dir: Path,
    *,
    location_resolver: CurrentFileLocationResolver,
    max_shared: int = 740,
    max_face_only: int = 10,
) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    rows = list_decode_failures(db)
    split = split_shared_and_face_only(rows)
    shared = classify_decode_failure_rows(
        split["shared_all_core"],
        location_resolver=location_resolver,
        limit=max_shared,
    )
    face_only = classify_decode_failure_rows(
        split["face_only"],
        location_resolver=location_resolver,
        limit=max_face_only,
    )
    summary = summarize_classifications(shared, face_only)
    json_path = output_dir / "broken_file_classification.json"
    md_path = output_dir / "broken_file_classification.md"
    json_path.write_text(json.dumps({"summary": summary, "shared_all_core": shared, "face_only": face_only}, indent=2, sort_keys=True, default=str), encoding="utf-8")
    md_path.write_text(markdown_summary(summary), encoding="utf-8")
    return {"json": json_path, "markdown": md_path}


def summarize_classifications(shared: list[dict[str, Any]], face_only: list[dict[str, Any]]) -> dict[str, Any]:
    def counts(rows: list[dict[str, Any]]) -> dict[str, int]:
        counter: Counter[str] = Counter()
        for row in rows:
            counter[row["broken_file_classification"]["category"]] += 1
        return dict(counter.most_common())

    return {
        "shared_all_core_count": len(shared),
        "face_only_count": len(face_only),
        "shared_all_core_categories": counts(shared),
        "face_only_categories": counts(face_only),
    }


def markdown_summary(summary: dict[str, Any]) -> str:
    lines = [
        "# Broken File Classification",
        "",
        "Read-only file inspection. No files were repaired, rewritten, deleted, quarantined, or tombstoned.",
        "",
        f"- Shared all-core inspected: `{summary['shared_all_core_count']}`",
        f"- Face-only inspected: `{summary['face_only_count']}`",
        "",
        "## Shared All-Core Categories",
        "",
    ]
    lines.extend(f"- `{key}`: {value}" for key, value in summary["shared_all_core_categories"].items())
    lines.extend(["", "## Face-Only Categories", ""])
    lines.extend(f"- `{key}`: {value}" for key, value in summary["face_only_categories"].items())
    return "\n".join(lines) + "\n"


def _safe_size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _first_bytes(path: Path, length: int = 64) -> bytes:
    try:
        with path.open("rb") as handle:
            return handle.read(length)
    except OSError:
        return b""


def _pillow_decode(path: Path) -> tuple[bool, str | None]:
    try:
        with Image.open(path) as image:
            ImageOps.exif_transpose(image).load()
        return True, None
    except (UnidentifiedImageError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"[:500]


def _opencv_decode(path: Path) -> tuple[bool | None, str | None]:
    if os.environ.get("LIBRARY_MANAGER_ENABLE_OPENCV_PROBE") != "1":
        return None, "OpenCV probe disabled; set LIBRARY_MANAGER_ENABLE_OPENCV_PROBE=1 to enable."
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception:
        return None, "OpenCV or NumPy is not installed."
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
        if data.size == 0:
            return False, "OpenCV input buffer is empty."
        image = cv2.imdecode(data, cv2.IMREAD_UNCHANGED)
        return image is not None, None if image is not None else "cv2.imdecode returned None."
    except Exception as exc:  # pragma: no cover - defensive optional dependency path
        return False, f"{type(exc).__name__}: {exc}"[:500]


def _first_bytes_handle(verified: VerifiedCurrentFileRead, length: int = 64) -> bytes:
    try:
        verified.handle.seek(0)
        return verified.handle.read(length)
    except (OSError, ValueError):
        return b""


def _pillow_decode_handle(verified: VerifiedCurrentFileRead) -> tuple[bool, str | None]:
    try:
        verified.handle.seek(0)
        with Image.open(verified.handle) as image:
            ImageOps.exif_transpose(image).load()
        return True, None
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        return False, f"{type(exc).__name__}: {exc}"[:500]


def _opencv_decode_handle(verified: VerifiedCurrentFileRead) -> tuple[bool | None, str | None]:
    if os.environ.get("LIBRARY_MANAGER_ENABLE_OPENCV_PROBE") != "1":
        return None, "OpenCV probe disabled; set LIBRARY_MANAGER_ENABLE_OPENCV_PROBE=1 to enable."
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception:
        return None, "OpenCV or NumPy is not installed."
    try:
        verified.handle.seek(0)
        data = np.frombuffer(verified.handle.read(), dtype=np.uint8)
        if data.size == 0:
            return False, "OpenCV input buffer is empty."
        image = cv2.imdecode(data, cv2.IMREAD_UNCHANGED)
        return image is not None, None if image is not None else "cv2.imdecode returned None."
    except Exception as exc:  # pragma: no cover - defensive optional dependency path
        return False, f"{type(exc).__name__}: {exc}"[:500]


def _extension_matches_signature(extension: str, signature: str) -> bool:
    mapping = {
        ".jpg": "jpeg",
        ".jpeg": "jpeg",
        ".jfif": "jpeg",
        ".png": "png",
        ".webp": "webp",
        ".tif": "tiff",
        ".tiff": "tiff",
        ".bmp": "bmp",
        ".heic": "heif",
        ".heif": "heif",
    }
    expected = mapping.get(extension.lower())
    return expected is None or expected == signature
