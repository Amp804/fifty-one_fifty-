# Face Search Architecture

## Current Production Shape

Production `face_embeddings` stores a single primary-face embedding per file:

- primary key: `file_id`
- model: `buffalo_l`
- embedding: float32 BLOB
- dimension: `512`
- bbox: `bbox_json`, a four-number JSON list
- quality: `face_count`, `primary_face_score`, `primary_face_area_ratio`, `primary_face_center_score`, `extra_face_count`
- status/error: `status`, `error`

`identity_centroids` stores mean normalized identity centroids with `centroid_model='mean_unit_norm_v1'` and `source_embedding_model='buffalo_l'`.

No production ANN table/cache was found. SQLite remains authoritative.

## Phase 1 Method

`FaceSearchRepository.find_similar()`:

1. Loads the anchor by `anchor_file_id` or absolute path.
2. Requires anchor `status='face_found'` and a non-null embedding.
3. Decodes the float32 BLOB deterministically in Python/NumPy.
4. Normalizes vectors and computes cosine similarity.
5. Streams candidates in batches through the read-only SQLite adapter.
6. Prefetches duplicate-family and identity evidence for each candidate batch when those filters need it.
7. Applies requested filters:
   - exclude same file;
   - exclude exact duplicate families;
   - exclude same folder;
   - exclude confirmed same identity;
   - unassigned only;
   - root filters.
8. Hydrates identity and duplicate evidence for the final top-K response candidates only.
9. Returns evidence without confirming identity.

The current `face_id` is `file_id` because production has one primary face row per file. A future multi-face table should introduce stable face IDs and keep this endpoint backward compatible.

## Compatible Face Search

Compatible face search reuses the same exact-cosine embedding scan, but it is not an identity search. Identity search returns the closest available faces above a minimum similarity. Compatible search returns the strongest faces inside a configurable compatibility band:

- candidates above `maximum_similarity` are rejected as too likely to be the same person, an exact duplicate, or a near-identical repost;
- candidates below `minimum_similarity` are rejected as too weak;
- remaining candidates are ranked by cosine similarity from strongest to weakest.

The dedicated compatible request defaults to a conservative review-oriented shape:

- `minimum_similarity=0.55`;
- `maximum_similarity=0.92`;
- `exclude_same_file=true`;
- `exclude_exact_duplicates=true`;
- `exclude_same_folder=true`;
- `exclude_confirmed_same_identity=true`;
- `diversify_by_person_or_folder=true`.

These defaults are tuning starting points, not identity thresholds. Buffalo-L cosine values should be reviewed against local examples: begin with a broad band, inspect the returned review rows, then raise `minimum_similarity` if results are too weak or lower `maximum_similarity` if too many near-identical/same-person faces remain. Use `candidate_limit` only to bound interactive or benchmark runs; exact full-root scans remain deterministic when no candidate limit is supplied.

Compatible search makes no biometric or identity claim. It ranks visual embedding similarity only. The current implementation supports one anchor face and keeps anchor vector preparation isolated so a later multi-anchor mode can average anchors or require consensus without changing the candidate filters.

## Review Output

`POST /face-search/similar/review-html` returns a read-only HTML review table with:

- anchor path;
- candidate root/relative/absolute/display path;
- similarity score;
- face bbox and detection quality;
- identity evidence;
- duplicate-family evidence;
- disabled review action buttons.

The HTML is a review artifact only. It does not persist decisions.

## Performance

Exact search, including compatible search, is O(N) over matching model/dimension rows. It is deterministic and avoids loading all rows at once, but production-scale search may still be slow.

The 2026-06-30 filter optimization removed the old N+1 duplicate-family lookup path. Same-folder plus exact-duplicate filtering over 5,000 IG candidates now completes in about 388-417 ms on the current workstation benchmark, down from about 16.5-16.7 s. The search still performs exact cosine over the candidate window and does not build or consult ANN indexes.

If exact search is too slow, add a rebuildable ANN cache only after documenting:

- model name and version;
- embedding dimension;
- normalization policy;
- source table;
- row count;
- build timestamp;
- database snapshot or high-water mark.

Do not mix incompatible embeddings. Do not make ANN authoritative.
