# Actual Production Database Schema

Production database:

```text
G:\Programs\scripts\library_index\library_index.sqlite
```

Inspection method:

```text
file:///G:/Programs/scripts/library_index/library_index.sqlite?mode=ro
PRAGMA query_only=ON
```

No migrations, schema changes, writes, `VACUUM`, `ANALYZE`, or write pragmas were run.

## Database Metadata

| item | value |
| --- | --- |
| SQLite journal mode | `wal` |
| page count | `8,562,798` |
| page size | `4,096` |
| approximate size | `35,073,220,608` bytes |
| tables | `40` |
| views | `18` |
| indexes | `78` |
| triggers | `0` |

## Tables

| table | rows | purpose / key columns |
| --- | ---: | --- |
| `aliases` | 2,526,836 | file alias tokens: `alias_id`, `file_id`, `alias`, `source` |
| `asset_families` | 28,404 | exact-hash duplicate families: `asset_family_id`, `family_type`, `family_key`, `representative_file_id`, `member_count`, `total_bytes` |
| `asset_family_members` | 64,017 | family membership: `asset_family_member_id`, `asset_family_id`, `file_id`, `member_role` |
| `asset_hashes` | 715,249 | SHA-256 evidence: `hash_id`, `file_id`, `hash_algorithm`, `content_hash`, `size_bytes`, `source_mtime_ns`, `status` |
| `candidate_identity_evidence` | 2,320 | folder/group identity evidence: `candidate_root`, `candidate_parent_folder`, `identity_id`, `identity_label`, match counts, similarity stats, `evidence_status`, `candidate_group_key` |
| `face_embeddings` | 715,249 | InsightFace face embeddings/status: `file_id`, `model`, `embedding`, `embedding_dim`, `bbox_json`, face metrics, `status` |
| `face_identity_matches` | 473,075 | candidate face-to-centroid matches: `file_id`, `identity_id`, `similarity`, `match_rank`, `match_tier`, `review_status`, `candidate_group_key` |
| `file_container_roles` | 832 | project/dataset path-role memberships: `file_id`, `rule_id`, `container_role`, `project_name` |
| `file_identity_links` | 504,590 | file-to-identity links: `file_id`, `identity_id`, `link_type`, `source`, `confidence`, `face_similarity` |
| `file_visual_embeddings` | 711,914 | DINOv3 full-image embeddings/status: composite key `file_id`, `target_type`, `model_name`, `model_version`; embedding metadata and status |
| `files` | 715,249 | authoritative current file inventory: `file_id`, `path`, `root_name`, `role`, `phase`, `relative_path`, folder/name fields, size/mtime/dimensions, missing and processing flags |
| `identities` | 1,442 | current IG folder identities: `identity_id`, `identity_type`, `identity_source`, `canonical_label`, `home_root`, `home_folder`, `status` |
| `identity_aliases` | 2,690 | identity aliases: `identity_id`, `alias_text`, `alias_type`, `source_root`, `source_path`, confidence and seen timestamps |
| `identity_centroids` | 1,131 | identity face centroids: `identity_id`, `centroid_model`, `source_embedding_model`, centroid blob, dimensions and source counts |
| `identity_profile_tags` | 0 | reserved identity tag profile summary: `identity_id`, `tag`, `tag_norm`, `tag_type`, evidence counts |
| `ig_pose_region_coverage_summaries` | 1,442 | identity/folder pose-region coverage summaries keyed by `folder_identifier`, `candidate_id`, `derivation_policy_version` |
| `image_derivatives` | 0 | reserved derivative relationship table: `source_file_id`, `derivative_file_id`, `derivative_type`, tool/settings |
| `image_embeddings` | 688,673 | SigLIP full-image embeddings/status: `file_id`, `model`, `model_kind`, embedding, dimensions, root/path, status |
| `image_regions` | 1,475,361 | detected/cropped image regions: `region_id`, `file_id`, `region_type`, `region_index`, detector fields, bbox, crop policy, orientation |
| `image_tags` | 231,428 | current flat tags: `file_id`, `tag`, `tag_norm`, `tag_type`, `source`, confidence, `is_manual` |
| `label_runs` | 1 | label provenance run records |
| `label_sources` | 3 | source registry for pose policies and manual review |
| `label_type_registry` | 14 | label type vocabulary including posture, orientation, crop, visibility fields |
| `path_role_rules` | 2 | project/dataset path role rules: `root_name`, `path_prefix`, `container_role`, `project_name`, optional `identity_id` |
| `perceptual_duplicate_candidates` | 738 | pHash/dHash candidate pairs with `relationship_tier`, confidence, review status |
| `perceptual_hashes` | 1,430,498 | pHash/dHash values: `file_id`, `algorithm`, `hash_hex`, dimensions, source size/mtime, `model_version`, status |
| `person_instances` | 881,490 | detected person instances: `person_instance_id`, `region_id`, `file_id`, `candidate_id`, scores, primary flag, status |
| `person_label_assertions` | 0 | empty manual/model assertion table for future overrides/resolution |
| `person_pose_file_runs` | 711,914 | pose file-level run status keyed by `file_id`, `candidate_id` |
| `person_pose_results` | 881,490 | RTMW pose blobs, visibility metrics, labels, status, confidence/visibility state |
| `pose_derived_file_summaries` | 711,914 | file-level derived pose summaries keyed by `file_id`, `candidate_id`, `derivation_policy_version` |
| `pose_derived_labels` | 1,762,980 | versioned derived pose labels by person/file/policy |
| `pose_derived_person_metrics` | 881,490 | derived per-person geometry and usable-region metrics |
| `pose_derived_regions` | 14,852,827 | derived crop/region boxes and usability flags |
| `pose_label_policies` | 2 | pose label policy metadata for v1 and R2 provisional labels |
| `region_embeddings` | 1,186,742 | region-level DINO/SigLIP embeddings and skip statuses |
| `roots` | 5 | logical root configuration: `root_name`, `path`, `role`, `priority`, enabled and processing defaults |
| `scan_runs` | 1 | scan run summary |
| `tombstones` | 0 | reserved rejected-file/tombstone records |
| `watermark_annotations` | 24,953 | watermark tags and candidate crop/inpaint flags |

