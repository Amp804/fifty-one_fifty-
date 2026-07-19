# Model Pipeline Inventory

This document is the durable, redacted capability map for the external processing scripts, model artifacts, SQLite storage, production coverage, and new-file gaps. Detailed operator-only reports are generated under `reports/model_pipeline_inventory/` and are ignored by git.

The inventory is static and read-only:

- it parses source, command definitions, imports, SQL, and filesystem operations;
- it hashes model artifacts only to prove duplicate copies;
- it opens SQLite read-only with `PRAGMA query_only=ON`;
- it does not import or execute external scripts;
- it does not load models, decode images, mutate source files, or write SQLite.

## Run The Inventory

Supply roots explicitly. Missing roots return structured `not_supplied`, `missing`, or `partially_available` results rather than falling back to machine-specific paths.

```powershell
$env:PYTHONPATH = "<repo_root>\src"
python tools\inventory_model_pipeline.py `
    --profile production `
    --scripts-root "<scripts_root>" `
    --pose-pipeline-root "<pose_pipeline_root>" `
    --hf-cache-root "<hf_cache_root>" `
    --latest-file-limit 25 `
    --output "reports\model_pipeline_inventory\current_capability_inventory.md" `
    --json-output "reports\model_pipeline_inventory\current_capability_inventory.json" `
    --summary
```

Optional environment variables remain available: `LIBRARY_MANAGER_SCRIPTS_ROOT`, `LIBRARY_MANAGER_POSE_PIPELINE_ROOT`, `LIBRARY_MANAGER_HF_CACHE_ROOT`, and `LIBRARY_MANAGER_IG_FOLDER_INDEX`.

## Evidence Model

Filename hints select files for inspection but do not prove that a capability works. Classification uses source evidence such as an executable entry point, `argparse` options, imports, model references, SQL statements, output operations, and existing production rows. The inventory reports these dimensions independently:

- producer exists;
- storage schema exists;
- production rows exist;
- coverage is measurable;
- evidence is usable for search;
- model/version is known;
- a processing-gap query exists;
- a reviewed safe adapter exists.

Executable scripts, documentation/reference files, script variants, exact duplicate scripts, model artifacts, logical models, and digest-proven checkpoint copies are counted separately.

## Current Snapshot

The 2026-07-18 read-only inventory used the primary scripts root plus the two explicitly documented model roots. It did not scan the containing drive.

| Metric | Count |
| --- | ---: |
| Relevant files | 145 |
| Executable scripts | 115 |
| Documentation/reference files | 30 |
| Logical script capabilities | 18 |
| Script variants beyond one representative per capability | 128 |
| Exact duplicate script groups | 4 |
| Model artifact files | 10 |
| Unique logical models | 5 |
| Digest-proven duplicate checkpoint groups | 1 |
| Statically unsafe direct writers/source mutators | 16 |
| Newest registered files inspected | 25 |

The model artifacts group into SigLIP2, DINOv3, RTMW, YOLOX, and YOLO pose families. Two identical `yolo26n-pose` checkpoint copies are one logical model, not two.

## Capability Matrix

`ready_for_reviewed_adapter` means producer and storage evidence exist, not that direct execution is approved. Most historical producers write SQLite directly and require a separately reviewed bounded adapter before inclusion in a one-click workflow.

