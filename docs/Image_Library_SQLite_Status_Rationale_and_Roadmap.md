# Image Library Intelligence SQLite Status, Rationale, and Roadmap

**Database:** `G:\Programs\scripts\library_index\library_index.sqlite`  
**Primary platform:** Windows  
**Authoritative store:** SQLite  
**Document status:** Updated project record and forward plan  
**Last major completed database stage:** Step 4 label provenance  
**Latest read-only analysis stage:** Step 5 R2 embedding-guided review queue

---

## 1. Executive summary

The SQLite database has progressed from a large image inventory into a multi-model library intelligence system with:

- universal file inventory;
- exact and perceptual duplicate evidence;
- face detection and face embeddings;
- DINOv3 and SigLIP2 image embeddings;
- full-library person detection and pose estimation;
- pose-derived body-region metrics;
- query-oriented search views;
- append-only label provenance;
- provisional pose/orientation labels with source tracking;
- embedding-guided review queues.

The current system is strong at:

- locating files;
- finding exact and near duplicates;
- retrieving visually or semantically similar images;
- finding similar faces;
- recording model outputs;
- preserving label provenance;
- identifying processing gaps.

The system is not yet complete for:

- reliable visible-only anatomy;
- reliable posture classification in difficult scenes;
- Google Photos-style people management;
- EXIF tag normalization;
- root relocation;
- staged intake from EroMe 1 to EroMe 2 and decided;
- dataset usage tracking;
- API and agent control;
- FiftyOne workflow integration.

The next phase should not be another universal model run. It should be the application and data-foundation layer that makes the existing database manageable, incremental, relocation-safe, and agent-accessible.

---

## 2. Current scale and processing scope

Counts vary slightly between stages because some tables cover files, some cover detected people, some cover only successfully embedded rows, and some were generated at different snapshots.

### Library and pose scope

- Frozen manifests: approximately **711,804 files**
- Pose-derived file summaries: approximately **711,914**
- Person metrics: **881,490 person instances**
- Pose status:
  - posed: **664,186**
  - no person: **46,878**
  - read/decode errors: **740**
  - inference errors: **0**

### Step 5 R2 embedding review scope

- Full-image DINO source table: `file_visual_embeddings`
- DINO model: `facebook/dinov3-vitl16-pretrain-lvd1689m`
- Dimension: **1024**
- Embedded rows available during Step 5 R2: **711,174**
- Primary-person rows scanned: **664,294**
- Review queue rows: **1,000**
- Queue clusters: **50**
- Known failure seeds resolved: **3 of 3**
- Main database changed: **False**
- Main WAL changed: **False**

---

## 3. Existing model and index foundation

### Face system

- InsightFace Buffalo-L
- 512-dimensional face embeddings
- Primary use:
  - identity similarity;
  - face candidate retrieval;
  - people clustering;
  - Google Photos-style person suggestions.

### SigLIP2

- Full-image semantic embeddings
- Face-primary embeddings also available
- Primary use:
  - text-to-image search;
  - semantic filtering;
  - broad concept retrieval.

### DINOv3

- Full-image visual embeddings
- Face-primary embeddings also available
- Full-image table used by Step 5 R2: `file_visual_embeddings`
- Model: `facebook/dinov3-vitl16-pretrain-lvd1689m`
- 1024-dimensional normalized vectors
- Primary use:
  - visual similarity;
  - duplicate/edit retrieval;
  - pose and composition neighbor search;
  - labeled-neighbor propagation;
  - clustering and diverse review selection.

### Duplicate evidence

- SHA-256 exact families
- pHash
- dHash
- copy roles
- visual similarity support through DINO

The system can already distinguish exact copies from broader visual similarity. Future work should add explicit edited-copy and watermark-variant relationships.

---

## 4. Universal detector and pose work

### Detector and pose candidate

```text
candidate_id: rtmw_pose384_yolo26n_det
detector: YOLO26n
pose model: RTMW 384x288
```

### Pose-derived region policy

```text
pose_regions_rtmw133_upright_v1
```

Results:

- 711,914 file summaries
- 881,490 person metrics
- structural validation clean
- no more universal pose inference is currently needed.

