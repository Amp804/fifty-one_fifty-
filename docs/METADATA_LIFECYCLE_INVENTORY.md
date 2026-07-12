# Metadata Lifecycle Inventory

This document is a redacted read-only inventory of what the current production SQLite database, IG folder index export, and repository code actually expose today. It is not a write contract and it is not database truth.

## Current Evidence Snapshot

- production SQLite tables: 40
- production SQLite views: 18
- production roots: 5
- production files: 715,249
- production exact-hash families: 28,404
- production perceptual hash rows: 1,430,498
- production identities: 1,442
- production identity aliases: 2,690
- production file-to-identity links: 504,590
- production candidate identity evidence rows: 2,320
- production face-match rows: 473,075
- production image tags: 231,428
- production watermark annotations: 24,953
- production tombstones: 0

## Metadata Source Map

| object | scope | provenance | normalization state | searchable | notes |
| --- | --- | --- | --- | --- | --- |
| `image_tags` | file-level source-folder tag evidence | Current rows are source-folder tags sourced from `folder_path` and marked `is_manual=0`. | provisional source-folder tag store; no canonical tag tables exist in production. | yes | This is the only production tag store. |
| `identity_aliases` | identity-level aliases and handles | Alias rows capture folder names and IG handles for People / identity evidence. | provisional evidence; alias governance is limited. | partial | Current alias evidence surface for identities. |
| `file_identity_links` | file-to-identity links | Current rows are `home_folder_member` links sourced from `ig_parent_folder` evidence. | provisional review evidence. | partial | Used by People and face-search evidence surfaces. |
| `candidate_identity_evidence` | folder/group identity evidence | Folder/group candidate evidence summarizes face-match support for identity candidates. | provisional review evidence. | partial | Useful for folder priors. |
| `face_identity_matches` | file-level identity candidate evidence | Face-match candidates and review status capture unreviewed model evidence. | provisional model evidence. | partial | Review status is mostly unreviewed. |
| `v_person_label_overrides_core_wide` | per-file / per-instance label overrides | Resolved override view exposes posture, orientation, crop, arm-position, and review source fields. | resolved view over underlying label history / assertions. | yes | Current per-file override resolution pattern. |
| `v_person_label_history` | label history / provenance | History view retains origin, source, review status, and evidence JSON for labels. | resolved history view. | yes | Existing provenance pattern to reuse. |
| `v_person_labels_resolved` | resolved per-instance labels | Resolved label view merges sources and overrides into the current label state. | resolved current-state view. | yes | Current effective-metadata pattern. |
| `path_role_rules` | root/folder path-role hints | Path-role rules carry project, container role, and optional identity linkage hints. | provisional hints, not authoritative truth. | partial | Current root/folder-level metadata hint table. |
| `file_container_roles` | file-level project/container assignments | File container roles capture path-role/project membership derived from existing rules. | provisional derived evidence. | partial | Use this when a group assertion must stay file-aware. |
| `watermark_annotations` | file-level watermark evidence | Set-level and per-file watermark evidence are tracked as review inputs. | provisional review evidence. | partial | `wm` / `nc` folders are set-level evidence only. |
| `tombstones` | rejected / intentionally removed evidence | Tombstones reserve rejected-file records with file-hash and reason evidence. | reserved lifecycle table, currently empty in production. | yes | Closest current lifecycle evidence for rejected files. |

## Tag Storage Map

| object | status | evidence |
| --- | --- | --- |
| `image_tags` | present | Production rows are source-folder tags with `tag_norm`, `tag_type`, `source`, `confidence`, and `is_manual`. |
| `canonical_tags` | missing | No production canonical registry exists yet. |
| `tag_aliases` | missing | No production alias/ambiguity table exists yet. |
| `tag_assertions` | missing | No production observation/proposal/manual assertion split exists yet. |
| `metadata_observations` | missing | Windows Properties / EXIF-style observations live only in the IG folder index export today. |
| `tag_normalization_batches` | missing | No reversible normalization batch history exists in production. |

## Override And Proposal Patterns Already Present

