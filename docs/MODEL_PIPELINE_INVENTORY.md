# Model Pipeline Inventory

This document records the read-only inventory for the image-processing toolchain, model artifacts, SQLite contracts, and processing-gap logic used to plan the incremental workflow for newly registered files.

The authoritative, full-detail report is generated locally under `reports/model_pipeline_inventory/` and is ignored by git.

## How To Run

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python tools\inventory_model_pipeline.py `
    --profile production `
    --scripts-root "G:\Programs\scripts" `
    --pose-pipeline-root "G:\Programs\pose_pipeline" `
    --hf-cache-root "G:\Programs\hf_cache" `
    --case-file-range 715250 715259 `
    --output "G:\Programs\library_manager\reports\model_pipeline_inventory\production_inventory.md" `
    --summary
```

The inventory is read-only:

- production SQLite opens with `mode=ro` and `PRAGMA query_only=ON`;
- no models are run;
- no source images are modified;
- no queue rows or schema changes are written.

## Evidence Sources

| Source | Purpose | Notes |
| --- | --- | --- |
| `G:\Programs\scripts` | Local script/workflow discovery | Redacted in reports as `<scripts_root>`. |
| `G:\Programs\pose_pipeline` | Pose model/checkpoint discovery | Redacted in reports as `<pose_pipeline_root>`. |
| `G:\Programs\hf_cache` | Hugging Face model snapshot discovery | Redacted in reports as `<hf_cache_root>`. |
| `G:\Programs\scripts\library_index\library_index.sqlite` | Production SQLite contract and coverage inspection | Opened read-only only. |
| `C:\Users\ajone\Documents\files\ig_folder_index.json` | Optional IG folder metadata export | Reports `not_supplied` unless an explicit path is provided. |

## Scripts And Workflows

| Family | Representative scripts | What they do | Status |
| --- | --- | --- | --- |
| Exact hash and duplicate families | `build_asset_hashes.py`, `asset_hash_summary.py` | Compute exact file hashes and duplicate families. | Working |
| Metadata and folder scans | `scan_library_incremental.py`, `IG_tag_scan/ig_tag_scan.py` | Historical scan/import path and ExifTool folder export. | Legacy / read-only export source |
| Face detection and embeddings | `run_face_queue.py` | Populate Buffalo-L face embeddings and face status. | Working |
| SigLIP embeddings | `run_image_embed_queue.py`, `build_face_crop_embeddings.py` | Populate full-image and face-primary SigLIP embeddings. | Working |
| DINOv3 embeddings | `build_dinov3_visual_embeddings.py` | Populate global and face-primary DINOv3 embeddings. | Working |
| Identity foundation | `build_identity_foundation.py` | Build aliases, centroids, file links, and candidate identity evidence. | Working, but provenance is still folder-heavy and mostly unreviewed |
| Perceptual hashes | `build_perceptual_hashes.py` | Populate pHash/dHash evidence and review candidates. | Working |
| Pose queue and derivation | `build_person_pose_queue.py`, `run_person_pose_production_chunk.py`, `derive_pose_regions_and_coverage.py`, `derive_pose_orientation_labels.py` | Produce pose summaries, region summaries, and pose labels. | Working, bounded, review-driven |
| Review exports and provenance import | `export_pose_review.py`, `export_perceptual_review.py`, `apply_label_provenance_step4.py`, `import_incremental_labels.py` | Generate review bundles and append-only label provenance. | Working, but browser-side proposals remain provisional until imported |
| Experimental VLM pilot | `VLM_Visible_Only_Pilot_Step_6` | Read-only local pilot for visible-only body framing labels. | Experimental |
| Inventory tooling | `inventory_metadata_lifecycle.py`, `inventory_model_pipeline.py` | Read-only inventory reports for metadata/lifecycle and model pipeline evidence. | Read-only reporting |

The production inventory found 138 script/workflow entries under the scripts root.

## Models And Providers

| Provider / model | Evidence | Status |
| --- | --- | --- |
| `buffalo_l` / InsightFace | Face embeddings in `face_embeddings`. | Working |
| `google/siglip2-so400m-patch14-384` | Full-image SigLIP embeddings in `image_embeddings`; face-primary SigLIP embeddings in `build_face_crop_embeddings.py`. | Working |
| `facebook/dinov3-vitl16-pretrain-lvd1689m` | Full-image and face-primary DINOv3 embeddings in `file_visual_embeddings`. | Working |
| `rtmw_pose384_yolo26n_det` / RTMW pose stack | Pose runs, pose summaries, derived regions, and pose labels. | Working, but the stick-figure / line-segment experiments remain deferred |
| `yolo26n-pose.pt` | Local checkpoint referenced from `G:\Programs\scripts\library_index`. | Working |
| `ExifTool` | IG folder index export source. | Working as an external read-only scan export |
| `Ollama / Qwen3-VL` | Visible-only pilot workflow. | Experimental |

