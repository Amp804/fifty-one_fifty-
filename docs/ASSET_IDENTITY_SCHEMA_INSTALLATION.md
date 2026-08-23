# Asset Identity Schema Installation

## Purpose and boundary

`tools/install_asset_identity_schema.py` is a guarded, CLI-only operation that
installs the canonical `asset_identity.v1` schema into the configured
production database target. It installs schema only: it does not generate UUIDs,
backfill rows, register files, alter media, or expose an HTTP endpoint.

The persisted compatibility field `asset_id` remains a one-to-one
`file_record_uuid` for `files.file_id`. It is not a logical asset, image-content,
duplicate-family, person, or dataset identity.

## Operator workflow

Start with a dry run; `--apply` is never implied:

```powershell
py -3.11 tools/install_asset_identity_schema.py `
  --db-path <configured-production-database.sqlite> `
  --backup-dir <separate-approved-backup-directory> `
  --operation-id <operation-id> `
  --requested-by <operator> `
  --reason <reason>
```

Review the path-redacted result and retain its `preview_digest`. Applying needs
both that exact fresh digest and the independent human acknowledgement:

```powershell
py -3.11 tools/install_asset_identity_schema.py `
  --db-path <configured-production-database.sqlite> `
  --backup-dir <separate-approved-backup-directory> `
  --apply `
  --preview-digest <64-lowercase-hex-digest> `
  --acknowledgement INSTALL_ASSET_IDENTITY_SCHEMA `
  --operation-id <operation-id> `
  --requested-by <operator> `
  --reason <reason>
```

All three provenance values are required for apply and are normalized under the
controlled-registration printable-Unicode policy. The configured-production
target classifier must agree with the requested `production` profile; fixture,
alternate, path-alias, or replacement targets fail closed.

## Preview, backup, and transaction behavior

The private preview descriptor binds the canonical schema definition,
configured-target classification, database identity and WAL-visible logical
state, existing schema/count state, backup-parent classification, provenance,
and timeout. The public result contains only a bounded target summary and
digest, never database, configuration, backup, or repository paths.

Before DDL, the installer creates a pre-install backup through this lifecycle:

`not_started` -> `temporary_created` -> `copied` -> `logically_verified` ->
`hashed` -> `published_verified`.

The source is opened only with SQLite URI `mode=ro`; SQLite's backup API copies
one committed snapshot, including WAL-visible rows, without checkpointing or
changing the source journal mode. The destination is an exclusively reserved,
same-directory temporary regular file. Publication uses atomic no-overwrite
hard-link publication after integrity, logical-state, streaming SHA-256, and
fsync checks. A failure cleans up only an owned temporary artifact. A verified
published backup is retained if later schema DDL rolls back; restoration is a
separate authorization.

The service owns `BEGIN IMMEDIATE`, deadline enforcement, validation, commit,
and rollback. It reclassifies the target before backup, writer connection,
DDL, and commit. If the source changes during backup, no writer is opened.

If a driver raises during commit, the installer never assumes that rollback or
no write occurred.  It closes the writer and independently inspects the
durable state through a guarded read-only connection.  The resulting bounded
recovery classifications are `commit_confirmed_after_error` (the exact schema
is present), `commit_not_applied` (the original state is present), or
`commit_outcome_indeterminate` (neither can be proven).  Confirmed and
indeterminate outcomes retain the verified backup and use the CLI's distinct
nonzero recovery-required exit code.  Public results expose only
`provenance_bound: true`; complete normalized provenance remains private
authorization evidence bound into the preview digest.

## Exact installed schema and expected state

The canonical schema contains these two tables:

- `asset_identities`
- `asset_identity_retirements`

It also contains these eleven triggers:

- `trg_asset_identities_immutable_insert`
- `trg_asset_identities_immutable_update`
- `trg_asset_identities_immutable_delete`
- `trg_asset_identity_retirements_validate_insert`
- `trg_asset_identity_retirements_apply_insert`
- `trg_asset_identity_retirements_immutable_update`
- `trg_asset_identity_retirements_immutable_delete`
- `trg_files_asset_identity_delete_guard`
- `trg_files_asset_identity_insert_guard`
- `trg_files_retired_file_id_insert_guard`
- `trg_files_asset_identity_file_id_update_guard`

Installation creates zero UUIDs and zero identity mappings. The expected
post-install condition is therefore schema-ready but coverage-incomplete.
Controlled registration remains blocked until the later, separately authorized
identity backfill establishes complete coverage.

The production readiness audit recorded 715,259 legacy `files` rows requiring
that later backfill. This schema installer neither performs nor authorizes it.

## Current authorization boundary

Production schema installation remains unauthorized until this branch has been
reviewed and merged, a new verified backup is created, and a separate execution
authorization is given. This tool starts no service and exposes no HTTP route,
port 8001, Open WebUI, or FiftyOne surface.
