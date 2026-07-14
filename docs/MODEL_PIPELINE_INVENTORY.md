# Model Pipeline Inventory

This document summarizes the read-only inventory for the image-processing scripts, model artifacts, SQLite contracts, and processing-gap logic that exist today. The authoritative detailed report is generated locally under `reports/model_pipeline_inventory/` and is ignored by git.

The inventory is read-only:

- production SQLite opens with `mode=ro` and `PRAGMA query_only=ON`;
- no models are run;
- no source images are modified;
- no queue rows or schema changes are written.

## How To Run

Use explicit roots or the matching environment variables. When a value is not supplied, the inventory reports `not_supplied` or `partially_available` instead of guessing a default.

```powershell
$env:PYTHONPATH = "<repo_root>\src"
python tools\inventory_model_pipeline.py `
    --profile production `
    --scripts-root <scripts_root> `
    --pose-pipeline-root <pose_pipeline_root> `
    --hf-cache-root <hf_cache_root> `
    --ig-folder-index <ig_folder_index> `
    --case-file-range 715250 715259 `
    --output "<repo_root>\reports\model_pipeline_inventory\production_inventory.md" `
    --summary
```

Supported environment variables:

- `LIBRARY_MANAGER_SCRIPTS_ROOT`
- `LIBRARY_MANAGER_POSE_PIPELINE_ROOT`
- `LIBRARY_MANAGER_HF_CACHE_ROOT`
- `LIBRARY_MANAGER_IG_FOLDER_INDEX`

## Evidence Sources

| Source | Purpose | Notes |
| --- | --- | --- |
| `<scripts_root>` | Local script/workflow discovery | Optional. Redacted in committed reports. |
| `<pose_pipeline_root>` | Pose model/checkpoint discovery | Optional. Redacted in committed reports. |
| `<hf_cache_root>` | Hugging Face model snapshot discovery | Optional. Redacted in committed reports. |
| `<production_sqlite>` | Production SQLite contract and coverage inspection | Opened read-only only. |
| `<ig_folder_index>` | Optional IG folder metadata export | Optional. Reports `not_supplied` when absent. |

## Current Evidence Snapshot

Fresh production smoke on 2026-07-14 reported:

| Metric | Count |
| --- | ---: |
| Tables | 40 |
| Views | 18 |
| Scripts discovered | 145 |
| Executable scripts | 115 |
| Documentation/reference files | 30 |
| Configuration files | 0 |
| Unknown relevant files | 0 |
| Model artifact files | 10 |
| Unique logical models | 5 |
| Case file IDs inspected | 10 |

## Scripts And Workflows

The inventory now reports scripts separately from documentation/reference files.

| Family | Representative entries | What they do | Status |
| --- | --- | --- | --- |
| Exact hash and duplicate families | `build_asset_hashes.py`, `asset_hash_summary.py` | Compute exact file hashes and duplicate families. | Verified / active |
| Metadata and folder scans | `scan_library_incremental.py`, `IG_tag_scan/ig_tag_scan.py` | Historical scan path and ExifTool folder export. | Legacy / read-only export source |
| Face detection and embeddings | `run_face_queue.py` | Populate Buffalo-L face embeddings and face status. | Verified / active |
| SigLIP embeddings | `run_image_embed_queue.py`, `build_face_crop_embeddings.py` | Populate full-image and face-primary SigLIP embeddings. | Verified / active |
| DINOv3 embeddings | `build_dinov3_visual_embeddings.py` | Populate global and face-primary DINOv3 embeddings. | Verified / active |
| Identity foundation | `build_identity_foundation.py` | Build aliases, centroids, file links, and candidate identity evidence. | Present, but provenance remains mostly unreviewed |
| Perceptual hashes | `build_perceptual_hashes.py` | Populate pHash/dHash evidence and duplicate candidates. | Verified / active |
| Pose queue, derivation, and review tools | `build_person_pose_queue.py`, `run_person_pose_production_chunk.py`, `derive_pose_regions_and_coverage.py`, `derive_pose_orientation_labels.py`, pose review exporters | Historical pose production and review artifacts. | Historical / quarantined / deferred from future workflow |
| Inventory tooling | `inventory_metadata_lifecycle.py`, `inventory_model_pipeline.py` | Read-only inventory reports for metadata/lifecycle and model pipeline evidence. | Read-only reporting |

## Models And Providers

The inventory groups model config, preprocessor, and weight artifacts under logical models instead of counting every file as a separate model.

