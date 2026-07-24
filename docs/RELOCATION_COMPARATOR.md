# Read-Only Relocation Comparator

`tools/compare_relocation.py` compares a source tree and an already-copied destination tree without changing either tree, local root configuration, or SQLite. It complements the older relocation preflight: preflight plans registered destination paths, while the comparator inventories both physical trees and can account for files outside SQLite.

This tool does not implement or authorize relocation apply, configuration cutover, rollback, source deletion, database mutation, or file copying/moving.

## Safety model

- The operator must explicitly choose bounded inventory with `--inventory-limit` or complete inventory with `--complete-inventory`.
- Source and destination must be distinct, non-overlapping filesystem trees. Equal paths, aliases of the same directory, and either root nested beneath the other block before enumeration or SQLite access.
- SHA-256 verification is disabled unless `--hash-mode` is supplied.
- Hashing requires either a bounded `--hash-limit` or the separate explicit `--hash-all` flag.
- `--hash-all` requires complete inventory and must not be used casually on a large library.
- SQLite is optional. When selected, it is opened through `ReadOnlySQLite` using URI `mode=ro` and `PRAGMA query_only=ON`.
- Every existing component from the volume/root ancestor through each visited entry is inspected with non-following metadata calls. Directory entries are staged until the containing directory identity is revalidated; detected root or queued-directory replacement discards the staged evidence.
- Symlinks, junctions, mount points, and other Windows reparse entries detected before or after an open are rejected. Hashing uses a file descriptor and checks inventory identity before opening, against the open descriptor, after reading, and against the final pathname.
- On Windows, validated drive-absolute paths and UNC paths with a nonempty server and share are rendered internally with the extended-length `\\?\C:\...` or `\\?\UNC\server\share\...` form. Arbitrary extended/device namespaces, drive-relative paths, incomplete UNC paths, and dot or traversal segments remain unsupported. Reports, manifests, root-relative inventory paths, comparison keys, and checkpoint candidate identities retain ordinary readable paths without that prefix. Extended-length access does not bypass containment, ancestor reparse inspection, or identity revalidation.
- A result is not marked complete when inventory was capped/interrupted, filesystem evidence could not be read, a reparse entry was rejected, or requested hash verification is unfinished/failed.
- Reports and checkpoints are written only when explicit paths outside both comparison trees are supplied. Existing ancestors must be reparse-free; targets equal to or beneath either tree block before enumeration or artifact creation. Checkpoint, JSON, Markdown, and output-directory targets must also remain mutually distinct under lexical, resolved, case-normalized, and available filesystem-identity evidence. An artifact file equal to or an ancestor of an output-directory target blocks; an output directory may contain its intended distinct artifact files. Writes use a same-directory temporary file plus atomic rename/replace.
- Existing artifacts are not overwritten unless the corresponding explicit overwrite flag is supplied.

The comparator reports lexical path safety, resolved-root safety after reparse-free ancestor inspection, and reparse-free traversal separately. It does not infer safety merely from `Path.resolve()`, `exists()`, or lexical `..` rejection.

Windows/Python path enumeration is not a fully handle-relative filesystem snapshot. The comparator narrows check/use races through stable identity checks and pre/open/post revalidation; any detected instability blocks or makes the result partial, and escaped staged entries are discarded. It does not claim that an adversarial transient swap which is inserted and restored entirely between those checks is impossible.

Windows extended-length support applies only to valid paths that the existing safety checks approve. A genuine missing, inaccessible, or permission-denied entry still makes the comparison partial; it is not relabeled as matched. This support does not enable relocation, configuration cutover, rollback, copying, moving, deletion, or database writes. The complete G: to K: copy is not considered verified until the production comparison is rerun separately after this correction is reviewed and merged.

## Physical comparison without SQLite

Bounded diagnostic:

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
py -3.11 tools\compare_relocation.py `
  --source "G:\photo_data\working_sets" `
  --destination "K:\photo_data\working_sets" `
  --inventory-limit 250 `
  --summary
```

Complete path/type/size inventory, with explicit ignored report output:

```powershell
py -3.11 tools\compare_relocation.py `
  --source "G:\photo_data\working_sets" `
  --destination "K:\photo_data\working_sets" `
  --complete-inventory `
  --output-dir "reports\relocation_compare\working_sets_YYYYMMDD_HHMMSS" `
  --summary
```

Complete inventory does not enable hashing. It indexes normalized relative paths in memory, so a very large tree can require substantial RAM.

Directory counts include discovered directories beneath each comparison root, including empty directories. The comparison-root directory itself is not counted.

## Registered and unregistered files

Use a configured profile to correlate physical files with proven logical roots:

```powershell
py -3.11 tools\compare_relocation.py `
  --source "G:\photo_data\working_sets" `
  --destination "K:\photo_data\working_sets" `
  --complete-inventory `
  --profile production `
  --root-id ig `
  --root-id decided_good `
  --root-id decided_people `
  --root-id erome2 `
  --root-id erome_new `
  --output-dir "reports\relocation_compare\registered_YYYYMMDD_HHMMSS" `
  --summary
