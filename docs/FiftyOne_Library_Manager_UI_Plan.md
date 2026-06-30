# FiftyOne Library Manager UI Plan

**Project:** Image Library Intelligence  
**Primary interface:** FiftyOne plugin/add-on  
**Authoritative storage:** SQLite  
**Deployment target:** Local Windows workstation  
**Status:** Product and UX plan; implementation not yet started

---

## 1. Purpose

The FiftyOne interface should become the visual control center for a large image library without making FiftyOne itself the source of truth.

The interface should make it easy to:

- identify and manage people in a Google Photos-like way;
- search by face, tags, source, folders, quality, posture, and dataset usage;
- review strong identity candidates without accepting weak guesses;
- remove unrelated images from a person's collection without deleting them;
- normalize inconsistent EXIF and Windows tags;
- track duplicates, edits, watermark variants, and intentionally preserved copies;
- follow images as they move through EroMe 1, EroMe 2, IG, decided, and dataset archives;
- inspect datasets, captions, image usage, and training history;
- allow local or cloud agents to propose and perform controlled actions through an API;
- keep every decision reversible, attributable, and auditable.

The interface should remain visually simple. Technical evidence, aliases, model provenance, and history should be available in details panels rather than shown everywhere by default.

---

## 2. Architecture

```text
SQLite database
    ↓
Local library service/API
    ↓
FiftyOne plugin
    ├── People
    ├── Library
    ├── Tags
    ├── Duplicates
    ├── Datasets
    ├── Processing
    └── Review queues

Other API clients
    ├── local agents
    ├── GPT/cloud agents
    ├── command-line tools
    ├── scheduled intake jobs
    └── future desktop or web clients
```

### Core rule

FiftyOne is the user interface and visual review environment. SQLite remains authoritative.

The plugin should call a local API instead of implementing business rules directly. This allows the same functions to be used by FiftyOne, scripts, local LLMs, cloud GPTs, and future interfaces.

The local FastAPI service is the control and policy boundary. Model providers may be local or cloud, but they must use provider adapters and controlled tool contracts. Cloud providers never receive unrestricted SQLite, filesystem, shell, Python, or write access.

Absolute paths and drive letters are operational configuration only. A future SSD relocation must preserve stable IDs, relative paths, embeddings, identities, aliases, exclusions, tags, duplicate relationships, model outputs, captions, datasets, reviews, tombstones, and history.

---

## 3. Main navigation

Recommended top-level sections:

```text
Library
People
Tags
Duplicates
Datasets
Processing
Review
```

### Library

General image browsing and search across managed roots.

### People

Google Photos-style identity management.

### Tags

Canonical tags, aliases, EXIF values, spelling normalization, and bulk tagging.

### Duplicates

Exact copies, near duplicates, crops, edits, watermark variants, and preservation policies.

### Datasets

Dataset versions, captions, usage history, archives, and training runs.

### Processing

New files, missing hashes, missing embeddings, failed jobs, and root scan status.

### Review

Identity candidates, posture/visibility corrections, tag conflicts, duplicate decisions, and agent proposals.

---

## 4. People interface

The visible feature should be called **People**. Internally, the database can use identity terminology.

### People gallery

Each person card should show only the most useful information:

```text
Joi Alexandri
2,184 confirmed images
173 suggestions
12 excluded
```

Suggested filters:

- confirmed people;
- unnamed people;
- needs review;
- suggested merges;
- recently changed;
- folders without an assigned dominant person.

### Person detail page

Recommended tabs:

```text
Confirmed
Suggested
Needs review
Excluded
Folders
Duplicates
Datasets
History
```

A collapsed **Details** drawer can contain:

- primary display name;
- aliases;
- social handles;
- source-specific names;
- identity IDs;
- assignment statistics;
- model and threshold information;
- merge and split history.

Aliases should not dominate the UI.

### Primary name and aliases

A person can have multiple names or handles:

```text
Primary display name: Joi Alexandri

Aliases:
joialexandri
joi_alexandri
++joialexandri
older Twitter handle
EroMe page title
```

The user chooses the primary display name. All aliases remain searchable and usable by filename and folder matching.

---

## 5. Face-based identity suggestions

From an image or detected face, the interface should provide:

```text
Find this person
```

