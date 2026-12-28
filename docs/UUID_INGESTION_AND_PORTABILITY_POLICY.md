# UUID ingestion and portability policy

SQLite is authoritative. The existing `asset_id` is a permanent file-record UUID
for one internal `files.file_id`; person UUIDs and future folder UUIDs identify
different entities. Moving or renaming a photograph never regenerates its UUID.
An embedded UUID is an untrusted claim until reconciled against authoritative
records; it must not independently create, replace, or merge identities.

New downloads may remain provisional while users review photographs and choose
what to keep. Controlled registration assigns the database UUID and creates the
file row together in a transaction. See [controlled registration](CONTROLLED_FILE_REGISTRATION.md).
This is the concrete review and registration boundary, not an undefined pruning
gate. UUID filename renaming is a configurable future policy, not a registration
prerequisite. Embedding may be deferred; future portability policies may be
configured. Neither immediate embedding nor filename changes are required.

## Implemented foundations and history

The repository contains verified SQLite backup infrastructure, INSERT
authorization, controlled registration and guarded operations. The legacy
backfill completed with 715,259 mapped file records in the historical production
snapshot recorded in the [handoff](CURRENT_HANDOFF_AND_ROADMAP.md); this is not a
current catalog count. See [backfill](ASSET_IDENTITY_UUID_BACKFILL.md),
[backup](VERIFIED_SQLITE_BACKUP.md), and [checkpoint v1](GUARDED_OPERATION_CHECKPOINT.md).
Checkpoint v1 documentation describes its original contract; maintained v2 code
also exists in `src/library_manager/guarded_operation_checkpoint_v2.py` and is
used by newer operation paths. Installation and use depend on the actual target;
this document does not assert a current production schema version. The guarded
[managed move](MANAGED_FILE_MOVE.md) preserves registered identity and is not a
metadata writer.

## Embedded claims and outstanding work

The existing [ExifTool configuration](../config/exiftool_library_identity.config)
defines `XMP-LibraryIdentity:FileRecordUUID` and
`XMP-LibraryIdentity:IdentitySchema`, with schema value `file_record_uuid.v1`.
The [Studio scan](../src/library_manager/studio_library_scan.py) reads these
fields and [reconciliation preview](../src/library_manager/studio_reconciliation_preview.py)
uses the observations as evidence. Readers and previews are not general
authorization to write embedded metadata. Metadata discovery work on a separate
development branch must be reviewed and merged before it is treated as main.

A future reviewed writer and portability policy must specify and verify supported
formats and unsupported cases; ordering relative to registration and recovery;
preservation of originals and other metadata; post-write read-back; changed byte
hashes and content verification; sidecar handling; interrupted-operation recovery;
and duplicate or conflicting identity claims. Existing hashes and relocation
certificates must be revalidated after any metadata edit. Each write requires its
own guarded operation and authorization.