```

If `--root-id` is omitted, the CLI uses only configured roots beneath the source whose SQLite mappings the canonical resolver proves. Unproven mappings fail closed when explicitly requested.

Registration missing/unregistered totals are exact only when both physical inventories and the root mapping are complete.

## Bounded resumable hash verification

Stored-destination mode hashes destination files and compares them with valid stored SHA-256 evidence for registered files:

```powershell
py -3.11 tools\compare_relocation.py `
  --source "G:\photo_data\working_sets" `
  --destination "K:\photo_data\working_sets" `
  --complete-inventory `
  --profile production `
  --hash-mode stored-destination `
  --hash-limit 100 `
  --hash-batch-size 25 `
  --checkpoint "reports\relocation_compare\hash_100_checkpoint.json" `
  --output-dir "reports\relocation_compare\hash_100_batch_01" `
  --summary
```

Resume the same candidate set while revalidating checkpointed entries:

```powershell
py -3.11 tools\compare_relocation.py `
  --source "G:\photo_data\working_sets" `
  --destination "K:\photo_data\working_sets" `
  --complete-inventory `
  --profile production `
  --hash-mode stored-destination `
  --hash-limit 100 `
  --hash-batch-size 25 `
  --checkpoint "reports\relocation_compare\hash_100_checkpoint.json" `
  --resume `
  --output-dir "reports\relocation_compare\hash_100_batch_02" `
  --summary
```

The checkpoint fingerprint covers roots, mode, selection policy, selected candidate IDs, stored evidence, filesystem identity, sizes, and modification-time evidence. Changed roots, options, candidate sets, checkpoint types, versions, or non-reconciling counts are rejected as stale/incompatible.

Path, size, identity, and mtime are not accepted as proof that previously matched content remains unchanged. Resume therefore rehashes every previously completed candidate before accepting its stored outcome, then processes the next batch. This is deliberately more expensive than trusting metadata, and repeated small-batch resumes repeat earlier hash work. Same-size content changes with a restored mtime cannot retain a stale successful match.

`processing_complete=true` means every selected candidate was attempted. `complete=true` additionally requires no failed or skipped candidates. `verification_successful=true` additionally requires zero mismatches.

`selection_complete=false` means the selected bounded sample does not cover the full eligible population. JSON, Markdown, and `--summary` retain this distinction even when every requested sample candidate completed successfully.

`source-destination` mode compares source and destination SHA-256 values. Deterministic sampling is the default. Reproducible random sampling requires complete inventory:

```powershell
--hash-mode source-destination --hash-limit 100 --hash-sampling random --hash-seed 20260722
```

A full pass requires both `--complete-inventory` and `--hash-all`. It is intentionally never inferred from a high limit. Estimate total bytes/file-open cost and obtain explicit operator approval before starting it.

## Manifest and report

The explicit output directory contains:

- `relocation_comparison.json`: versioned machine-readable manifest;
- `relocation_comparison.md`: concise report derived from the same result.

The manifest includes roots, logical mappings, timestamps, repository commit when available, completion status, inventory and discrepancy counts, registered/unregistered coverage, hash/checkpoint coverage, containment/reparse evidence, permission errors, and artifact paths.

Every result preserves:

```text
apply_enabled=false
read_only=true
database_written=false
source_files_written=false
destination_files_written=false
```

`source_files_written` and `destination_files_written` refer only to the compared trees and remain false. `files_written` means any filesystem artifact: it is false when no checkpoint/report is requested and true after an external checkpoint or report is written. `artifacts.artifact_files_written` counts the distinct external artifact files created or replaced; `artifacts.checkpoint_written` states whether the checkpoint was written during that invocation.

## Exit codes

| code | meaning |
| ---: | --- |
| `0` | clean comparison completed to the requested scope |
| `2` | command-line usage or argument error |
| `3` | complete requested comparison found differences |
| `4` | partial or incomplete comparison/hash processing |
| `5` | blocked root, containment, reparse, or artifact-path validation |
| `6` | operational failure, including stale/missing checkpoints or filesystem/SQLite errors |

A completely processed bounded hash sample may exit `0` because it completed its explicitly requested sample. The report still prominently states `selection_complete=false` and that full eligible content coverage was not verified. Inventory capping never exits `0`.

## Remaining limitations

- The normal relocation API is unchanged; comparator execution is CLI-only.
- Canonical Unicode normalization policy remains undefined.
- Full inventory is in-memory rather than an external index.
- Hash checkpoints preserve counts and bounded failure/mismatch samples, not a second authoritative catalog.
- Traversal is path-based with stable-identity revalidation, not a fully handle-relative atomic snapshot; detected changes fail closed, but concurrent mutation should still be prevented operationally.
- No comparator result makes configuration cutover, relocation apply, rollback, or deletion of the G: source safe.
