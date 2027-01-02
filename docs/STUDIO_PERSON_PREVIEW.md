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

## Guarded consolidation in a disposable fixture

The preparation controls appear only for a complete consolidation preview in an explicitly enabled, marked checkpoint-v2 fixture with source history. Production continues to offer read-only preview. No model or identity assignment runs.

1. Choose **Preview consolidation**. Review the name, source folders, destination, proposed paths and holds. The selection must be complete and current. Blocked or missing entries, unresolved duplicate candidates and unsupported sidecars require review.
2. Check the backup and registration acknowledgement and select **Prepare move review**. Studio repeats the preview under the fixture writer lease and verifies a database backup before writing. The approval is single-use. Studio registers eligible files in their original folders so the managed mover can use a verified UUID for every file. Existing files keep their IDs. Original groups include deferred companions.
3. Review the exact paths in **Managed file operations**. Nested paths below each selected source folder are preserved. Deferred files stay at the source. Preparation alone leaves photos in place. Closing this panel keeps any completed registrations and the saved move preview.
4. Confirm the move separately. The managed mover checks source membership, current content and destinations again. Its own verified backup, checkpoint, cancellation and recovery rules still apply. A run that changes the catalog during preparation creates two backups, one before preparation and one before moving. The move updates existing locations and needs no second registration.

### When preparation needs a backup

| Reviewed selection | Preparation backup | New move backup |
| --- | --- | --- |
| Any new registration, including a mixed selection | One before the first write | One |
| Already registered, new source-only inventory | One before capture | One |
| Exact repeat of a saved source-only inventory | None | One |

The first retry after registration can still save a new source-only inventory. Registration records a separate job per folder. Zero registrations and an unchanged location generation do not prove that history is complete.

Under the fixture writer lease, a repeat must match the source-only job ID, inventory policy, manifest and all ordered entries, including deferred companions, registration targets, file IDs and UUID links. A conflict blocks preparation. An exact repeat leaves SQLite untouched and still saves a new move review on disk. The prepare response returns `backup: null` in this case. The move checks the saved source-only evidence again at apply and resume.

Every newly confirmed move in a checkpoint-v2 fixture takes its own verified snapshot of the current catalog. Its guarded checkpoint genesis binds the move descriptor and a receipt that identifies the workflow and commits to the confirmed Studio plan and any approved inventory. Resume checks both authorizations, the original backup, and the live inventory before continuing. The guarded mapping transaction rechecks the inventory before each filesystem effect. A preparation backup cannot replace the move backup.

Earlier v2 receipts with an inventory digest can resume with the original matching inventory evidence. Earlier v2 receipts with only the backup name, checksum and generation are ambiguous. An ordinary move and a Process Person move could have produced the same receipt format, so either is blocked until the fixture can be reconciled through a separately reviewed recovery. Retain the checkpoint, plan, and backup for that review. An interruption before a guarded checkpoint exists requires a fresh preview and confirmation. Ordinary checkpoint-v1 fixture moves continue to use their existing guarded descriptor authorization. Process Person requires v2.

Registration commits per source folder. If a later folder fails, previously committed registrations remain available. Refresh the preview to continue. If the service stops after a move begins, reopen the saved operation and resume that operation using its existing checkpoint. Never start another move to recover a partial one.

For testing, run `python -m tools.create_studio_person_fixture --output <new-empty-fixture-path>` from the repository root with the core environment and `src` on the Python import path. Use the generated configuration as `LIBRARY_MANAGER_CONFIG`, the fixture directory as `STUDIO_FIXTURE_OPERATIONS_ROOT` and `STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS=1`. Start the loopback service with `python -m library_manager.tools.service --studio-fixture` to expose preparation. No fixture flag grants access to a production catalog.

The loopback action `POST /studio/person-previews/{scan_id}/prepare?profile=fixture` requires the exact selection, preview digest and registration acknowledgement. It returns the saved operation ID for the existing managed file API. Previewing alone never creates an operation, backup or catalog record.

## Source history

The preview shows each file's position and count within its immediate folder, including deferred files. These numbers describe inventory order. They don't establish when a file was downloaded or who appears in it.

Open a photo's right-hand inspector and choose **Origin & History → Show origin and history**. The panel loads on demand. It shows the earliest captured inventory, literal source path, known download evidence, committed moves and companion photos. Select a companion thumbnail to inspect the current photo. Unregistered or unverifiable companions keep their source entries without an open button. Availability checks use current catalog identity, logical root, safe path, size and modification time. They don't rehash the library.

- A group contains other entries from the same inventory, logical root and exact parent directory. Nested folders stay separate. Loose files directly under a root have no implicit group.
- Explicit download event IDs can connect files across folders within that inventory. A shared platform, matching bytes, filename, folder or filesystem timestamp cannot establish a download event or assign a person.
- A legacy catalog can show the earliest source in a committed move for the same file ID and UUID. Studio leaves missing group information unknown. It never reconstructs folder membership from the current destination.
- The loopback read endpoint is `GET /studio/files/{file_id}/source-history`. Companion pages default to 12 entries and allow up to 48. The first 100 committed moves are shown with a truncation indicator.

### Storage and rollout

The [guarded registration writer](CONTROLLED_FILE_REGISTRATION.md#source-history-during-guarded-registration) saves source links alongside file IDs and UUIDs. With the history tables installed, in-place registration automatically captures the full reviewed inventory when it adds files. Only disposable fixtures currently install those tables. There is no startup migration or production backfill.

The fixture workflow registers in place and preserves history before moves. For independently captured inventories that already moved, the guarded registration writer also supports explicit reconciliation by source job ID. External download metadata extraction remains future work.

## Checks

Run from the repository root in the core Python environment.

```powershell
$env:PYTHONPATH = "$PWD\src;$PWD\tests"
$env:LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE = "1"
python -m unittest tests.test_studio_person_preview tests.test_studio_source_history tests.test_studio_consolidation tests.test_studio_file_operations tests.test_registration_checkpoint_v2 tests.test_studio_gallery_ui
node --check src/library_manager/studio_web/studio_person_preview.js
git diff --check
```

The browser checks use the existing Studio gallery test harness with Chromium and playwright-core.
