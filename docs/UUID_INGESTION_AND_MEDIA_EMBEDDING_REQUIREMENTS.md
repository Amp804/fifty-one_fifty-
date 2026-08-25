# UUID Ingestion And Media Embedding Requirements

## Purpose

This document records a permanent project requirement for portable file-record
identity. The one-time UUID backfill exists only to bring legacy file records
into coverage. After that migration, UUID assignment continues as part of the
normal ingestion lifecycle for newly accepted files.

This document states the requirement and safety boundaries. It does not authorize
production metadata mutation, schema installation, UUID backfill, registration,
or media writes by itself.

## Core requirement

Every file that survives the first pruning gate and becomes an accepted library
candidate is intended to have exactly one immutable `file_record_uuid`, stored in
the existing compatibility field `asset_id`, with the same UUID also embedded in
the media file using a reviewed format-specific metadata contract.

The desired steady-state invariant is:

```text
accepted file record
    -> exactly one authoritative SQLite file_record_uuid
    -> exactly one verified embedded copy of the same UUID where the format is supported
```

SQLite remains the authoritative catalog. Embedded metadata is portable identity
evidence that travels with the file; it is not a second authority and may not
silently create, replace, merge, or reassign an identity.

## Legacy versus ongoing behavior

### Legacy library

Existing registered files receive UUID coverage through one separately reviewed,
resumable backfill. That backfill is a migration and should not become the normal
new-file workflow.

### Newly downloaded files

A newly downloaded file remains provisional during initial intake and pruning.
Once it passes the first pruning gate, the future controlled ingestion workflow
must coordinate:

1. UUID assignment;
2. authoritative SQLite mapping;
3. UUID embedding into the actual media file;
4. read-back verification of the embedded UUID;
5. controlled registration and downstream pipeline entry.

The exact ordering and transaction/recovery protocol must be specified and tested
before production use. No step may silently replace an already accepted UUID.

## Identity stability

Ordinary rename or relocation does not create a new file-record identity. The
same UUID must follow the managed file across path and root changes.

A metadata-only rewrite that preserves the managed file record must also preserve
the UUID, even though exact file bytes and SHA-256 may change.

Content-transforming operations are different. Crop, resize, recompression,
watermark modification, composite/edit creation, or other derivative-producing
operations require a separately reviewed derivative/version policy. This
requirement does not declare that derivatives automatically inherit the source
file's UUID.

## Embedding requirements

The implementation must define a canonical UUID metadata representation and an
explicit per-format mapping. It must not assume every container has the same
metadata model or that one EXIF field is portable across all formats.

For each supported format, the contract must specify:

- supported container and extension combinations;
- canonical metadata namespace/property or field;
- exact lowercase canonical UUIDv4 representation;
- whether the write changes encoded media bytes or container-only metadata;
- read-back verification behavior;
- handling when metadata cannot be preserved;
- handling when a tool strips or rewrites metadata later;
- collision/conflict behavior when an embedded UUID already exists;
- whether unsupported formats remain blocked, require a controlled sidecar, or
  use another explicitly reviewed fallback.

Do not invent a sidecar fallback merely for convenience. The project preference
is for the UUID to travel inside the actual file wherever the format can support
that safely.

## Reconciliation rule

An embedded UUID is always a claim until reconciled with the authoritative SQLite
mapping and current file/location evidence.

At minimum reconciliation must distinguish:

- SQLite mapping and embedded UUID agree;
- SQLite mapping exists but embedded UUID is missing;
- embedded UUID exists but SQLite has no accepted mapping;
- embedded UUID conflicts with SQLite;
- duplicate embedded UUID claims appear on more than one file;
- the file has moved or been renamed while preserving identity;
- metadata was stripped after an earlier verified embedding.

Conflict must fail closed. Automatic identity merging is forbidden.

## Crash and resume requirements

The permanent ingestion path must be resumable across both database and media
mutation boundaries.

The design must explicitly handle at least:

- UUID prepared but neither SQLite nor media accepted it;
- authoritative prepared UUID accepted but media embedding not started;
- media embedding succeeds but process dies before read-back verification;
- embedded UUID exists but SQLite mapping transaction rolls back;
- SQLite mapping commits but process dies before media confirmation is recorded;
- file is moved between preparation and completion;
- metadata write changes exact bytes or file stat evidence;
- conflicting pre-existing embedded UUID is discovered;
- retry after one or more previously completed files.

Once the authoritative guarded operation state accepts a prepared UUID for a file,
recovery must preserve that exact UUID. It must not call UUID generation again to
resolve ambiguity.

## Relationship to guarded operation checkpoints

The one-time legacy backfill and the permanent new-file ingestion path have
different business lifecycles, but both need durable operation authority for
ambiguous crash recovery.

The planned database-owned guarded-operation checkpoint foundation should be
designed so the UUID backfill can use it first without becoming a generic workflow
engine. A later separately reviewed ingestion operation may reuse that foundation
only if its own evidence, media-write, registration, and recovery contract is
explicitly defined.

The filesystem operation directory, embedded metadata, and reports are not the
monotonic authority. SQLite guarded-operation state is intended to provide that
authority once the checkpoint capability is implemented and reviewed.

## Scope boundaries

This requirement does not authorize the current UUID backfill executor to embed
metadata. The legacy backfill should remain focused on establishing authoritative
UUID coverage unless a separate reviewed embedding phase is explicitly added.

Likewise, the future ingestion implementation must not be smuggled into schema
installation, registration hardening, or checkpoint-foundation PRs.

Separate review is required for:

- format-specific metadata embedding;
- media-write rollback/recovery;
- reconciliation of embedded claims;
- derivative/version identity policy;
- registration integration;
- production enablement.

## Planned dependency order

The intended sequence is:

1. finish and independently review the generic verified SQLite backup primitive;
2. harden controlled asset-identity INSERT authorization;
3. finalize and implement the database-owned guarded-operation checkpoint
   foundation;
4. integrate and complete the one-time legacy UUID backfill;
5. independently review and execute the legacy migration only after explicit
   production authorization;
6. design the permanent new-file UUID assignment and media-embedding workflow;
7. implement format-specific embedding, verification, reconciliation, and
   resumable ingestion in separately reviewable PRs.

The completion of the one-time backfill does not satisfy step 6 or 7.

## Production boundary

Until the relevant writer and reconciliation contracts are implemented,
independently reviewed, and explicitly authorized:

- do not write UUID metadata into production media;
- do not infer authoritative identity from existing embedded metadata;
- do not automatically repair metadata/SQLite disagreements;
- do not let metadata embedding become an implicit side effect of read-only
  search, preview, health checks, Open WebUI, or model processing.

The permanent requirement is nevertheless fixed: accepted new files are intended
to receive an authoritative SQLite `file_record_uuid` and a verified embedded
copy of that same UUID in the actual media file wherever supported by the reviewed
format contract.