## Views

Current user views:

- `v_label_source_usage`
- `v_person_label_assertions_current`
- `v_person_label_disagreements`
- `v_person_label_history`
- `v_person_label_overrides_core_wide`
- `v_person_label_review_queue`
- `v_person_labels_resolved`
- `v_search_body_regions`
- `v_search_exact_families`
- `v_search_file_identities`
- `v_search_files`
- `v_search_identities`
- `v_search_identity_region_inventory`
- `v_search_people`
- `v_search_person_labels_resolved`
- `v_search_pose_labels`
- `v_search_pose_labels_resolved`
- `v_search_processing_gaps`

The `v_search_*` views are the best starting read surfaces for the Phase 1 API.

## Current Root Records

| root_name | path | role | priority | enabled | face_default | read_exif_tags |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `ig` | `G:\photo_data\working_sets\ig` | `identity_registry` | 1 | 1 | 1 | 1 |
| `decided_good` | `G:\photo_data\working_sets\new_set\decided\good` | `curated_candidates` | 2 | 1 | 1 | 1 |
| `decided_people` | `G:\photo_data\working_sets\new_set\decided\people` | `curated_people` | 2 | 1 | 1 | 1 |
| `erome2` | `G:\photo_data\working_sets\new_set\2 erome 2` | `active_candidate_mine` | 3 | 1 | 1 | 1 |
| `erome_new` | `G:\photo_data\working_sets\new_set\1 erome new` | `raw_incoming` | 4 | 1 | 0 | 0 |

## Current Evidence Distributions

### Files by Root

| root_name | files | needs_image_embedding | missing |
| --- | ---: | ---: | ---: |
| `ig` | 504,590 | 504,590 | 0 |
| `erome2` | 139,381 | 139,381 | 0 |
| `decided_good` | 37,241 | 37,241 | 0 |
| `erome_new` | 27,354 | 27,354 | 0 |
| `decided_people` | 6,683 | 6,683 | 0 |

