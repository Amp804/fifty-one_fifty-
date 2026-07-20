# Search Execution Track A

## Purpose

The Search Capability Inventory reports what the current SQLite schema and row counts can support. Track A adds a first read-only execution layer for a focused subset of those capabilities, using only data that already exists in SQLite.

This layer does not generate embeddings, scores, labels, captions, crops, sidecars, or metadata. It opens SQLite through the existing `ReadOnlySQLite` adapter with URI `mode=ro` and `PRAGMA query_only=ON`. HTML review thumbnails are generated only when explicitly requested by the CLI and are local derivative review artifacts.

## API

```text
GET /search/capabilities
GET /search/capabilities/{search_id}
GET /search/execute/{search_id}
POST /search/execute
GET /search/review/{search_id}.html
```

`GET /search/capabilities` returns a deterministic capability registry with common request criteria, mode-specific request options, hard caps, and read-only safety notes. The response distinguishes the larger registry from the smaller `execution_modes` list, which is the authoritative set of callable Track A search modes. Each capability includes `execution_supported`, `execution_state`, and a mode-level `request_contract`. Registry entries with `execution_supported=false` are historical, informational, or deferred records and must not be passed to the executor. `GET /search/execute/{search_id}` and `POST /search/execute` use the same search executor and the same normalization rules. The POST body accepts `search_id` or `search_mode`, `profile`, root/path/folder/tag criteria, anchor inputs where required, limits, and the existing Track A mode options.

The separate localhost-only LLM tool server described in `docs/LLM_SEARCH_TOOL_API.md` reuses this same execution contract. It exposes only the callable execution modes, the shared request shape, and a bounded execute-small path. It does not expose the broader registry entries as callable tools, and it does not add a second search implementation. Its responses are intentionally narrower than operator API/CLI/HTML responses: a dedicated projection retains safe IDs, logical-root/root-relative references, approved metadata, and preflight bounds while removing physical paths and internal search/SQLite details. An explicit `preview=true` execute-small request reuses this module's derivative-thumbnail and HTML renderer with a sanitized second manifest; the executor and main operator responses remain unchanged.

Both execution endpoints use the standard API envelope except the `.html` endpoint, which returns a metadata-only review table. The HTML review output shows paths, IDs, scores, thresholds, and reasons. It does not serve, copy, move, delete, rewrite, or modify source images.

`GET /search/execute/{search_id}?export_manifest=true` returns the same read-only search data as an exportable JSON manifest payload inside the API envelope. The API does not write report files server-side.

Common query parameters:

```text
profile=production|fixture
anchor_file_id
anchor_path
root_id
root_ids
path_filter
folder_filter
limit
offset
candidate_limit
min_similarity
max_similarity
min_score
max_score
include_missing_files
diversify_by_folder
diversify_by_person
unassigned_only
seed_tag
distinct_files
region_type
region_types
exclude_truncated
usable_for_embedding_only
min_crop_width
min_crop_height
export_manifest
```

Similarity scans require an explicit `candidate_limit` so production work stays bounded. `limit` is capped at 100 and `candidate_limit` is capped at 10000.

Global/setting/outfit similarity, `label_propagation_queue`, and `body_crop_candidate_search` share one bounded result-window rule. `requested_window` is `offset + limit`; the effective candidate cap is the supplied normalized `candidate_limit`, or 10000 where that option is absent. A non-estimate request with a larger window blocks before scoring or result-row fetching. Estimate-only still performs count sizing with `scanned=0`, `returned=0`, and `would_run=false` for an impossible window. Filtering and eligibility happen first, expensive scoring/ranking happens where required, ties use ascending file/region identifiers, offset selects from that deterministic order, and limit applies after offset. Transport adapters do not apply a second offset. Candidate selection for expensive scoring remains independently bounded, so an offset does not make a truncated candidate pool exhaustive.

`diversify_by_person` is available for the three similarity modes, body-crop candidates, and label propagation only when the selected profile contains at least one recognized authoritative canonical-person link. Source and link type are normalized with `trim/lower` and must exactly match one reviewed pair: `(manual, manual_confirmed)` or `(ig_parent_folder, home_folder_member)`. Each link must reference an existing identity whose normalized `identity_type` is exactly `person` and whose canonical label is nonblank. The second pair recognizes the established curated IG/home-folder producer only after that existing link resolves to a canonical person; an arbitrary folder name or path never creates evidence. Model/candidate, similarity-only, demographic, filename, and misleading values such as `not_manual` or `unconfirmed` do not qualify.

