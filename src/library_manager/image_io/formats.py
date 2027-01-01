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


def known_image_signature_extensions(header: bytes) -> frozenset[str]:
    """Identify common, unambiguous image signatures for mismatch checks."""
    if header.startswith(b"\xff\xd8\xff"):
        return frozenset({".jpg", ".jpeg", ".jfif"})
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return frozenset({".png"})
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return frozenset({".webp"})
    if header.startswith((b"GIF87a", b"GIF89a")):
        return frozenset({".gif"})
    if header.startswith((b"II*\x00", b"MM\x00*")):
        return frozenset({".tif", ".tiff"})
    if header.startswith(b"BM"):
        return frozenset({".bmp"})
    return frozenset()

