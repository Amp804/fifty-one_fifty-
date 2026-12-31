# Process Person preview

## Use

Open **Library Management → Process Person**. Enter a person label, select one or more source folders under configured roots, and choose either **Already in place** or **Preview consolidation** with a destination folder. Choose whether to include subfolders, then select **Preview files**. Review counts, item classifications, reasons, and pages. Cancel a running preview when needed.

## Requirements and limits

Use the standard Studio workspace with a registration-compatible catalog. The isolated organization pilot hides Library Management. ExifTool checks embedded identity claims. Unavailable identity evidence blocks affected items. Analysis coverage remains unknown in this milestone.

- Roots must be enabled and configured. Folders must use canonical root-relative paths and avoid protected directories.
- In-place mode accepts one source folder. Consolidation accepts up to eight sources and requires a separate, non-overlapping destination.
- Each preview is capped at 1,000 files, 2 GiB of selected files, and 5,000 inspected entries. The worker checks a 15-minute deadline.
- The preview is read-only. It does not move or register files, update the catalog, or run model inference. A person label is not identity confirmation.
- Results are provisional. Conflicts, incomplete checks, unsupported cases, duplicate content, and cross-volume destinations may be blocked or deferred. Recheck registration after any later managed move.

## Checks

Run from the repository root in the core Python environment.

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
$env:LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE = "1"
python -m unittest tests.test_studio_person_preview tests.test_studio_gallery_ui.GalleryDropdownTests.test_process_person_preview
node --check src/library_manager/studio_web/studio_person_preview.js
git diff --check
```

The browser checks use the existing Studio gallery test harness with Chromium and playwright-core.