The result should show grouped person candidates rather than a random wall of images.

Example:

```text
Suggested person: Joi Alexandri
Face similarity: 0.86
Alias match: joialexandri
Folder prior: 94% dominant
Same source event: yes
```

### Evidence priority

1. Manual confirmed identity
2. Strong face embedding match
3. Confirmed duplicate-family relationship
4. Folder dominant-person prior
5. Filename or alias match
6. Source-event or timestamp relationship
7. General DINO/SigLIP visual similarity

Face identity should primarily use the existing InsightFace embeddings. DINO and SigLIP can support retrieval and context, but should not be treated as identity proof.

### Candidate statuses

```text
confirmed_manual
confirmed_face
probable_source_context
probable_visual_context
suggested
excluded
unassigned
```

No model suggestion becomes confirmed automatically.

---

## 6. Folder-based identity adoption

Most IG folders contain one main person. The interface should use that as strong evidence without assuming every image belongs to that person.

Example:

```text
Folder: ig\joialexandri
Proposed primary person: Joi Alexandri
Dominant face cluster: 91%
```

Available action:

```text
Adopt dominant person from folder
```

The operation should:

- assign the dominant cluster as confirmed or provisional according to policy;
- place weak matches and conflicting faces into review;
- keep faceless or body-only images as source-context associations;
- allow unrelated images and subfolders to be excluded;
- retain exclusions so the same images are not repeatedly suggested later.

### Removing unrelated images

Actions:

```text
Remove from this person
Exclude selected from this person
Exclude this subfolder from folder prior
```

These actions should not delete files. They should create identity exclusions that outrank future folder or embedding suggestions.

---

## 7. Body-only and faceless images

A faceless image can still be associated with a person through context, but the interface must distinguish context from facial confirmation.

Possible evidence:

- same folder;
- filename handle;
- same source post or timestamp sequence;
- duplicate of a confirmed image;
- same clothing or scene sequence;
- body similarity;
- manual decision.

Example status:

```text
Person: Joi Alexandri
Basis: source context
Confidence: probable
Face confirmed: no
```

The UI should never imply that a face model confirmed an image when no usable face was present.

---

## 8. Filename and source intelligence

The system should parse filenames and folders to extract:

```text
platform
account handle
display name
source post/media ID
timestamp
sequence number
folder title
possible aliases
```

It should recognize:

- account names embedded in filenames;
- matching folder names;
- fuzzy alias matches;
- EroMe page names;
- IG or Twitter handles;
- files created within the same second or close time range;
- groups of files downloaded from the same page;
- recurring scraper naming patterns;
- suspicious placeholder timestamps and number-only names.

Deterministic parsing and normalization should be used first. LLMs can help interpret unusual names, but should not be required for ordinary parsing.

---

## 9. Source-event grouping

Files that likely belong to one post, page, scrape event, or capture session should be grouped.

Suggested structure:

```text
source_event_id
platform
account
timestamp range
source media/post ID
folder/page source
associated files
```

This helps with:

- body-only images;
- multiple crops from one post;
- watermark and non-watermark versions;
- matching an EroMe copy to an IG or Twitter copy;
- identifying files from the same page or date sequence.

The event relationship is supporting evidence, not automatic identity proof.

---

## 10. Tags interface

The tag system must preserve original metadata while providing normalized search.

### Tag layers

1. Original EXIF or Windows Properties values
2. Canonical searchable tags
3. AI/model suggestions
4. Manual confirmed tags

Example:

```text
Original EXIF: CHina
Canonical tag: china
Normalization source: casefold rule
```

### Canonical tags and aliases

```text
Canonical: chinese

Aliases:
Chinese
CHinese
chineese
chinees
```

The interface should support:

- exact normalization;
- case and punctuation normalization;
- reviewed misspelling aliases;
- fuzzy suggestions for ambiguous terms;
- preview before applying a broad change;
- reversible normalization batches.

The system should distinguish concepts where needed:

```text
country: china
nationality_or_origin: chinese
region: east_asian
```

### Fast tag entry

Desired interaction patterns:

- click tag chips;
- apply one tag to a multi-selection;
- drag images onto a tag;
- drag a selection onto a person;
- keyboard shortcuts;
- favorite and recent tags;
- type-to-search aliases;
- bulk preview before apply;
- quick conflict review.

