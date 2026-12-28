# Identity Semantics

For the authoritative ingestion and portability workflow, see [UUID ingestion and portability policy](UUID_INGESTION_AND_PORTABILITY_POLICY.md).

This document fixes the vocabulary for identity-related work without changing
the existing `asset_identity.v1` database or API representation.

## Compatibility Decision

The existing storage and serialized field name remains `asset_id`. Its precise
meaning is **a portable UUID for exactly one `files.file_id`**. The preferred
architectural term for that value is `file_record_uuid`.

```text
files.file_id (file_record_id) 1:1 asset_identities.asset_id (file_record_uuid)
```

This is a terminology clarification, not a rename. Database columns, schema
labels, Python function names, response fields such as `asset_id` and
`inserted_asset_ids`, and existing serialized payloads remain unchanged.

The current `asset_id` is not a logical-asset ID, source-photograph ID,
byte-version ID, decoded-pixel identity, derivative-family ID, person ID, or
dataset-membership ID. Those concepts require separate future models and must
not reuse the current UUID as though it already represented them.

## Terms

- **file record ID (`file_record_id`)**: the existing positive integer
  `files.file_id`. It is the internal relational key for exactly one row in
  `files`.
- **file record UUID (`file_record_uuid`)**: the preferred architectural name
  for the value stored and serialized as `asset_id`. It is an immutable,
  portable UUID assigned 1:1 to one `file_record_id`.
- **exact byte object**: one exact sequence of file bytes. Equal validated
  SHA-256 values prove equality of the compared byte sequences; different
  values prove the byte sequences differ.
- **file version**: one time-bounded byte-bearing state of a file or managed
  object. A metadata-only rewrite can create a new byte version even when the
  decoded pixels are unchanged. File versions are not represented by the
  current `asset_id`.
- **decoded-pixel content**: the decoded visual raster after a future explicit
  canonicalization policy. It is distinct from encoded bytes and is not
  currently assigned a durable identity or hash by this foundation.
- **logical asset**: a future application-level entity that may relate file
  records, versions, locations, or renditions according to reviewed policy. It
  does not exist merely because two records share evidence.
- **source photograph**: a future representation of a common original capture
  or source event that may precede crops, edits, recompressions, and metadata
  rewrites. The current schema does not prove or store this identity.
- **derivative relationship**: a directed, provenance-bearing assertion or
  reviewed candidate that one file/version was derived from another, such as a
  crop, resize, recompression, edit, or watermark change. It relates records;
  it does not collapse their file-record UUIDs.
- **location**: a logical root plus root-relative path resolved through current
  physical-root configuration. Absolute paths and filenames are location
  evidence, not identity.
- **person/face observation**: evidence about a detected face, contextual
  person association, or reviewed person link attached to a file or region.
  It is not file identity, and face similarity is not person confirmation.
- **dataset membership**: a provenance-bearing relationship between a dataset
  version and an exact selected file/version/rendition. Membership does not
  define the identity of the file, logical asset, source photograph, or person.

## Invariants

1. Paths are locations, not identities.
2. SHA-256 proves exact byte equality only. It does not prove a logical asset,
   source photograph, file version, pixel identity, or derivative relationship.
3. Face similarity is person evidence, not file identity.
4. Perceptual hashes and image/face embeddings create candidates only. They do
   not establish identity or authorize a merge.
5. No equality, similarity, metadata, path, or filename evidence automatically
   merges file records or their UUIDs.
6. An embedded UUID is an untrusted claim until it is reconciled with the
   authoritative SQLite mapping and the relevant file/location evidence. It
   cannot silently create, replace, or merge an identity.
7. The current `asset_id` contract remains exactly 1:1 with `files.file_id`.
   The schema permits at most one active UUID per file record and at most one
   file record per active UUID; complete readiness requires exactly one mapping
   for every active `files` row.
8. Manual review and provenance are required for any future logical-asset,
   source-photograph, version, pixel-content, or derivative relationship.

## Compatibility Boundary

`asset_identity.v1` already enforces the 1:1 mapping with `file_id` as the
primary key of `asset_identities` and `asset_id` as a unique value. Assignment
is independent of paths, filenames, hashes, metadata, perceptual hashes,
embeddings, face evidence, duplicate evidence, and dataset state.

Code may clarify `asset_id` as a file-record UUID in comments, docstrings, and
operator-facing descriptions. It must not rename the persisted or serialized
field until a separately designed compatibility migration exists. Future
logical-asset and source-photograph work must introduce explicit identifiers
and relationships rather than broadening the meaning of `asset_id`.
