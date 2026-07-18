# Tag Gap Auditor

## Purpose

The Tag Gap Auditor finds files and folders where existing metadata suggests missing or inconsistent tags. It looks at SQLite metadata such as logical roots, folder paths, filenames, existing tags, aliases, and captions when available.

The initial focus is review queues for non-IG Black-women metadata folders, mixed/Blasian metadata folders, and contradiction review.

## What It Cannot Infer

- It does not classify race or ethnicity from face, body, skin tone, or other pixels.
- It does not open source image files.
- It does not use cloud vision or external cloud APIs.
- It does not rewrite EXIF, XMP, Windows tags, captions, sidecars, or source images.
- It does not update existing `files`, `image_tags`, People, identity, or metadata tables.
- It does not auto-apply tag fixes.

Folder and path metadata are seed evidence only. Weak folders such as `idk`, `various`, `misc`, `unknown`, and `unsorted` remain review-only.

## Safety Model

SQLite remains authoritative. The auditor writes only to `tag_audit_*` tables, and only when `--write-proposals` is supplied. The default runner mode is dry-run. Legacy schema/proposal writes are now disabled by default and require the exact non-secret acknowledgement `LIBRARY_MANAGER_LEGACY_TAG_AUDIT_WRITE_ACKNOWLEDGEMENT=I_ACKNOWLEDGE_LEGACY_TAG_AUDIT_WRITES`.

Schema setup is separate from scanning:

- `tools/setup_tag_audit_tables.py --dry-run` prints and reports the planned DDL.
- `tools/setup_tag_audit_tables.py --apply` creates only `tag_audit_*` tables and indexes.
- unexpected database paths are refused unless `--allow-db-path` is supplied.

The legacy setup allowlist still contains the historical workstation path `G:\Programs\scripts\library_index\library_index.sqlite`; it is operational configuration, not a durable identity or sufficient authorization. The explicit acknowledgement is required in addition to `--apply` or `--write-proposals`. These tools remain direct SQLite writers and are not part of either FastAPI application.

The runner inserts proposal rows only. Every proposal includes evidence JSON, reason text, confidence, review status, and `auto_apply_allowed=0`.

## Tables

- `tag_audit_runs`: one row per audit run, including config, filters, status, counts, and notes.
- `tag_audit_rules`: named metadata-only rules used by the profiles.
- `tag_audit_candidates`: files or folders selected for review.
- `tag_audit_evidence`: metadata evidence behind candidates and proposals.
- `tag_audit_proposals`: pending tag additions/removals/reviews. No production tag changes happen here.
- `tag_audit_exports`: CSV, JSON, and HTML reports created from runs.

## Setup Dry-Run

```powershell
python tools/setup_tag_audit_tables.py --db-path "G:\Programs\scripts\library_index\library_index.sqlite" --dry-run
```

This creates a timestamped report under `reports/tag_audit_schema/` and does not create tables.

## Apply Schema Setup

```powershell
$env:LIBRARY_MANAGER_LEGACY_TAG_AUDIT_WRITE_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_LEGACY_TAG_AUDIT_WRITES"
python tools/setup_tag_audit_tables.py --db-path "G:\Programs\scripts\library_index\library_index.sqlite" --apply
```

This creates only the append-only audit/proposal tables and indexes. It does not drop, rewrite, migrate, vacuum, analyze, or modify existing production tables.

## Run An Overnight Metadata Audit

Dry-run first:

```powershell
python tools/run_tag_gap_audit.py --db-path "G:\Programs\scripts\library_index\library_index.sqlite" --profile non_ig_black_metadata_gap --exclude-root ig --limit 1000 --dry-run --export-html --export-csv
```

Overnight proposal run:

```powershell
$env:LIBRARY_MANAGER_LEGACY_TAG_AUDIT_WRITE_ACKNOWLEDGEMENT = "I_ACKNOWLEDGE_LEGACY_TAG_AUDIT_WRITES"
python tools/run_tag_gap_audit.py --db-path "G:\Programs\scripts\library_index\library_index.sqlite" --profile non_ig_black_metadata_gap --exclude-root ig --write-proposals --export-html --export-csv --export-json
```

Reports are written to:

```text
reports/tag_audit/<run_key>/
```

## Export Review Reports

```powershell
python tools/export_tag_audit_review.py --db-path "G:\Programs\scripts\library_index\library_index.sqlite" --run-key "<run_key>" --export-html --export-csv --export-json
```

Generated files may include:

- `tag_audit_summary.md`
- `tag_audit_candidates.csv`
- `tag_audit_proposals.csv`
- `tag_audit_evidence.json`
- `tag_audit_review.html`

The HTML report groups proposals by proposed tag and confidence label. It shows file IDs, roots, relative paths, existing tags, operations, proposed tags, reasons, and evidence. It does not embed images.

## Inspect Proposals

Read-only API endpoints:

```text
GET /tag-audit/runs
GET /tag-audit/runs/{run_key}
GET /tag-audit/runs/{run_key}/candidates
GET /tag-audit/runs/{run_key}/proposals
GET /tag-audit/runs/{run_key}/evidence
```

These endpoints expose review rows only. There is no endpoint that applies tag changes.

## Why Tags Are Not Auto-Applied

Folder names, paths, aliases, and captions are useful evidence, but they are not final truth. A path can be stale, ambiguous, copied from another dataset, or a weak sorting bucket. The first implementation therefore creates auditable proposals with evidence and reason text. Reviewed proposal application should be a later explicit API workflow with dry-run, operation IDs, confirmation tokens, audit records, and rollback or compensating actions.

## Next Planned Step

Add reviewed proposal application through an explicit API approval contract. That future task should still be dry-run-first and must apply only reviewed rows selected by operation ID or manifest.