### Why this work was done

The goal was to obtain:

- person presence;
- person count;
- keypoint geometry;
- approximate body coverage;
- posture and orientation signals;
- body-region search support.

This created a useful geometric foundation, but it also exposed an important limitation: pose keypoint confidence does not mean literal visibility.

---

## 5. SQLite index work

### Completed index

```sql
CREATE INDEX idx_pose_summary_candidate_policy_human_count_file
ON pose_derived_file_summaries(
    candidate_id,
    derivation_policy_version,
    human_present_combined,
    person_count,
    file_id
);
```

### Result

- database size increased by approximately **48.95 MiB**
- query performance improved by approximately **50×**
- `PRAGMA quick_check`: OK
- foreign-key violations: 0
- WAL growth: 0

### Existing region index

```text
idx_pose_derived_regions_candidate
```

Prefix:

```text
candidate_id
crop_policy_version
region_type
region_usable
```

### Why the index was added

The search and queue builders repeatedly filter by:

- candidate;
- policy;
- human presence;
- person count;
- file.

The index turns an expensive scan into a practical query path without changing result semantics.

---

## 6. Search views

The corrected Step 2 package created and verified eight search views:

```text
v_search_files
v_search_file_identities
v_search_identities
v_search_people
v_search_body_regions
v_search_identity_region_inventory
v_search_exact_families
v_search_processing_gaps
```

### Why views were added

The raw schema spans many model and processing tables. Search views provide stable query surfaces for:

- future APIs;
- FiftyOne;
- scripts;
- local agents;
- reports;
- debugging.

They reduce the need for every client to understand the internal joins.

---

## 7. Pose and orientation label history

### Version 1

Policy:

```text
pose_orientation_rtmw133_geometry_v1
```

Created:

```text
pose_label_policies
pose_derived_labels
v_search_pose_labels
```

Version 1 was structurally valid but semantically poor:

- almost every image became `full_body`;
- rear and hidden-face detection was ineffective;
- crouch/squat was overproduced.

Version 1 remains preserved as experimental history.

### Version 2 R2 provisional

Policy:

```text
pose_orientation_region_metrics_v2_r2_provisional
```

Coverage:

- 881,490 rows
- no structural duplicates
- no null-key failures
- strict checks passed.

Representative distributions:

```text
three_quarter_body: 538,848
full_body_confirmed: 140,857
mostly_full_body: 64,483
crop_uncertain: 35,178
lower_body_or_head_cropped: 32,616
portrait_or_tight: 26,375
upper_body: 25,474
partial_body: 17,659
```

Posture:

```text
standing_likely: 475,756
seated_or_crouched_likely: 266,297
posture_uncertain: 82,715
```

### Known semantic failures

Manual review found important errors:

1. A kneeling person was labeled full-body and standing.
2. A standing person in a long dress was labeled cropped and seated.
3. A tight reclining upper-body image was credited with visible legs and feet.

### Why these failures occur

RTMW provides 2D landmarks and confidence values. It does not directly prove that an anatomical part is visibly present in the pixels.

A model can predict where a hidden foot probably is. That is useful for pose geometry but not for visible-only labeling.

### Decision

The current labels remain useful as provisional evidence. They must not be treated as literal visibility truth.

---

## 8. Visibility strategy

The system now uses this vocabulary:

```text
visible
not_visible
uncertain
not_evaluated
```

Definitions:

- `visible`: pixel-supported evidence exists.
- `not_visible`: an appropriate reviewer or model checked and did not see it.
- `uncertain`: checked but ambiguous.
- `not_evaluated`: no suitable model or reviewer has checked it.

### Future model strategy

No full-library segmentation or VLM run is planned immediately.

Preferred approach:

- test human parsing/segmentation on small batches;
- use Qwen3-VL or another VLM on selected review queues;
- process new images incrementally;
- process difficult examples as encountered;
- store compact visible-parts summaries;
- avoid saving giant masks or probability tensors unless needed.

### Qwen status

- Local Ollama is recently updated.
- A Step 6 visible-only Qwen3-VL pilot package has been prepared.
- The pilot is designed for 200 balanced images.
- It does not open or modify SQLite.
- Model availability and speed should be confirmed by preflight and pilot output.
- A universal Qwen run would take too long and is not recommended.

