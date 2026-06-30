# Image Loader Policy

Phase 2 adds `library_manager.image_io.policy` and `library_manager.image_io.broken_files` for read-only decode classification.

## Policy

- Unicode Windows paths: use `pathlib`; use OpenCV `np.fromfile` only where practical.
- EXIF orientation: apply EXIF transpose before image-size/crop work.
- RGB conversion: convert to RGB only for model inputs or generated JPEG reports.
- Alpha channels: preserve during inspection; flatten only for explicit output.
- Multi-frame images: record frame count; first-frame processing must be documented.
- HEIC/HEIF: use `pillow-heif` when installed; unsupported HEIC is a structured decode error.
- Extension mismatch: classify by file signature before retrying model inference.
- No-face/no-person: image decoded successfully but model found no usable subject.
- Retry eligibility: avoid model retries for zero-byte, HTML/error-page, and tiny invalid files.

## OpenCV Status

OpenCV probing is gated by `LIBRARY_MANAGER_ENABLE_OPENCV_PROBE=1`. In the current app Python, importing OpenCV emits a NumPy ABI warning, so it is not practical as the default probe.
