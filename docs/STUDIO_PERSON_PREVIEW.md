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

## Source history

The preview shows each file's position and count within its immediate folder, including deferred files. These numbers describe inventory order. They don't establish when a file was downloaded or who appears in it.

Open a photo's right-hand inspector and choose **Origin & History → Show origin and history**. The panel loads on demand. It shows the earliest captured inventory, literal source path, known download evidence, committed moves and companion photos. Select a companion thumbnail to inspect the current photo. Unregistered or unverifiable companions keep their source entries without an open button. Availability checks use current catalog identity, logical root, safe path, size and modification time. They don't rehash the library.

- A group contains other entries from the same inventory, logical root and exact parent directory. Nested folders stay separate. Loose files directly under a root have no implicit group.
- Explicit download event IDs can connect files across folders within that inventory. A shared platform, matching bytes, filename, folder or filesystem timestamp cannot establish a download event or assign a person.
- A legacy catalog can show the earliest source in a committed move for the same file ID and UUID. Studio leaves missing group information unknown. It never reconstructs folder membership from the current destination.
- The loopback read endpoint is `GET /studio/files/{file_id}/source-history`. Companion pages default to 12 entries and allow up to 48. The first 100 committed moves are shown with a truncation indicator.

### Storage and rollout

Only disposable move fixtures install and populate the three SQLite tables during synthetic import. There is no migration on startup, production backfill, or Process Person apply endpoint. Running a preview creates no history records. The registration handoff is covered by fixture tests.

For a future guarded execution, rebuild the approved inventory and call `PersonPreview.source_inventory()` on the fresh worker. Public page results omit hash evidence. The transaction owner must capture the entire inventory before the first physical change. `capture` records the job and 1-based item keys with an immutable manifest digest. Replaying an identical job is safe. Reusing its ID with different inputs fails.

Registered items link to the existing file ID and UUID. For new files, pass the original job and item keys, verified content digest, reviewed registration location and assigned ID pair to `bind_registered_item`. Never select an item by hash alone. The helpers require a caller-owned transaction and never open or commit a database. Integrating this into the approved production writer and extracting download events from external metadata remain future work.

## Checks

Run from the repository root in the core Python environment.

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
$env:LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE = "1"
python -m unittest tests.test_studio_person_preview tests.test_studio_source_history tests.test_studio_file_operations tests.test_studio_gallery_ui
node --check src/library_manager/studio_web/studio_person_preview.js
git diff --check
```

The browser checks use the existing Studio gallery test harness with Chromium and playwright-core.
