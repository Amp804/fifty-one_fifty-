# Broken File Classification

Generated artifacts:

- `reports/broken_files/broken_file_classification.json`
- `reports/broken_files/broken_file_classification.md`

## Command

```powershell
$env:PYTHONPATH='G:\Programs\library_manager\src'; python tools\classify_broken_files.py
```

## Shared 740-File Set

The shared IG all-core failure set classified as:

- `zero_byte`: 726
- `html_or_error_page`: 12
- `tiny_file`: 2

This confirms the repeated 740-file issue is not HEIC. It is mostly empty or invalid downloaded artifacts.

## Ten EroMe 2 Face-Only Failures

The ten EroMe 2 face-only failures classified as:

- `decoder_specific`: 10

In the current app environment, Pillow can decode them but OpenCV probing is disabled by default because the installed OpenCV binary is incompatible/noisy with the available NumPy build. These rows should be treated as likely face-pipeline/OpenCV-specific failures or stale face statuses, not shared corrupt-file failures.

No files were repaired, rewritten, deleted, quarantined, or tombstoned.
