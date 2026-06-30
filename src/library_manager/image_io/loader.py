from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

try:
    import pillow_heif  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    pillow_heif = None


if pillow_heif is not None:  # pragma: no cover - depends on optional package
    try:
        pillow_heif.register_heif_opener()
    except Exception:
        pass


@dataclass(frozen=True)
class DecodeResult:
    ok: bool
    path: str
    format: str | None = None
    width: int | None = None
    height: int | None = None
    mode: str | None = None
    frames: int | None = None
    error_type: str | None = None
    error_message: str | None = None
    heif_support: bool = pillow_heif is not None


def inspect_image(path: str | Path, *, load_pixels: bool = False) -> DecodeResult:
    path_obj = Path(path)
    try:
        with Image.open(path_obj) as image:
            image = ImageOps.exif_transpose(image)
            frames = getattr(image, "n_frames", 1)
            if load_pixels:
                image.convert("RGB").load()
            return DecodeResult(
                ok=True,
                path=str(path_obj),
                format=image.format,
                width=image.width,
                height=image.height,
                mode=image.mode,
                frames=int(frames or 1),
            )
    except UnidentifiedImageError as exc:
        return DecodeResult(False, str(path_obj), error_type="UnidentifiedImageError", error_message=str(exc)[:500])
    except OSError as exc:
        return DecodeResult(False, str(path_obj), error_type=type(exc).__name__, error_message=str(exc)[:500])
    except Exception as exc:  # pragma: no cover - defensive reporting
        return DecodeResult(False, str(path_obj), error_type=type(exc).__name__, error_message=str(exc)[:500])


def result_to_dict(result: DecodeResult) -> dict[str, Any]:
    return {
        "ok": result.ok,
        "path": result.path,
        "format": result.format,
        "width": result.width,
        "height": result.height,
        "mode": result.mode,
        "frames": result.frames,
        "error_type": result.error_type,
        "error_message": result.error_message,
        "heif_support": result.heif_support,
    }