| Capability | Producer | Storage / rows | Search use | Recommended status |
| --- | --- | --- | --- | --- |
| Exact SHA-256 | Present | Present / populated | Yes | `usable_manually`; controlled hash adapter already exists |
| Decode/valid-image evidence | Historical scanner present | `files` populated | Yes | `ready_for_reviewed_adapter` |
| Dimensions/basic metadata | Historical scanner present | `files` populated | Yes | `ready_for_reviewed_adapter` |
| EXIF/Windows metadata | ExifTool export producer present | Dedicated observation storage absent | No | `producer_present_storage_missing` |
| Face detection/Buffalo-L embedding | Present | `face_embeddings` populated | Yes | `ready_for_reviewed_adapter` |
| Face-crop embedding | Present | region storage populated | Yes | `ready_for_reviewed_adapter` |
| Body-region/crop evidence | Current producer unproven | historical region storage populated | Historical evidence | `storage_present_producer_unclear` |
| Global image embedding | SigLIP2/DINOv3 producers present | populated | Yes | `ready_for_reviewed_adapter` |
| Outfit evidence | Dedicated producer unproven | region storage exists but is not inherently outfit-specific | Limited | `storage_present_producer_unclear` |
| Setting evidence | Global embedding producers present | populated | Yes | `ready_for_reviewed_adapter` |
| Watermark evidence | Producer logic present | populated | Yes | `ready_for_reviewed_adapter` |
| Blur scoring | No source-proven producer | No proven storage | No | `unknown_requires_review` |
| Image-quality scoring | No source-proven producer | No proven storage | No | `unknown_requires_review` |
| Aesthetic scoring | No source-proven producer | No proven storage | No | `unknown_requires_review` |
| NSFW/nudity evidence | Derivative-image tools present | No indexed production storage | No | `producer_present_storage_missing` |
| Perceptual duplicate evidence | Present | `perceptual_hashes` populated | Yes | `ready_for_reviewed_adapter` |
| Identity evidence | Present | identity evidence populated | Yes | `ready_for_reviewed_adapter` |
| Tags/manual labels | Direct import/provenance tools present | `image_tags` populated | Yes | `ready_for_reviewed_adapter` |
| Captions | Multiple local variants present | No proven authoritative caption storage | No | `producer_present_storage_missing` |
| Export/report | Multiple report tools present | Filesystem reports | N/A | `usable_manually` |
| Pose/stick-figure evidence | Historical producers and rows present | Historical pose storage populated | Not scheduled | `historical_quarantined` |

## Unsafe And Historical Tools

Static source inspection marks scripts when it finds direct SQLite mutations, source moves/deletes/renames, derivative image writes, or EXIF/XMP mutation. These findings are warnings, not authorization to run the scripts. Direct production writers include old embedding, identity, tag, watermark, and hash producers that predate controlled-writer contracts. Source-organization and censoring tools can move, delete, or create image files.

Pose, stick-figure, line-segment, RTMW, and YOLO-pose processing remains historical, experimental, and quarantined. Existing rows remain readable evidence, but pose is not a completion requirement and must not be scheduled for new files. Manual labels may replace unreliable inference later.

## Newest-File Gaps

When explicit file IDs are absent, `--latest-file-limit` selects `files.file_id` in descending order with a hard maximum of 100. The 2026-07-18 sample selected the newest 25 rows deterministically. Independent results were:

| Artifact | Sample result |
| --- | --- |
| Exact SHA-256 | 25 present |
| Decode validity | 15 had dimension-backed valid-image evidence; 10 remained unconfirmed |
| Dimensions/basic metadata | 25 present |
| EXIF/Windows metadata | 25 pending by current flag evidence |
| Face embedding | 15 present, 10 missing |
| Body/crop evidence | 15 historical-or-present, 10 missing/unconfirmed |
| Global image embedding | 15 present, 10 missing |
| Outfit evidence | 13 region embeddings present but not proven outfit-specific, 12 missing |
| Setting evidence | 15 global embeddings present but not proven setting-specific, 10 missing |
| Watermark evidence | 25 missing |
| Blur/quality evidence | unavailable |
| NSFW evidence | unavailable |
| Identity links | 25 missing |
| Tags | 25 missing |

These states are independent. The legacy `missing_pose_summary` precedence label is reported for context only and never schedules pose processing.

## Proposed New-Image Workflow

```text
registered file
    -> exact hash
    -> decode/basic metadata
    -> reviewed available artifact producers
    -> independent processing-gap assessment
    -> optional/manual stages
    -> searchable evidence
```

Can be done now: controlled registration, controlled exact-hash persistence, read-only gap inventory, and manual review of proven stored evidence.

Needs reviewed adapters: face, crop, SigLIP2, DINOv3, perceptual hash, identity, tag, watermark, and any scoring producer that currently writes directly or lacks bounded transaction/run provenance.

Missing before one-click processing: a reviewed orchestrator, safe adapters, per-stage bounded requests, durable run/version provenance, retry/idempotency contracts, independent completion rules, and approved storage for producer-only capabilities.

Deliberately deferred: pose automation, general person detection, source-image mutation, EXIF/XMP writes, model installation, queues, and scheduling.

## Safety And Limits

- Production SQLite is authoritative and remains read-only during inventory.
- Local reports may contain operator-only paths; committed documentation uses placeholders and script-root-relative paths.
- The scanner does not copy external scripts into this repository.
- Static classification is evidence-backed but cannot prove runtime compatibility, model quality, dependency availability, or safe production behavior.
- No processing orchestrator, model adapter, scheduler, queue, or database writer is included in this work.