Files sharing one authoritative canonical person identity share a diversification group. A file with multiple different qualifying person identities is `ambiguous`: it does not consume all of those identities or collapse their separate result slots. The conservative mixed policy retains at most one uncertain row total, whether genuinely unassigned or ambiguous, and reports `status=partially_available` with a distinct-person warning. Missing schema, no recognized authoritative person rows, or a safe-read failure produces `person_diversification_unavailable` before scoring. `diversify_by_person` cannot be combined with `unassigned_only` or folder diversification.

`require_file_exists` uses stored path and `missing` metadata only; it does not open source images or stat source paths.

## CLI

The CLI defaults to the synthetic fixture:

```powershell
python tools\run_search_capability.py global_image_similarity_search --profile fixture --anchor-file-id 101 --candidate-limit 10 --limit 5 --summary
```

This is a legacy no-root prefilter example and should continue to succeed under the PR #14 gating rules.

Production runs are read-only and should use tiny limits while tuning:

```powershell
python tools\run_search_capability.py watermark_filter --profile production --limit 2 --summary
```

Search results can be saved to explicit metadata-only export paths:

```powershell
python tools\run_search_capability.py body_crop_candidate_search --profile production --limit 25 --summary --distinct-files --exclude-truncated --usable-for-embedding-only --output reports\body_crop_review.json --output-format json
python tools\run_search_capability.py body_crop_candidate_search --profile production --limit 25 --summary --distinct-files --exclude-truncated --usable-for-embedding-only --output reports\body_crop_review.csv --output-format csv
python tools\run_search_capability.py body_crop_candidate_search --profile production --limit 25 --summary --distinct-files --exclude-truncated --usable-for-embedding-only --output reports\body_crop_review.html --output-format html
```

`reports/` is repo-local and gitignored. JSON exports include the full search response plus manifest metadata such as `generated_at` and safety flags. CSV exports write one row per result with file/path, score, region, bbox, crop, truncation, embedding usability, and source dimension columns. HTML exports are metadata-only review tables; they do not embed images, copy images, create crops, or generate thumbnails. The CLI writes only when `--output` is provided, and it writes only to that explicit path.

HTML reports can optionally include local derivative thumbnails. This is disabled by default and only runs when all of these are true: `--output` is provided, the export format is HTML, and `--include-thumbnails` is passed. By default thumbnails are written under `reports\thumbnails`, which is ignored by git:

```powershell
python tools\run_search_capability.py body_crop_candidate_search --profile production --limit 25 --summary --distinct-files --exclude-truncated --usable-for-embedding-only --output reports\body_crop_review_thumbs.html --output-format html --include-thumbnails --thumbnail-size 256
```

For rows with bbox metadata, thumbnail generation prefers the clamped bbox region. If the bbox is invalid, it falls back to a whole-image thumbnail and records that fallback in the HTML report. The report uses relative links to generated thumbnail files and never embeds base64 image data or uses source image paths as image sources. Thumbnails are written only under the selected thumbnail directory and should stay in ignored report folders.

LLM previews use the same crop/thumbnail behavior but force artifacts beneath `reports\llm_search_previews\{preview_id}`. Their review renderer receives only projected rows, so unlike local operator exports it does not display physical source paths or an absolute thumbnail directory. The hidden retrieval routes use only a request token plus bounded row position and never rerun or broaden the search. Preview lifecycle policy is fixed at a 15-minute TTL and 32 active registrations; lazy maintenance on startup, registration, and retrieval expires or oldest-first evicts entries and safely removes only containment-proven token directories.

HTML reports can also opt into static browser-side review controls:

```powershell
python tools\run_search_capability.py body_crop_candidate_search --profile production --limit 25 --summary --distinct-files --exclude-truncated --usable-for-embedding-only --output reports\body_crop_review_controls.html --output-format html --include-review-controls
```

`--include-review-controls` only applies when `--output` is provided and the export format is HTML. The optional `--review-export-name NAME` sets the base filename used by the browser download buttons; otherwise it is derived from the report filename. The controls let a reviewer mark `keep`, `reject`, `duplicate`, `near_duplicate`, `wrong_region`, `bad_bbox`, `truncated`, `blurry`, `watermark`, `wrong_person`, `overfiltered`, `bad_crop`, `good_crop`, and free-text notes for each result row.

The review controls are local static HTML and JavaScript only. They do not call the API, write SQLite, write labels, write sidecars, create crops, or modify source files. Export review JSON and Export review CSV create browser downloads containing row identifiers, path/root metadata, score/similarity, region and bbox fields, selected decision flags, and notes. These downloaded files are review manifests for later use, not database truth.

HTML reports with review controls can additionally opt into static annotation proposal fields:

```powershell
python tools\run_search_capability.py body_crop_candidate_search --profile production --limit 25 --summary --distinct-files --exclude-truncated --usable-for-embedding-only --output reports\body_crop_review_annotations.html --output-format html --include-review-controls --include-annotation-controls
```

`--include-annotation-controls` requires `--include-review-controls`, an explicit `--output`, and an HTML export format. It adds per-row proposal fields for `nsfw`, `suggest_tags`, `remove_tags`, `identity_aliases`, `race_ethnicity_tags`, `body_type_tags`, `source_notes`, and `correction_notes`. Tag and alias fields are comma-separated text for now.

Search-result reports are scoped to row-level image/search-result review. They do not render folder-level or global identity annotation panels in the normal search report UI.

Folder/global identity annotation belongs on a future folder/feed/identity page for browsing contexts such as `ig`, `decided`, or another root/folder view. That future browser-only panel should be collapsible by design and can capture root/folder scope, subfolder inheritance, primary identity alias, folder-level global tags, folder-level race/ethnicity tags, folder aliases, folder NSFW status, and folder notes as proposals for later review/import.

Annotation controls capture local operator proposals for later review/import. They do not write database truth, labels, sidecars, captions, EXIF/XMP, source images, or tag audit tables. Folder/global tags and aliases remain seed metadata until a future reviewed importer applies them through approved write contracts. Race/ethnicity fields are user-provided metadata proposals, not pixel-based inference.

Track A search execution also accepts read-only candidate prefilters and preflight controls that use only existing SQLite evidence:

```text
include_tags
include_all_tags
include_any_tags
exclude_tags
estimate_only
large_search_threshold
allow_large_search
```

`root_id` and `root_ids` are public durable logical identities. Before candidate filtering, the shared validator resolves them through the canonical root resolver and supplies only internal `database_root_name` values proven by current SQLite evidence. A configured database name declares intent but is not proof by itself. Criteria and projected results retain logical root IDs. Unknown, ambiguous, or unproven mappings block with a stable root-resolution validation code, `scanned=0`, and `returned=0` before scoring or result-row fetching. Rootless searches preserve their prior behavior.

These filters narrow candidate pools using existing metadata, root, folder, path, and tag evidence only. They do not run FTS, ANN/cache, or pixel-based race/ethnicity inference, and they do not write labels or other database truth. `estimate_only` returns candidate-count sizing data before expensive scans. Preflight protection is engaged when root, path, folder, or tag criteria are supplied, when `estimate_only` is set, or when `large_search_threshold` is explicitly supplied; the effective default threshold remains 50000, but legacy searches with no new criteria and no explicit threshold continue to run without threshold gating. If the post-filter candidate count exceeds the active threshold, the CLI/API blocks the run unless `allow_large_search` is explicitly set. `candidate_limit` remains a separate hard cap for expensive scans and may still truncate scanning after filtering.

PowerShell API workflow:

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/health"
Invoke-RestMethod "http://127.0.0.1:8000/search/capabilities?profile=fixture"

Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8000/search/execute" `
  -ContentType "application/json" `
  -Body (@{
    profile = "fixture"
    search_mode = "body_crop_candidate_search"
    root_ids = @("ig")
    estimate_only = $true
    limit = 10
  } | ConvertTo-Json -Depth 6)

Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8000/search/execute" `
  -ContentType "application/json" `
  -Body (@{
    profile = "fixture"
    search_mode = "body_crop_candidate_search"
    root_ids = @("ig")
    limit = 5
  } | ConvertTo-Json -Depth 6)
```

Write an HTML report only when explicitly requested with `tools\run_search_capability.py --output ... --output-format html`.

## Implemented Modes

`global_image_similarity_search` uses exact cosine over existing global image embeddings. It prefers `file_visual_embeddings` when populated, otherwise `image_embeddings`.

`setting_similarity_search` uses the same existing global image embedding source as a scene/setting proxy. It does not run a scene classifier.

`outfit_similarity_search` uses exact cosine over `region_embeddings` joined to `image_regions`, but only for person/body/outfit-style region types. It blocks rather than using face-region embeddings as outfit evidence.

`pose_similarity_search` is inventoried for historical reference but is deferred as an execution mode. Track A does not synthesize similarity from pose labels, does not estimate pose similarity, does not treat pose tables as trusted completion evidence, and does not run pose jobs.