- Group-tag proposal behavior exists in the Tag Gap Auditor, which writes review proposals only.
- Per-file override resolution exists in `v_person_label_overrides_core_wide`, `v_person_label_history`, and `v_person_labels_resolved`.
- Identity evidence is already split between current links, face matches, and folder/group candidate evidence.
- Folder and path metadata already exist as hints via `path_role_rules` and `file_container_roles`.

## Relocation Readiness

The current production model can regenerate absolute paths from `root_name` and `relative_path`, but it does not yet store a full asset / location history model.

| capability | evidence |
| --- | --- |
| current file inventory | `files` |
| logical roots | `roots` |
| root-relative path regeneration | `root_name` + `relative_path` + configured root path |
| exact hash evidence | `asset_hashes` |
| duplicate families | `asset_families`, `asset_family_members` |
| relocation history | missing in production (`root_locations`, `asset_locations`, `asset_location_events`, `relocation_operations`, `relocation_conflicts`) |

Hard-coded drive assumptions still appear in fixture helpers, tests, and some historical docs. They should be treated as operational references, not permanent identity.

## Lifecycle Gaps

- no production asset / location history tables
- no production relocation event tables
- no production canonical tag registry or metadata observation layer
- no production identity exclusion or merge/split history tables
- no production source-event table for Instagram post/media/URL snapshots or EroMe intake history
- no production dataset registry tables
- `person_label_assertions` exists, but it is still empty
- `tombstones` exists, but production row count is still zero

## Source Identifier Notes

- Instagram folder / handle evidence is currently represented by identity aliases and folder-name evidence, not by post/media/URL tables.
- EroMe 1 / EroMe 2 / decided movement is visible through root names, phases, and path evidence, not through explicit move-event history tables.
- The IG folder index export is the only local source that currently preserves Windows Properties / ExifTool-style metadata fields such as `Keywords`, `Subject`, and `XPKeywords`.

## IG Folder Index Summary

- folder count: 2,160
- supported image count: 456,352
- metadata rows: 456,282
- metadata matched images: 456,282
- folders with direct tags: 194
- total direct tagged images: 61,677
- metadata field keys observed: `Keywords`, `Subject`, `XPKeywords`

## Draft Folder Manifest Shape

```json
{
  "schema_version": "metadata.folder_manifest.draft.v1",
  "root_defaults": {
    "tags_add": [],
    "tags_remove": [],
    "aliases": [],
    "nsfw": null,
    "notes": null
  },
  "folders": [
    {
      "folder_path": "root-relative/folder",
      "apply_to_subfolders": false,
      "tags_add": [],
      "tags_remove": [],
      "aliases": [],
      "nsfw": null,
      "notes": null
    }
  ],
  "group_assertions": [
    {
      "selection_ref": "search_result|saved_group|manual_selection",
      "tags_add": [],
      "tags_remove": [],
      "aliases": [],
      "nsfw": null,
      "notes": null
    }
  ],
  "file_exceptions": [
    {
      "file_id": 123,
      "exceptions": {
        "tags_remove": [],
        "aliases": [],
        "nsfw": null,
        "notes": null
      }
    }
  ]
}
```

## Draft SQLite Table / View Options

- `metadata_observations`: original metadata observations separated from normalized tags.
- `canonical_tags`: canonical searchable tag registry built on current normalized tag evidence.
- `tag_aliases`: approved aliases / misspellings / ambiguity state.
- `tag_assertions`: file or group assertions with provenance and review status.
- `folder_metadata_manifests`: root defaults, folder overlays, group assertions, and file exceptions.
- `identity_exclusions`: explicit negative identity evidence.
- `identity_merge_history`: merge lineage.
- `identity_split_history`: split lineage.
- `asset_locations`: stable asset / version / location model.
- `asset_location_events`: move / rename / promotion / restoration events.
- `root_locations`: historical root paths for relocation readiness.

## Safety Notes

- Production SQLite remains read-only in this inventory.
- No source images, EXIF/XMP, captions, sidecars, or labels are written.
- Race / ethnicity fields remain user-provided metadata proposals, not pixel inference.
- Folder-level proposals remain browser-side or report-side evidence until an importer and write contract exist.
