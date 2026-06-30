from __future__ import annotations

from pathlib import Path
from typing import Any

from library_manager.image_io.broken_files import classify_file


DECODE_POLICY = {
    "unicode_windows_paths": "Use pathlib paths and OpenCV np.fromfile where OpenCV is required.",
    "exif_orientation": "Apply EXIF transpose before downstream image-size or crop work.",
    "rgb_conversion": "Convert to RGB for model inputs and generated JPEG thumbnails.",
    "alpha_channels": "Preserve alpha during inspection; flatten or convert only for explicit model/report output.",
    "multi_frame": "Record frame count; process the first frame unless a pipeline documents otherwise.",
    "heic_heif": "Use pillow-heif when installed; unsupported HEIC is a structured decode error, not no-face.",
    "extension_mismatch": "Classify by file signature and report mismatch before retrying model inference.",
    "no_face_vs_decode": "No-face/no-person means image decoded successfully but model found no usable subject.",
    "retry_eligibility": "Retry only decodable or decoder-specific failures; do not retry zero-byte/html/tiny invalid files through models.",
}


def compare_decoders(path: str | Path, extension: str | None = None) -> dict[str, Any]:
    classification = classify_file(path, extension)
    retry_eligible = classification.category in {"decoder_specific", "extension_mismatch", "unknown_broken"}
    return {
        "path": classification.path,
        "classification": classification.to_dict(),
        "policy": DECODE_POLICY,
        "retry_eligible_for_decode_probe": retry_eligible,
        "retry_eligible_for_model_inference": retry_eligible and classification.pillow_ok,
    }