Example preview:

```text
40 images selected
37 receive new canonical tag: chinese
2 already contain chinese
1 has a conflicting tag: japanese
```

EXIF writeback should be a separate explicit operation.

---

## 11. Duplicate interface

Duplicate management should use relationships, not only deletion recommendations.

### Duplicate relationship types

```text
exact_copy
recompressed_copy
resized_copy
crop_variant
edited_copy
watermark_added
watermark_removed_candidate
visually_similar_not_duplicate
```

### Watermark-aware comparison

Possible evidence:

- SHA-256;
- pHash/dHash;
- DINO similarity;
- aligned image content;
- same dimensions or aspect ratio;
- OCR/text present in one copy but absent in another;
- differences concentrated in a corner or overlay region.

The system should use `watermark_removed_candidate` until reviewed.

### Preserve policies

Some people or groups should preserve all duplicates even while grouping them.

Initial known preservation policies:

```text
joialexandri: preserve_all
ohrionstarr: preserve_all
```

Preservation may apply to:

- a person;
- a folder;
- a duplicate family;
- a source;
- an individual image.

The interface can still show and group preserved duplicates without recommending removal.

---

## 12. Tombstones and reappearing files

When an unwanted IG file is removed, the system should preserve a tombstone or do-not-reingest record.

Possible stored evidence:

```text
source item ID
exact hash
perceptual hash
filename signature
account
removal reason
removal date
```

If it returns during a later IG update:

```text
Previously removed — reappeared
```

The file should be flagged for review or quarantine, not silently deleted.

Rules should also identify suspicious scraper filenames, including old placeholder timestamps, millisecond-like values, and repeated number strings.

---

## 13. Library and pipeline interface

The user’s desired flow is:

```text
EroMe 1
    raw intake and likely junk

EroMe 2
    survived initial review or cleanup

IG
    direct social archive, mixed quality

decided
    accepted and worthy material
```

### Separate physical location from workflow status

An image can physically remain in EroMe 1 while its quality status changes.

Suggested statuses:

```text
unreviewed
likely_bad
rejected
needs_cleanup
usable
good
decided
protected
```

### Suggested actions

```text
Promote to EroMe 2
Promote to decided
Mark bad
Exclude from person
Protect from duplicate cleanup
Queue for watermark review
Queue missing embeddings
```

Initially, filesystem actions should create a planned action and exact manifest. They should not move, rename, overwrite, or delete files without confirmation.

---

## 14. Processing interface

The Processing section should show:

- newly discovered files;
- changed EXIF metadata;
- missing SHA-256 or perceptual hashes;
- missing face detection;
- missing face embeddings;
- missing DINO embeddings;
- missing SigLIP embeddings;
- failed or interrupted model jobs;
- files missing from disk;
- moved or renamed files;
- root scan progress;
- tombstone matches;
- unprocessed files in the untouched 20–30k-image root.

### Stage policy

#### EroMe 1

Cheap intake only:

- inventory;
- EXIF/Windows tags;
- hashes;
- filename parsing;
- duplicate checks;
- tombstone checks;
- pipeline registration.

#### EroMe 2

Run missing:

- DINO;
- SigLIP;
- face detection;
- face embeddings;
- identity suggestions;
- selected quality tests.

#### IG

Process new images incrementally because IG is a long-term archive.

#### decided

Anything entering `decided` should eventually be fully processed.

---

## 15. Posture and visibility review

The current RTMW-derived labels are useful but provisional.

The interface should support:

- filtering by source label;
- viewing uncertain examples;
- manually correcting posture;
- marking only truly visible body parts;
- reviewing Qwen or other VLM suggestions;
- propagating strong suggestions through nearest labeled DINO neighbors;
- retaining source provenance for every label.

Suggested posture labels:

```text
standing
seated
crouching_or_squatting
kneeling
reclining
bent_or_dynamic
uncertain
```

Suggested visible-part status vocabulary:

```text
visible
not_visible
uncertain
not_evaluated
```

Embedding propagation should create suggestions only. Manual decisions remain authoritative.

---

## 16. Dataset interface

Datasets should have a separate section from the main library.

### Dataset page tabs

```text
Images
Captions
Identities
Duplicates
Usage
Training runs
History
```

Each dataset membership should retain:

- source asset;
- exact file or version used;
- crop or rendition;
- caption;
- caption version and author/model;
- selection reason;
- duplicate family;
- prior dataset usage;
- inclusion or exclusion state.

### Dataset usage protection

Before an AI or agent selects images, it should be able to see:

- how many datasets used the asset;
- whether a duplicate sibling was already used;
- whether a crop of the same image was used;
- whether a watermark-removed version was used;
- whether the image is protected or intentionally reusable.

Possible policies:

```text
exclude assets used in 5 or more datasets
warn when a duplicate sibling was already used
penalize images recently used in the same project
allow designated identity anchors to repeat
warn but do not block
```

### Dataset archives

The viewer should support:

```text
live dataset directory
archived dataset ZIP/TAR
```

Recommended archive contents:

```text
dataset_manifest.jsonl
dataset_summary.json
captions/
images/
```

The interface should read the manifest and captions first, then load thumbnails or individual archive members on demand without permanently unpacking the archive.

---

## 17. Training-run interface

Dataset versions and training runs are separate objects.

Example:

```text
Dataset:
b3_srpo_v4

Training runs:
b3_srpo_v4_flux_epoch10
b3_srpo_v4_flux_epoch12
b3_srpo_v4_zimage_test
```

Each training run should retain:

- dataset version;
- model;
- settings;
- caption policy;
- output model path;
- date;
- result notes;
- sample images;
- training logs or references.

---

## 18. Agent and API controls

Local and cloud agents should use the same API as the UI.

Example operations:

```text
search_assets
find_similar_faces
propose_identity_assignments
apply_confirmed_identity_batch
preview_tag_normalization
apply_confirmed_tag_batch
build_dataset_draft
inspect_dataset_usage
queue_missing_embeddings
register_tombstone
plan_file_move
```

### Permission levels

```text
read
propose
metadata_write
dataset_write
filesystem_write
administration
```

A cloud GPT should normally receive `read + propose`. Trusted local agents may receive limited write permissions.

### Write safety

Every changing operation should support:

```text
dry_run
operation_id
requested_by
reason
affected_asset_count
preview
confirmation_token
undo or compensating action
```

Agents must not edit SQLite directly.

---

## 19. UI safety principles

- Never silently delete, move, rename, or overwrite files.
- Never silently write EXIF.
- Never convert AI suggestions into confirmed labels automatically.
- Never overwrite manual decisions with model output.
- Never treat a missing file as permanently deleted without review.
- Every bulk operation must produce a human-readable report and machine-readable manifest.
- Every identity exclusion must remain stronger than folder or embedding suggestions.
- Paths shown in the UI must be logical-root aware and relocation safe.

---

## 20. Recommended implementation order

### Phase 0 — discovery

- inspect current SQLite schema;
- inspect existing scripts;
- document reusable structures;
- create representative test fixtures;
- do not change production data.

### Phase 1 — local library service

- configuration;
- read-only database adapter;
- root and asset APIs;
- health and status endpoints;
- authentication and permission model.

### Phase 2 — incremental intake

- root scans;
- new/changed/missing detection;
- EXIF change detection;
- hashes;
- missing-work queues;
- move and rename reconciliation;
- manifest exports.

### Phase 3 — tags

- canonical tags;
- aliases;
- spelling suggestions;
- quick tagging UI;
- reversible normalization;
- optional EXIF writeback.

### Phase 4 — People

- person records;
- primary names and aliases;
- folder priors;
- face candidate search;
- assignments and exclusions;
- merge/split history.

### Phase 5 — datasets

- dataset registry;
- immutable versions;
- caption and usage history;
- archive adapters;
- duplicate-family overuse warnings.

### Phase 6 — FiftyOne panels

- Library;
- People;
- Tags;
- Duplicates;
- Datasets;
- Processing;
- Review.

### Phase 7 — agents

- scoped tools;
- dry-run proposals;
- approval flow;
- audit records;
- optional cloud access.

---

## 21. First useful UI milestone

The first UI should be read-only and show:

- logical roots;
- current assets and file locations;
- existing EXIF and normalized tags;
- current people and identity evidence;
- duplicate families;
- existing processing status;
- dataset usage;
- review queues.

After the user can see the interface and validate the assumptions, controlled write actions can be added.