The production inventory found 10 model-artifact entries across the pose pipeline, Hugging Face cache, and scripts workspace.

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

The production schema inspection found 40 tables and 18 views.

## Production Coverage Highlights

| Artifact family | Measured coverage / counts |
| --- | --- |
| Files | 715,259 files total. |
| Exact hashes | 715,249 distinct files with valid exact hashes, or 99.9986% coverage. |
| Face embeddings | 715,249 rows total; status breakdown is dominated by `face_found`, with smaller `no_face` and `read_error` buckets. |
| SigLIP embeddings | 688,673 rows total; `embedded` dominates, with a smaller `read_error` bucket. |
| DINOv3 embeddings | 711,914 rows total; `embedded` dominates, with a smaller `read_error` bucket. |
| Perceptual hashes | 1,430,498 rows total; `phash64` and `dhash64` are both populated, with `decode_error` rows for unreadable files. |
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
| --- | --- |
| `no_pose_person` | 42,212 |
| `face_only_human` | 5,408 |
| `missing_pose_summary` | 3,345 |

## New-File Gap Case Study

The first ten registered files under `erome_new` were inspected by file ID range in the read-only inventory. They currently have:

- no face embeddings;
- no SigLIP embeddings;
- no DINO embeddings;
- no identity links;
- no image tags;
- no watermark annotations;
- no pose summary rows;
- no pose runs or pose-derived regions.

The gap precedence still reports `missing_pose_summary` for those files because `v_search_files` checks for the absence of `pose_derived_file_summaries` before the later pose-related conditions. That is a precedence artifact, not evidence that the missing face/SigLIP/DINO work is complete.

## Working / Unknown / Deprecated Stages

| Stage | Status | Notes |
| --- | --- | --- |
| Exact hash | Working | Exact hashes are measured separately and are not assumed to be complete for every file. |
| Metadata / filesystem scan | Working | The legacy scan/import path exists, but the IG folder export is the safer read-only evidence source. |
| Face detection | Working | Buffalo-L is the persisted face pipeline. |
| Face crop SigLIP2 | Working | Face-primary embedding rows exist. |
| Full-image SigLIP2 | Working | Current global-image embedding surface. |
| DINOv3 embeddings | Working | Both full-image and face-primary targets are populated. |
| Perceptual hashes | Working | Useful for duplicate review, not the same as exact hashes. |
| Identity foundation | Working but provisional | Folder/handle-heavy provenance remains unreviewed. |
| Pose production | Working | Mature, bounded, and review-driven. |
| Pose label preview / review | Working but provisional | Useful for human review, not truth on its own. |
| Label provenance import | Working | Append-only assertions only. |
| VLM visible-only pilot | Experimental | Local-only read path. |
| Legacy full-library scan | Deprecated | Historical import path, not part of the intended incremental workflow. |

## Proposed Incremental Sequence

1. Controlled registration under an approved logical root with no model execution.
2. Cheap filesystem validation: containment, path normalization, size, mtime, and supported extension checks.
3. Persist or confirm exact hashes only when required for duplicate detection or later exact-match reuse.
4. EXIF / Windows Properties extraction where useful, using the existing IG folder index path rather than a new blind scanner.
5. Valid face and body artifact stages: face detection, face embeddings, pose rows, pose-derived metrics, and region summaries.
6. Useful global embeddings: SigLIP first, then DINOv3 where those rows are already proven compatible.
7. Selected scores that already have working producers, such as perceptual hashes and other bounded duplicate evidence.
8. Metadata / tag normalization, including preserving source-folder observations and provenance splits.
9. Identity/style review and provenance imports, using append-only assertion tables and review sheets.
10. Optional manual labels and folder/group exceptions, with browser-side proposals kept separate from truth.
11. Pose processing stays bounded and review-driven; the unsuccessful stick-figure / line-segment experiments remain deferred.

## Unresolved Questions

- Should `image_tags` remain the production source-folder tag store, or should it later become a migration source for canonical tags?
- Should `missing_pose_summary` stay the top-level gap label, or should the search view expose more granular missing-artifact precedence?
- Should `needs_image_embedding` eventually be retired or recalculated from the actual SigLIP/DINO tables?
- Which existing provenance tables should absorb future folder/global annotation proposals without inventing duplicate concepts?
- Can the pose pipeline keep using current labels while deferring the unsuccessful stick-figure / line-segment experiments entirely?

## Safety Notes

- This inventory is read-only.
- All production paths are redacted in the committed report.
- The IG folder index is an external ExifTool export; it is not authoritative SQLite truth.
- `missing_pose_summary` is a derived gap state, not proof that other artifact families are complete.
- Pose experiments that relied on stick-figure or line-segment artifacts remain deferred.
