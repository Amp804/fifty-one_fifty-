from __future__ import annotations


IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".bmp",
    ".gif",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
    ".avif",
    ".jfif",
}


def is_image_extension(extension: str) -> bool:
    return extension.lower() in IMAGE_EXTENSIONS

