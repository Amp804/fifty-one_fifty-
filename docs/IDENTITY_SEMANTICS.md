# Identity Semantics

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

## Permanent UUID Assignment And Media Embedding Requirement

The one-time legacy backfill is only the migration path for file records that
already exist when portable identity is introduced. UUID assignment itself is a
permanent ingestion requirement.

For newly downloaded media, the intended lifecycle is that a file remains
provisional while it is in the initial intake/pruning area. Once it passes the
first pruning gate and becomes an accepted library candidate, the controlled
ingestion path must assign its immutable `file_record_uuid`, persist the
corresponding authoritative SQLite mapping, embed that same UUID into the media
container using the reviewed format-specific metadata contract, and verify that
the embedded value can be read back exactly.

The embedded value is portable evidence, not a competing catalog. SQLite remains
authoritative. An embedded UUID must therefore be reconciled against the
SQLite mapping before it is trusted; it may never silently create, replace,
merge, or reassign an identity.

Ordinary rename and relocation must preserve the same `file_record_uuid`.
Metadata-only rewrites that preserve the managed file record must preserve the
same UUID even though they create different exact bytes. Content-transforming
operations such as crop, resize, recompression, watermark modification, or other
derivative creation require a separately reviewed derivative/version policy;
they must not automatically inherit or replace a file-record UUID merely because
an input file carried one.

The ongoing ingestion implementation must be resumable around the filesystem
metadata write and SQLite commit boundary. It must explicitly classify states
where the media contains a UUID but SQLite has not accepted it, or SQLite has
accepted a UUID but embedding/verification has not completed. Once a prepared
UUID assignment has been accepted by the authoritative guarded operation state,
recovery must preserve that exact UUID rather than generate a replacement.

Format support, exact metadata namespaces/fields, metadata-preservation rules,
write ordering, atomicity/recovery behavior, and reconciliation remain separate
implementation contracts. Until those contracts are implemented and reviewed,
production metadata mutation remains unauthorized. The requirement itself is
not optional: accepted new files are intended to receive both an authoritative
SQLite UUID mapping and a verified embedded copy of that UUID.

See `docs/UUID_INGESTION_AND_MEDIA_EMBEDDING_REQUIREMENTS.md` for the dedicated
lifecycle and scope statement.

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