The `needs_image_embedding` flag appears stale relative to actual SigLIP/DINO embedding tables and should not be used alone without checking embedding rows.

### Hashes and Duplicates

- `asset_hashes`: 715,249 `sha256` rows with status `ok`.
- `asset_families`: 28,404 exact hash families.
- `asset_family_members`: 28,404 representatives, 35,343 exact duplicates, 220 project copies, 50 dataset copies.
- `perceptual_hashes`: 714,509 ok rows each for `phash64` and `dhash64`, plus 740 decode errors for each.
- `perceptual_duplicate_candidates`: 331 `near_exact`, 161 `likely_resized_or_recompressed`, 246 `review_candidate`; all `unreviewed`.

### People and Identity

- `identities`: 1,442 active `ig_folder` identities.
- `file_identity_links`: 504,590 `home_folder_member` links from `ig_parent_folder`.
- `face_identity_matches`: 27,700 strong candidates, 11,860 possible candidates, 13,380 ambiguous, 420,135 low similarity; all `unreviewed`.
- `candidate_identity_evidence`: 35 strong folder candidates, 31 possible folder candidates, 2,254 mixed/ambiguous.

### Tags

- `image_tags`: 231,428 rows.
- Current rows are `tag_type='source_folder'`, `source='folder_path'`, `is_manual=0`.
- No `canonical_tags`, `tag_aliases`, `metadata_observations`, or normalization batch tables exist.

### Model Outputs

- DINOv3 full-image embeddings: 711,174 embedded rows, 740 read errors.
- SigLIP full-image embeddings: 687,933 embedded rows, 740 read errors.
- Region embeddings: DINO 573,066 embedded and 19,805 skipped as face too small; SigLIP 574,055 embedded and 19,816 skipped as face too small.
- Pose file runs: 664,294 posed, 46,880 no person, 740 read errors.
- Pose-derived summaries: 711,914 derived rows.
- Label sources: v1 RTMW geometry policy, R2 provisional region-metric policy, manual review source.

## Index Inventory

The database has 78 user indexes. Important reusable index groups include:

- `files`: root, role, phase, parent folder, missing, face queue, face status, IG timestamp.
- `asset_hashes`: algorithm/status and hash lookup.
- `asset_families` / `asset_family_members`: family type/key and member lookups.
- `perceptual_hashes` / `perceptual_duplicate_candidates`: perceptual hash status/lookups and candidate pair/tier lookups.
- `identities`, `identity_aliases`, `identity_centroids`, `file_identity_links`: identity evidence lookups.
- `face_identity_matches`, `candidate_identity_evidence`: candidate review and lookup indexes.
- `file_visual_embeddings`, `image_embeddings`, `region_embeddings`: model/status indexes.
- `pose_derived_file_summaries`, `pose_derived_person_metrics`, `pose_derived_regions`, `pose_derived_labels`: search and policy/version indexes.
- `image_tags`: source and normalized tag indexes.

## Schema Gaps Relative to Planned Application

Missing tables or formal structures:

- `assets`
- `asset_versions`
- `asset_locations`
- `asset_events`
- `model_processing_status`
- `metadata_observations`
- `metadata_fingerprints`
- `canonical_tags`
- `tag_aliases`
- `tag_assertions`
- `tag_normalization_batches`
- `pipeline_status`
- `duplicate_policies`
- `people`
- `person_names`
- `identity_exclusions`
- `folder_person_priors`
- `identity_merge_history`
- `identity_split_history`
- `source_events`
- `datasets`
- `dataset_versions`
- `dataset_memberships`
- `dataset_renditions`
- `caption_versions`
- `dataset_archives`
- `training_runs`
- `training_outputs`
- `dataset_usage_policies`
- `agent_jobs`
- `audit_operations`

These gaps should be addressed through documented contracts and synthetic migrations first, not direct production migrations.
