# Image Loader Notes

## Phase 1 Abstraction

`library_manager.image_io.loader.inspect_image()` is a small read-only wrapper around Pillow:

- opens with `Image.open`;
- applies EXIF orientation via `ImageOps.exif_transpose`;
- optionally loads pixels after RGB conversion;
- reports width, height, mode, frame count, format, and structured error details;
- registers `pillow_heif` when installed.

It does not write converted files or metadata.

## Supported Targets

The abstraction is suitable for future fixture and bounded retry work across:

- JPEG/JPG;
- PNG;
- WEBP;
- TIFF;
- BMP;
- alpha-channel images;
- Unicode Windows paths;
- EXIF orientation;
- multi-frame containers.

HEIC/HEIF support depends on `pillow-heif`. Phase 1 did not install dependencies into the FiftyOne venv and did not convert source images.

## Existing Pipeline Differences

- `run_face_queue.py` uses OpenCV decode through `np.fromfile`, which is good for Unicode Windows paths but has different format support than Pillow.
- DINO embedding generation uses Pillow and EXIF transpose.
- The inventory scanner records read errors and has special handling for HEIC/HEIF.

Phase 2 should centralize decode policy before retrying failures. The first retry should be a bounded dry-run decode audit, not a full model rerun.