Transport adapters keep their intentional public differences, but all executable Track A requests follow the same semantic flow: transport parsing, normalized `SearchExecutionOptions`, capability request-contract validation, then execution. The validator in `search_request.py` is authoritative for mode executability, supported and required options, bounded result windows, anchors, and person-evidence availability. `execute_search` enforces it for direct callers, so GET, CLI, HTML review, and other local helpers cannot bypass it. Invalid requests return stable validation codes with zero scanned and returned rows before scoring, embedding lookup, candidate-row fetching, or export generation. A CLI validation failure exits `2`, includes `validation_errors` in `--summary`, and does not write `--output`; internal/execution `status=error` exits `1`. Valid results and ordinary estimate, partial, or preflight-blocked responses without validation errors retain exit `0`. HTML review identifies invalid results as blocked.

Similarity-capable modes express anchor requirements as `anchor_input.required=true` plus a one-of list of accepted inputs. The operator API and CLI accept either `anchor_file_id` or `anchor_path`, not both. The bounded LLM tool intentionally accepts only `anchor_file_id`. Unsupported mode-specific fields are blocked before execution so the capability request contract and validator remain aligned.

`body_framing_search` reads stored `pose_derived_person_metrics` scores and flags.

`person_bbox_search` reads stored detected person/body bounding boxes from `image_regions`, with `pose_derived_regions` as a fallback when no `image_regions` table exists. It is for locating people in an image, not for selecting reusable body crop regions.

`full_body_candidate_search` reads stored full-body usability flags from `pose_derived_person_metrics`.

`body_crop_candidate_search` reads stored usable body/person crop regions from `pose_derived_regions`. It is region-level by default, so one file may return multiple body crop rows. Use `distinct_files=true` to return only the best ranked body crop per file. It only returns explicit body/person region types observed in production: `full_person`, `upper_body`, `torso`, `chest`, `waist`, `pelvis_hips`, `pelvis_buttocks_candidate`, `legs`, `both_thighs`, `left_thigh`, and `right_thigh`. It intentionally excludes generic face/head crops such as `face` and `head`; if a profile only has face/head regions or the requested filters have no matching rows, the mode returns `partially_available` instead of presenting unrelated crops.

`body_crop_candidate_search` supports additional read-only filters: `region_type` or repeated/comma-separated `region_types`, `exclude_truncated`, `usable_for_embedding_only`, `min_crop_width`, `min_crop_height`, `distinct_files`, `diversify_by_folder`, and evidence-dependent `diversify_by_person`. Invalid region types return a blocked response with the allowed values. Ranking prefers rows marked `usable_for_embedding`, then non-truncated rows, then larger crop area, then more complete/body-useful region types. Summary CLI output includes body crop metadata such as `region_id`, `region_type`, crop dimensions, truncation, embedding usability, and candidate preflight counts when `estimate_only` is used.

Body-crop estimate-only execution runs only the candidate-count sizing query. It does not fetch the ranked result pool or perform Python post-filtering. An impossible display window remains inexpensive to estimate and deterministically returns `would_run=false`, the requested window, and the effective candidate cap so API, CLI, HTML review, and LLM tool callers can narrow the page before execution.

`watermark_filter` reads stored watermark annotations and thresholds.

`label_propagation_queue` is a read-only candidate proposal list. It uses existing tag seeds plus existing global image embeddings, applies offset to the deterministic scored/diversified order, and returns `database_written=false`; it never writes proposed labels.

## Boundaries

Track A does not implement SQL FTS/tag-search, ANN indexes, vector caches, persistent search caches, model downloads, cloud calls, new processing jobs, source media packaging, production SQLite packaging, or `tag_audit_*` schema application.

It does not write production SQLite, labels, file/person/tag/identity tables, source images, EXIF, XMP, captions, sidecars, local config, secrets, WAL, or SHM files. The CLI may write JSON, CSV, or HTML reports only to the explicit `--output` path requested by the operator. If thumbnail generation is explicitly enabled, it writes small derivative JPEG thumbnails only under the selected thumbnail directory.

Static HTML review decision controls are browser-local annotations. Browser-exported decision JSON/CSV files are operator downloads and are not automatically persisted by the CLI or API.

Static HTML annotation controls are also browser-local proposals. Browser-exported annotation JSON/CSV files are review manifests for later import design and are not database truth.

## Body Region Mode Distinctions

`person_bbox_search` is a detection-box lookup. It answers: "Where is a person/body detection box in this file?"

`full_body_candidate_search` is an image/person-instance suitability lookup. It answers: "Which stored person metric rows are marked usable for full-body review?"

`body_crop_candidate_search` is a crop-region lookup. It answers: "Which stored pose-derived body/person crop regions are usable?" Face and head crop regions are intentionally out of scope for this mode, even though they also live in `pose_derived_regions`. It remains region-level unless `distinct_files=true` is requested.
