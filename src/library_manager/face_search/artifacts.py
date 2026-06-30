from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError


THUMBNAIL_SIZE = (220, 220)


def attach_review_artifacts(result: dict[str, Any], output_dir: Path) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    image_dir = output_dir / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    enriched = dict(result)
    anchor = dict(result.get("anchor") or {})
    anchor["review_artifacts"] = _artifacts_for_item(anchor, image_dir, "anchor")
    enriched["anchor"] = anchor
    candidates = []
    for item in result.get("candidates") or []:
        candidate = dict(item)
        candidate["review_artifacts"] = _artifacts_for_item(candidate, image_dir, f"candidate_{candidate.get('file_id')}")
        candidates.append(candidate)
    enriched["candidates"] = candidates
    enriched["artifact_dir"] = str(output_dir)
    return enriched


def _artifacts_for_item(item: dict[str, Any], image_dir: Path, prefix: str) -> dict[str, Any]:
    path_text = item.get("absolute_path")
    file_id = item.get("file_id") or prefix
    bbox = item.get("face_bounding_box") or item.get("bbox")
    artifacts: dict[str, Any] = {
        "source_readonly": True,
        "thumbnail_path": None,
        "face_crop_path": None,
        "error": None,
    }
    if not path_text:
        artifacts["error"] = "No absolute path available for review artifact generation."
        return artifacts
    path = Path(str(path_text))
    thumb_path = image_dir / f"{file_id}_thumb.jpg"
    crop_path = image_dir / f"{file_id}_face.jpg"
    try:
        with Image.open(path) as image:
            image = ImageOps.exif_transpose(image)
            thumb = image.convert("RGB")
            thumb.thumbnail(THUMBNAIL_SIZE)
            thumb.save(thumb_path, "JPEG", quality=85)
            artifacts["thumbnail_path"] = str(thumb_path)
            if bbox and len(bbox) == 4:
                crop = _crop_bbox(image, bbox).convert("RGB")
                crop.thumbnail(THUMBNAIL_SIZE)
                crop.save(crop_path, "JPEG", quality=85)
                artifacts["face_crop_path"] = str(crop_path)
    except FileNotFoundError:
        artifacts["error"] = "Source image not found; source was not modified."
    except UnidentifiedImageError as exc:
        artifacts["error"] = f"Source image could not be decoded: {exc}"
    except OSError as exc:
        artifacts["error"] = f"Source image read failed: {exc}"
    return artifacts


def _crop_bbox(image: Image.Image, bbox: list[float]) -> Image.Image:
    width, height = image.size
    left, top, right, bottom = [int(round(float(value))) for value in bbox]
    left = max(0, min(left, width - 1))
    top = max(0, min(top, height - 1))
    right = max(left + 1, min(right, width))
    bottom = max(top + 1, min(bottom, height))
    return image.crop((left, top, right, bottom))
