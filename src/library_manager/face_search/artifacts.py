from __future__ import annotations

import os
from pathlib import Path
import tempfile
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from library_manager.file_location import (
    CurrentFileLocationError,
    CurrentFileLocationResolver,
    ResolvedCurrentFileLocation,
)


THUMBNAIL_SIZE = (220, 220)


def attach_review_artifacts(
    result: dict[str, Any],
    output_dir: Path,
    *,
    location_resolver: CurrentFileLocationResolver | None = None,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    image_dir = output_dir / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    enriched = dict(result)
    anchor = dict(result.get("anchor") or {})
    source_items = [anchor, *(dict(item) for item in result.get("candidates") or [])]
    locations: dict[int, ResolvedCurrentFileLocation] = {}
    location_errors: dict[int, CurrentFileLocationError] = {}
    if location_resolver is not None:
        file_ids = [file_id for item in source_items if (file_id := _optional_file_id(item.get("file_id"))) is not None]
        batch = location_resolver.resolve_file_ids_with_errors(file_ids)
        locations = dict(batch.locations)
        location_errors = dict(batch.errors)
    anchor["review_artifacts"] = _artifacts_for_item(
        anchor,
        image_dir,
        "anchor",
        location_resolver=location_resolver,
        resolved_location=locations.get(_optional_file_id(anchor.get("file_id"))),
        resolution_error=location_errors.get(_optional_file_id(anchor.get("file_id"))),
    )
    enriched["anchor"] = anchor
    candidates = []
    for item in result.get("candidates") or []:
        candidate = dict(item)
        candidate["review_artifacts"] = _artifacts_for_item(
            candidate,
            image_dir,
            f"candidate_{candidate.get('file_id')}",
            location_resolver=location_resolver,
            resolved_location=locations.get(_optional_file_id(candidate.get("file_id"))),
            resolution_error=location_errors.get(_optional_file_id(candidate.get("file_id"))),
        )
        candidates.append(candidate)
    enriched["candidates"] = candidates
    enriched["artifact_dir"] = str(output_dir)
    return enriched


def _artifacts_for_item(
    item: dict[str, Any],
    image_dir: Path,
    prefix: str,
    *,
    location_resolver: CurrentFileLocationResolver | None,
    resolved_location: ResolvedCurrentFileLocation | None,
    resolution_error: CurrentFileLocationError | None,
) -> dict[str, Any]:
    file_id = item.get("file_id") or prefix
    bbox = item.get("face_bounding_box") or item.get("bbox")
    artifacts: dict[str, Any] = {
        "source_readonly": True,
        "thumbnail_path": None,
        "face_crop_path": None,
        "error": None,
    }
    if location_resolver is None:
        artifacts["error"] = "Current file-location resolution is unavailable."
        return artifacts
    if resolution_error is not None:
        artifacts["error"] = f"Current source location is unavailable: {resolution_error}"
        return artifacts
    if resolved_location is None:
        artifacts["error"] = "Current source location is unavailable: a valid file_id is required."
        return artifacts
    thumb_path = image_dir / f"{file_id}_thumb.jpg"
    crop_path = image_dir / f"{file_id}_face.jpg"
    temp_paths: list[tuple[Path, Path]] = []
    published_paths: list[Path] = []
    try:
        temp_thumb = _temporary_artifact(thumb_path)
        temp_paths.append((temp_thumb, thumb_path))
        with location_resolver.open_resolved(resolved_location) as verified:
            with Image.open(verified.handle) as image:
                image = ImageOps.exif_transpose(image)
                thumb = image.convert("RGB")
                thumb.thumbnail(THUMBNAIL_SIZE)
                thumb.save(temp_thumb, "JPEG", quality=85)
                if bbox and len(bbox) == 4:
                    temp_crop = _temporary_artifact(crop_path)
                    temp_paths.append((temp_crop, crop_path))
                    crop = _crop_bbox(image, bbox).convert("RGB")
                    crop.thumbnail(THUMBNAIL_SIZE)
                    crop.save(temp_crop, "JPEG", quality=85)
        for temporary, destination in temp_paths:
            os.replace(temporary, destination)
            published_paths.append(destination)
        artifacts["thumbnail_path"] = str(thumb_path)
        if len(temp_paths) > 1:
            artifacts["face_crop_path"] = str(crop_path)
        temp_paths.clear()
    except CurrentFileLocationError as exc:
        artifacts["error"] = f"Current source location is unavailable: {exc}"
    except FileNotFoundError:
        artifacts["error"] = "Source image not found; source was not modified."
    except UnidentifiedImageError as exc:
        artifacts["error"] = f"Source image could not be decoded: {exc}"
    except OSError as exc:
        artifacts["error"] = f"Source image read failed: {exc}"
    finally:
        for temporary, _ in temp_paths:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        if artifacts["error"] is not None:
            for published in published_paths:
                try:
                    published.unlink(missing_ok=True)
                except OSError:
                    pass
    return artifacts


def _crop_bbox(image: Image.Image, bbox: list[float]) -> Image.Image:
    width, height = image.size
    left, top, right, bottom = [int(round(float(value))) for value in bbox]
    left = max(0, min(left, width - 1))
    top = max(0, min(top, height - 1))
    right = max(left + 1, min(right, width))
    bottom = max(top + 1, min(bottom, height))
    return image.crop((left, top, right, bottom))


def _temporary_artifact(destination: Path) -> Path:
    with tempfile.NamedTemporaryFile(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
        delete=False,
    ) as temporary:
        return Path(temporary.name)


def _optional_file_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        return None
    return normalized if normalized >= 0 else None
