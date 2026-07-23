# Read-Only Relocation Comparator

`tools/compare_relocation.py` compares a source tree and an already-copied destination tree without changing either tree, local root configuration, or SQLite. It complements the older relocation preflight: preflight plans registered destination paths, while the comparator inventories both physical trees and can account for files outside SQLite.

This tool does not implement or authorize relocation apply, configuration cutover, rollback, source deletion, database mutation, or file copying/moving.

## Safety model

- The operator must explicitly choose bounded inventory with `--inventory-limit` or complete inventory with `--complete-inventory`.
- SHA-256 verification is disabled unless `--hash-mode` is supplied.
- Hashing requires either a bounded `--hash-limit` or the separate explicit `--hash-all` flag.
- `--hash-all` requires complete inventory and must not be used casually on a large library.
- SQLite is optional. When selected, it is opened through `ReadOnlySQLite` using URI `mode=ro` and `PRAGMA query_only=ON`.
- Every existing component from the volume/root ancestor through each visited entry is inspected with non-following metadata calls.
- Symlinks, junctions, mount points, and other Windows reparse entries are reported and not traversed.
- A result is not marked complete when inventory was capped/interrupted, filesystem evidence could not be read, a reparse entry was rejected, or requested hash verification is unfinished/failed.
- Reports and checkpoints are written only when explicit paths are supplied. Writes use a same-directory temporary file plus atomic rename/replace.
- Existing artifacts are not overwritten unless the corresponding explicit overwrite flag is supplied.

The comparator reports lexical path safety, resolved-root safety after reparse-free ancestor inspection, and reparse-free traversal separately. It does not infer safety merely from `Path.resolve()`, `exists()`, or lexical `..` rejection.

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

Resume the same candidate set without rehashing checkpointed entries:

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

The checkpoint fingerprint covers roots, mode, selection policy, selected candidate IDs, stored evidence, sizes, and modification-time evidence. Changed files, roots, options, candidate sets, checkpoint types, or checkpoint versions are rejected as stale/incompatible. Each completed candidate advances the compact checkpoint through an atomic replacement. Failures and mismatches are retained without discarding earlier successful counts.

`processing_complete=true` means every selected candidate was attempted. `complete=true` additionally requires no failed or skipped candidates. `verification_successful=true` additionally requires zero mismatches.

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
files_written=false
source_files_written=false
destination_files_written=false
```

`files_written=false` refers to library/ordinary files. Explicit report and checkpoint writes are separately counted under artifact/checkpoint fields.

## Remaining limitations

- The normal relocation API is unchanged; comparator execution is CLI-only.
- Canonical Unicode normalization policy remains undefined.
- Full inventory is in-memory rather than an external index.
- Hash checkpoints preserve counts and bounded failure/mismatch samples, not a second authoritative catalog.
- No comparator result makes configuration cutover, relocation apply, rollback, or deletion of the G: source safe.