| Logical model / provider | Evidence | Status |
| --- | --- | --- |
| `buffalo_l` / InsightFace | Face embeddings in `face_embeddings`. | Verified persisted face pipeline |
| `google/siglip2-so400m-patch14-384` | Full-image SigLIP embeddings in `image_embeddings`; face crop embeddings in `build_face_crop_embeddings.py`. | Verified persisted global/face embedding surface |
| `facebook/dinov3-vitl16-pretrain-lvd1689m` | Full-image and face-primary DINOv3 embeddings in `file_visual_embeddings`. | Verified persisted global embedding surface |
| `rtmw_pose384_yolo26n_det` / RTMW pose stack | Pose runs, pose summaries, derived regions, and pose labels. | Historical evidence only; quarantined/deferred |
| `yolo26n-pose.pt` | Local checkpoint copy in `library_index`. | Duplicate checkpoint artifact; not a separate logical model |
| `ExifTool` | IG folder index export source. | External read-only scan source |
| `Ollama / Qwen3-VL` | Visible-only pilot workflow. | Experimental |

Fresh production smoke reported 5 unique logical models across 10 artifact files.

## Database Artifact Contracts

| Table / view | Meaning |
| --- | --- |
| `files` | Authoritative file inventory and per-file processing flags. |
| `roots` | Logical root configuration. |
| `asset_hashes` | Exact hash evidence. |
| `face_embeddings` | Buffalo-L face embeddings and face status. |
| `image_embeddings` | SigLIP full-image embeddings. |
| `file_visual_embeddings` | DINOv3 full-image and face-primary embeddings. |
| `image_tags` | Current flat source-folder tags. |
| `file_identity_links` | File-to-identity links. |
| `identity_aliases` | Identity alias evidence. |
| `candidate_identity_evidence` | Folder/group identity evidence. |
| `face_identity_matches` | Face-to-centroid matches. |
| `person_pose_file_runs` | Pose file-level run status. |
| `person_pose_results` | Whole-body pose blobs and labels. |
| `pose_derived_file_summaries` | File-level pose summary rows. |
| `pose_derived_person_metrics` | Derived per-person pose metrics. |
| `pose_derived_regions` | Derived usable body/crop regions. |
| `pose_derived_labels` | Derived pose labels. |
| `watermark_annotations` | Watermark evidence and crop flags. |
| `perceptual_hashes` | pHash/dHash evidence. |
| `v_search_files` / `v_search_processing_gaps` | Search-facing file projection and gap view. |

## Production Coverage Highlights

| Artifact family | Measured coverage / counts |
| --- | --- |
| Files | 715,259 files total. |
| Exact hashes | 715,249 distinct files with valid exact hashes, or 99.9986% coverage. |
| Face embeddings | 715,249 rows total; face_found dominates, with smaller no_face and read_error buckets. |
| SigLIP embeddings | 688,673 rows total; embedded dominates, with a smaller read_error bucket. |
| DINOv3 embeddings | 711,914 rows total; embedded dominates, with a smaller read_error bucket. |
| Perceptual hashes | 1,430,498 rows total; pHash/dHash are both populated, with decode_error rows for unreadable files. |
| Identity links | 504,590 rows total. |
| Identity aliases | 2,690 rows total. |
| Candidate identity evidence | 2,320 rows total. |
| Face identity matches | 473,075 rows total. |
| Pose runs | 711,914 `person_pose_file_runs` rows and 881,490 `person_pose_results` rows. |
| Pose summaries | 711,914 `pose_derived_file_summaries` rows. |
| Pose regions | 14,852,827 `pose_derived_regions` rows. |
| Watermark annotations | 24,953 rows total. |

The production gap view reports:

| `search_processing_status` | Count |
| --- | ---: |
| `no_pose_person` | 42,212 |
| `face_only_human` | 5,408 |
| `missing_pose_summary` | 3,345 |

## New-File Gap Case Study

The ten newly registered `erome_new` files under file IDs 715250-715259 share the same broad gap pattern:

| file_id | relative_path | exact_hash | metadata/EXIF | face | SigLIP | DINO | tags | identity | watermark | pose_summary |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 715250 | `black\New black\Drekacakez -\Drekacakez m (1).jpg` | missing | pending | missing | missing | missing | missing | missing | missing | missing / legacy ignored |
| 715251 | `black\New black\Drekacakez -\Drekacakez m (10).jpg` | missing | pending | missing | missing | missing | missing | missing | missing | missing / legacy ignored |
| 715252 | `black\New black\Drekacakez -\Drekacakez m (2).jpg` | missing | pending | missing | missing | missing | missing | missing | missing | missing / legacy ignored |
| 715253 | `black\New black\Drekacakez -\Drekacakez m (3).jpg` | missing | pending | missing | missing | missing | missing | missing | missing | missing / legacy ignored |
| 715254 | `black\New black\Drekacakez -\Drekacakez m (4).jpg` | missing | pending | missing | missing | missing | missing | missing | missing | missing / legacy ignored |
| 715255 | `black\New black\Drekacakez -\Drekacakez m (5).jpg` | missing | pending | missing | missing | missing | missing | missing | missing | missing / legacy ignored |
| 715256 | `black\New black\Drekacakez -\Drekacakez m (6).jpg` | missing | pending | missing | missing | missing | missing | missing | missing | missing / legacy ignored |
| 715257 | `black\New black\Drekacakez -\Drekacakez m (7).jpg` | missing | pending | missing | missing | missing | missing | missing | missing | missing / legacy ignored |
| 715258 | `black\New black\Drekacakez -\Drekacakez m (8).jpg` | missing | pending | missing | missing | missing | missing | missing | missing | missing / legacy ignored |
| 715259 | `black\New black\Drekacakez -\Drekacakez m (9).jpg` | missing | pending | missing | missing | missing | missing | missing | missing | missing / legacy ignored |