---

## 9. Label provenance — Step 4

Package:

```text
Label_Provenance_Step_4
```

Applied results:

- source rows read: **881,490**
- R2 provisional rows written: **881,490**
- database size: approximately **31.36 GiB → 32.66 GiB**
- growth: approximately **1.30 GiB**
- elapsed: approximately **5.62 minutes**
- quick check: OK
- foreign-key violations: 0

### Created views

```text
v_person_label_assertions_current
v_person_label_overrides_core_wide
v_person_labels_resolved
v_person_label_history
v_person_label_disagreements
v_person_label_review_queue
v_search_person_labels_resolved
v_search_pose_labels_resolved
v_label_source_usage
```

### Current resolved query

```sql
SELECT *
FROM v_search_person_labels_resolved;
```

### Why provenance was added

The system needs to know:

- what value is currently resolved;
- which source produced it;
- what older sources said;
- whether sources disagree;
- whether a manual decision exists;
- whether a VLM or segmentation result later supersedes a pose heuristic.

Each field can be overridden independently. Manual, VLM, segmentation, and pose sources remain distinct and append-only.

No model is allowed to silently overwrite a manual decision.

---

## 10. Step 5 R2 embedding-guided review queue

Step 5 R2 created a read-only 1,000-person review queue using existing DINO embeddings.

Selection groups:

```text
easy_controls: 50
framing_edge_cases: 120
full_body_audit: 150
orientation_edge_cases: 50
posture_edge_cases: 80
seed_neighbors: 180
three_quarter_audit: 120
uncertain: 250
```

Outputs:

```text
embedding_review_queue.csv
embedding_review_queue.html
embedding_model_inventory.csv
seed_resolution.csv
```

### Safety

- SQLite opened read-only.
- `PRAGMA query_only=ON`.
- No model was run.
- No source image changed.
- No database row, view, table, index, or policy changed.

### Why Step 5 matters

The queue provides a diverse test set for:

- manual review;
- VLM testing;
- posture correction;
- visible-only labeling;
- embedding-neighbor propagation;
- future small classifiers.

The opening 50 HTML cards were intentionally `easy_controls`, which made the gallery initially look like every image was labeled standing. The full queue contains multiple posture classes.

---

## 11. Embedding-guided label propagation

A future supervised-neighbor workflow can use confirmed examples:

```text
standing
seated
crouching_or_squatting
kneeling
reclining
bent_or_dynamic
uncertain
```

Suggested starting reference set:

- 50–100 diverse examples per posture;
- approximately 300–600 confirmed examples total.

For an unlabeled image:

1. retrieve nearest labeled DINO neighbors;
2. apply framing and geometry filters;
3. inspect vote agreement and similarity strength;
4. create a provisional suggestion;
5. send medium-confidence cases to review;
6. never overwrite manual truth.

Possible initial policy:

```text
manual label: confirmed
reviewed VLM result: confirmed
embedding agreement >= 85%: strong suggestion
embedding agreement 65–84%: review
embedding agreement < 65%: no suggestion
```

Whole-image DINO can sometimes match identity, clothing, or background instead of posture. A later improvement can compute primary-person-crop DINO embeddings only for reference and candidate sets rather than rerunning the full library.

---

## 12. EXIF and metadata direction

EXIF and Windows Properties tags can be added or changed at any time.

The future scanner should track both:

```text
content identity
metadata fingerprint
```

When metadata changes:

1. detect the new metadata fingerprint;
2. import the new observation;
3. preserve old observations in history;
4. rerun canonical tag normalization;
5. update search surfaces.

### Required metadata layers

1. Original EXIF/Windows observation
2. Canonical searchable tag
3. AI/model assertion
4. Manual decision

Example:

```text
Original value: CHina
Canonical value: china
Source: EXIF
Normalization rule: casefold_exact
```

The original string must remain auditable.

### Tag normalization requirements

The future schema should support:

- canonical tags;
- aliases;
- case normalization;
- punctuation and spacing normalization;
- reviewed misspellings;
- fuzzy suggestions;
- reversible bulk changes;
- optional EXIF writeback as a separate explicit operation.

Examples:

```text
china
Chinese
CHina
chineese
```

Concepts should remain distinct when necessary:

```text
country: china
nationality_or_origin: chinese
region: east_asian
```

---

## 13. Root and path limitations in the current system

The library may later move to another drive. Absolute paths must not be the long-term identity of an image.

The future system should use:

```text
root_id
relative_path
asset_id
file/version identity
```

Example:

```text
root_id: ig_main
root_path: G:\photo_data\working_sets\ig
relative_path: joialexandri\image123.jpg
```

If the root moves:

```text
root_path: H:\image_library\ig
```

the asset IDs, tags, people, embeddings, duplicates, datasets, and history must remain valid.

---

## 14. Renames and movement between EroMe 1 and EroMe 2

Renaming is expected and must not create a new identity when the content is unchanged.

Future reconciliation should use:

- SHA-256;
- perceptual hashes;
- dimensions;
- file size;
- historical path evidence;
- metadata fingerprint;
- visual similarity when necessary.

A rename or move should become a location event:

```text
EroMe 1\random123.jpg
→
EroMe 2\joi_red_dress_01.jpg
```

The same asset should retain all processing and history.

### Recommended staged processing policy

#### EroMe 1

Cheap intake only:

- inventory;
- EXIF;
- SHA-256;
- pHash/dHash;
- filename parsing;
- exact duplicates;
- tombstone checks;
- pipeline status.

#### EroMe 2

Run missing:

- DINO;
- SigLIP;
- face detection;
- face embeddings;
- identity suggestions;
- selected quality tests.

#### IG

Incremental permanent-archive processing.

#### decided

Eventually fully processed.

---

## 15. Quality model lessons

Earlier blur and watermark detectors were not reliable enough to trust as final labels.

### Blur

A better design should separate:

```text
face sharpness
primary-person sharpness
background blur
motion blur
overall resolution
skin smoothing
```

Possible labels:

```text
sharp_subject_blurred_background
intentional_soft_focus
motion_blur
out_of_focus_subject
heavy_smoothing
uncertain
```

A single global blur score is insufficient.

### Watermarks

Future watermark evidence should combine:

- OCR;
- repeated corner overlays;
- duplicate comparison;
- text in one variant but not another;
- localized difference masks;
- DINO/pHash similarity.

Use:

```text
watermark_present_candidate
watermark_removed_candidate
text_in_scene
uncertain_overlay
```

These should remain provisional until reviewed.

---

## 16. Future asset and root foundation

The next major database layer should add or formalize:

```text
library_roots
assets
asset_versions
asset_locations
asset_events
model_processing_status
metadata_observations
metadata_fingerprints
canonical_tags
tag_aliases
tag_assertions
tag_normalization_batches
pipeline_status
tombstones
duplicate_policies
agent_jobs
audit_operations
```

### Why this layer is needed

It will make the system:

- rename-safe;
- move-safe;
- drive-relocation-safe;
- incremental;
- EXIF-change aware;
- API friendly;
- agent controllable;
- suitable for staged EroMe processing;
- suitable for the untouched 20–30k-image root.

SQLite remains authoritative. JSON/JSONL should be exports, reports, recovery aids, and dataset manifests.

---

## 17. People and identity roadmap

Future tables and views should support:

```text
people
person_names
person_aliases
identity_assertions
identity_exclusions
folder_person_priors
identity_merge_history
identity_split_history
source_events
```

Required behavior:

- choose a primary display name;
- retain aliases and handles;
- use dominant IG folder identities as priors;
- support face-based candidate suggestions;
- exclude unrelated images and subfolders;
- associate faceless images through context without pretending face confirmation;
- preserve exclusions above future automatic suggestions;
- track all evidence and sources.

---

## 18. Dataset registry roadmap

Dataset tracking belongs in the foundation because the system must know how often images are used.

Future objects:

```text
datasets
dataset_versions
dataset_memberships
dataset_renditions
caption_versions
dataset_archives
training_runs
training_outputs
dataset_usage_policies
```

Each dataset membership should retain:

- asset;
- exact file/version;
- crop or rendition;
- caption;
- caption policy;
- identity;
- selection reason;
- duplicate family;
- source root and relative path;
- added by;
- inclusion/exclusion history.

### Dataset manifests

Every dataset version should export:

```text
dataset_manifest.jsonl
dataset_summary.json
captions/
```

### Overuse protection

The dataset builder should check:

- exact asset reuse;
- duplicate-family sibling reuse;
- crop reuse;
- watermark-variant reuse;
- previous use in the same project;
- protected anchor exemptions.

---

## 19. API and agent roadmap

The recommended architecture is:

```text
SQLite
    ↓
local FastAPI/OpenAPI service
    ↓
FiftyOne, scripts, local agents, GPT/cloud agents
```

Possible endpoints:

```text
GET  /people
GET  /people/{id}/candidates
POST /people/{id}/aliases
POST /identity-assignments
POST /identity-exclusions

GET  /tags/search
POST /tags/normalize/preview
POST /tags/normalize/apply

POST /roots/scan
GET  /processing/missing
POST /jobs/embedding

POST /datasets/draft
POST /datasets/{id}/version
GET  /datasets/{id}/usage

POST /assets/promote
POST /assets/reject
POST /tombstones
```

### Safety requirements

Every write operation should support:

```text
dry_run
operation_id
requested_by
reason
preview
affected count
confirmation token
audit record
undo or compensating action
```

Agents must not modify the database directly.

---

## 20. FiftyOne roadmap

FiftyOne should become the visual client for:

```text
Library
People
Tags
Duplicates
Datasets
Processing
Review
```

The UI should be read-only first.

Write features should be added only after the user can inspect the interface and validate the data model.

---

## 21. Recommended implementation phases

### Phase 0 — discovery

- inspect current schema and scripts;
- document existing reusable tables;
- create test fixtures;
- do not modify production.

### Phase 1 — roots and assets

- logical roots;
- stable assets;
- locations and events;
- read-only API;
- relocation tests.

### Phase 2 — incremental intake

- root scans;
- EXIF changes;
- hashes;
- move/rename reconciliation;
- missing-work queues;
- JSONL manifest exports.

### Phase 3 — tags

- canonical tags;
- aliases;
- normalization previews;
- reversible apply;
- optional EXIF writeback.

### Phase 4 — people

- names and aliases;
- face search;
- folder priors;
- exclusions;
- merge/split history.

### Phase 5 — datasets

- versions;
- captions;
- usage tracking;
- archive viewing;
- training runs.

### Phase 6 — FiftyOne UI

- panels and operators;
- read-only first;
- controlled writes later.

### Phase 7 — agents

- read and proposal tools;
- approved metadata writes;
- dataset drafting;
- carefully controlled filesystem actions.

---

## 22. Immediate next steps

1. Back up the production database after the completed Step 4 provenance expansion.
2. Keep Step 5 R2 outputs as the initial review and test corpus.
3. Run the Step 6 Qwen pilot only as a small evaluation, not a universal job.
4. Produce a Codex onboarding repository with:
   - `AGENTS.md`;
   - architecture documents;
   - data model;
   - API requirements;
   - implementation phases;
   - test requirements.
5. Begin with discovery and a test fixture rather than production migrations.
6. Register all logical roots, including the untouched 20–30k-image root.
7. Build relocation-safe asset/location tracking before the FiftyOne write interface.
8. Include EXIF normalization and dataset usage tracking from the beginning.

---

## 23. Permanent project rules

- SQLite is authoritative.
- JSON and JSONL are exports, manifests, fixtures, or recovery aids.
- Never silently delete, overwrite, move, rename, or write EXIF.
- Never run development migrations directly against production.
- Never overwrite manual decisions with model output.
- Never convert AI suggestions into confirmed truth automatically.
- Keep provenance for every tag, identity, posture, and visibility assertion.
- Use logical roots and relative paths.
- All substantial jobs must be resumable and idempotent.
- All substantial jobs must produce a human-readable report and machine-readable manifest.
- Missing files are not automatically deleted assets.
- The user must be able to preview and audit every broad change.
