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
    --scripts-root "<library_index_scripts_root>" `
    --pose-pipeline-root "<pose_pipeline_root>" `
    --hf-cache-root "<hf_cache_root>" `
    --latest-file-limit 25 `
    --output "reports\model_pipeline_inventory\current_capability_inventory.md" `
    --json-output "reports\model_pipeline_inventory\current_capability_inventory.json" `
    --summary
```

Optional environment variables remain available: `LIBRARY_MANAGER_SCRIPTS_ROOT`, `LIBRARY_MANAGER_POSE_PIPELINE_ROOT`, `LIBRARY_MANAGER_HF_CACHE_ROOT`, and `LIBRARY_MANAGER_IG_FOLDER_INDEX`.

## Evidence Model

`--scripts-root` is the exact recursive inventory boundary. Every `.py`, `.bat`, `.cmd`, `.ps1`, and `.sh` file below that directory is inspected without keyword filtering; `.md` and `.txt` references remain keyword-filtered. Parent and sibling directories are never added implicitly. Source reads are bounded, oversized scripts do not receive a full-file duplicate digest, and discovered files are never imported or executed.

Filename hints do not prove that a capability works. Classification uses source evidence such as an executable entry point, `argparse` options, imports, model references, SQL statements, output operations, and existing production rows. The inventory reports these dimensions independently:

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

The corrected read-only inventory uses the exact `library_index` script directory plus the two explicitly supplied model roots. It does not inspect sibling folders under the parent scripts directory and does not scan the containing drive.

| Metric | Count |
| --- | ---: |
| Included relevant files | 101 |
| Executable scripts | 89 |
| Classified executables | 77 |
| Unknown executables retained for review | 12 |
| Included documentation/reference files | 12 |
| Excluded reference files | 59 |
| Unreadable files | 0 |
| Logical script capabilities | 14 |
| Scripts participating in capability-variant groups | 74 |
| Exact duplicate script groups | 4 |
| Model artifact files | 10 |
| Unique logical models | 5 |
| Digest-proven duplicate checkpoint groups | 1 |
| Direct SQLite writers | 26 |
| Source/EXIF mutators | 5 |
| Unique unsafe writer/source-mutator scripts | 26 |
| Newest registered files inspected | 25 |

Model discovery uses `discovery_mode=known_artifact_paths`; it is bounded and is not an exhaustive filesystem model scan. The known artifacts group into SigLIP2, DINOv3, RTMW, YOLOX, and YOLO pose families. Two identical `yolo26n-pose` checkpoint copies are one logical model, not two.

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
| Setting evidence | Dedicated producer unproven | generic global embedding storage exists but is not setting-specific | No proven setting contract | `storage_present_producer_unclear` |
| Watermark evidence | Producer logic present | populated | Yes | `ready_for_reviewed_adapter` |
| Blur scoring | No source-proven producer | No proven storage | No | `unknown_requires_review` |
| Image-quality scoring | No source-proven producer | No proven storage | No | `unknown_requires_review` |
| Aesthetic scoring | No source-proven producer | No proven storage | No | `unknown_requires_review` |
| NSFW/nudity evidence | No producer in the exact scoped root | No indexed production storage | No | `unknown_requires_review` |
| Perceptual duplicate evidence | Present | `perceptual_hashes` populated | Yes | `ready_for_reviewed_adapter` |
| Identity evidence | Present | identity evidence populated | Yes | `ready_for_reviewed_adapter` |
| Tags/manual labels | Direct import/provenance tools present | `image_tags` populated | Yes | `ready_for_reviewed_adapter` |
| Captions | No producer in the exact scoped root | No proven authoritative caption storage | No | `unknown_requires_review` |
| Export/report | Multiple report tools present | Filesystem reports | N/A | `usable_manually` |
| Pose/stick-figure evidence | Historical producers and rows present | Historical pose storage populated | Not scheduled | `historical_quarantined` |

## Unsafe And Historical Tools

Static source inspection marks scripts when it finds direct SQLite mutations, source moves/deletes/renames, derivative image writes, or EXIF/XMP mutation. These findings are warnings, not authorization to run the scripts. Direct production writers include old embedding, identity, tag, watermark, and hash producers that predate controlled-writer contracts. Source-organization and censoring tools can move, delete, or create image files.

Pose, stick-figure, line-segment, RTMW, and YOLO-pose processing remains historical, experimental, and quarantined. Existing rows remain readable evidence, but pose is not a completion requirement and must not be scheduled for new files. Manual labels may replace unreliable inference later.

## Newest-File Gaps

When explicit file IDs are absent, `--latest-file-limit` selects `files.file_id` in descending order with a hard maximum of 100. Artifact states are exactly `valid_present`, `row_present_unvalidated`, `missing`, or `unavailable`. Only `valid_present` can count as completed without further review. A row is valid only when available status, payload, usability/dimensions, model, version, and provenance fields support that conclusion.

The corrected sample selected the newest 25 rows deterministically. Independent results were:

| Artifact | Sample result |
| --- | --- |
| Exact SHA-256 | 25 `valid_present` |
| Decode validity | 15 `valid_present`, 10 `row_present_unvalidated` |
| Dimensions/basic metadata | 15 `valid_present`, 10 `row_present_unvalidated` |
| EXIF/Windows metadata | 25 `unavailable` |
| Face embedding | 13 `valid_present`, 2 `row_present_unvalidated`, 10 `missing` |
| Body/crop evidence | 15 `valid_present`, 10 `missing` |
| Global image embedding | 15 `valid_present`, 10 `missing` |
| Outfit evidence | 13 `row_present_unvalidated`, 12 `missing`; generic region embeddings are not outfit proof |
| Setting evidence | 15 `row_present_unvalidated`, 10 `missing`; global embeddings are not setting-specific proof |
| Watermark evidence | 25 missing |
| Blur/quality evidence | unavailable |
| NSFW evidence | unavailable |
| Identity links | 25 missing |
| Tags | 25 missing |
| Perceptual hash | 15 `valid_present`, 10 `missing` |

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