Additional capabilities were not measurable from these ten rows alone:

- NSFW / nude detection: producer tooling exists locally, but no production indexed score table was confirmed.
- Blur / image-quality / aesthetic scoring: no production indexed coverage was confirmed.
- Pose summary: missing in the view, but the label is a legacy precedence artifact and must not schedule pose work.

## Implementation And Workflow Decisions

| stage | implementation_status | production_population | current_runnability | output_quality | workflow_decision | notes |
| --- | --- | --- | --- | --- | --- | --- |
| exact hash | present | populated | verified | accepted | include | Use for duplicate detection and relocation identity evidence. |
| metadata / filesystem scan | present | partial | mixed | mixed | include | Windows Properties/ExifTool evidence exists in the IG index export, not as a production observation table. |
| face detection | present | populated | verified | mixed | include | Buffalo-L remains the approved persisted face pipeline. |
| face crop SigLIP2 | present | populated | verified | accepted | include | Face crop embeddings are approved person-related evidence. |
| full-image SigLIP2 | present | populated | verified | accepted | include | Approved global-image embedding surface. |
| DINOv3 embeddings | present | populated | verified | accepted | include | Approved global-image embedding surface. |
| perceptual hashes | present | populated | verified | accepted | include | Useful for duplicate review, not the same as exact hashes. |
| identity foundation | present | populated | verified | mixed | include | Identity evidence exists, but provenance is still folder/handle heavy and mostly unreviewed. |
| RTMW / YOLO pose pipeline | present | populated | historical_or_quarantined | mixed_unreviewed | defer | Historical evidence only. Do not treat pose rows as approved future workflow completion evidence. `missing_pose_summary` is a legacy precedence artifact and must not schedule a pose job. |
| pose label preview / review | present | historical_only | historical_or_quarantined | mixed_unreviewed | defer | Historical tools only; not active pipeline stages. |
| label provenance import | present | populated | verified | mixed | include | Current pattern for file/person-level manual assertions. |
| VLM visible-only pilot | present | empty | verified | experimental | defer | Provisional only; not imported into production provenance tables. |
| legacy full-library scan | present | historical_only | historical_or_broken | mixed | exclude | Historical import path; not part of the intended incremental workflow. |

## Proposed Incremental Sequence

1. Controlled registration under an approved logical root with no model execution.
2. Cheap filesystem validation: root containment, path normalization, size, mtime, and supported extension checks.
3. Persist or confirm exact hashes only when required for duplicate detection or later exact-match reuse.
4. EXIF / Windows Properties extraction where useful, using the existing IG folder index export or other approved read-only sources.
5. Approved face detection, face crops, and face embeddings.
6. Approved body crops or body embeddings only if a non-pose producer and storage contract are separately verified; otherwise leave the stage unresolved.
7. SigLIP, DINO, or other validated global embeddings with proven storage contracts.
8. Only scores with verified producers and storage contracts.
9. Metadata / tag normalization, including preserving source-folder observations and provenance splits.
10. Identity/style review and provenance imports, using append-only assertion tables and review sheets.
11. Manual group labels with per-file exceptions and browser-side proposals kept separate from truth.

Pose processing remains historical, quarantined, and deferred from the future workflow.

## Unresolved Questions

- Should `image_tags` remain the production source-folder tag store, or should it later become a migration source for canonical tags?
- Should `missing_pose_summary` stay in the legacy view at all, or should the search view expose more granular missing-artifact precedence without implying a pose job?
- Should `needs_image_embedding` eventually be retired or recalculated from the actual SigLIP/DINO tables?
- Which existing provenance tables should absorb future folder/global annotation proposals without inventing duplicate concepts?
- Can body-position review rely entirely on manual group labels and per-file corrections without reintroducing a pose pipeline?

## Safety Notes

- This inventory is read-only. It does not run models or write production SQLite.
- All production paths are redacted in committed summaries.
- The IG folder index is an external ExifTool export; it is not authoritative SQLite truth.
- `missing_pose_summary` is a legacy view-precedence artifact and must not schedule a pose job.
- RTMW / YOLO pose rows and exports are historical evidence only; they are deferred/quarantined from the future workflow.
