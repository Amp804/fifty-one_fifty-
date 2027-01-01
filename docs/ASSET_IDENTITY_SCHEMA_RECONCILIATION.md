# Asset Identity Insert-Authorization Reconciliation

This capability reconciles one repository-proven historical state only: the
canonical pre-authorization `asset_identity.v1` schema with both identity
tables empty and only `trg_asset_identities_authorize_insert` absent. It does
not repair arbitrary partial schemas and does not change the schema label or
version.

## Historical boundary

Commit `de8350df6dc2ed9b4595ca55e6bf02925580f9b3` is the immediately preceding
canonical definition. Commit `a069bc52b6e685320b88f6d8dbf7d655934dd135`
introduced controlled INSERT authorization for PR #53. Comparing those
definitions shows two identical tables and eleven identical preexisting
triggers; the only addition is the authorization trigger. The reconciler
freezes the prior definition fingerprint and reconstructs it from the current
canonical definitions with only that trigger excluded.

## Safety contract

Preview is the default and is read-only. It creates no backup, schema object,
UUID, or guarded operation. Its digest binds the database identity, configured
target classification, provenance, timeout, current and historical definition
fingerprints, exact missing object and trigger SQL fingerprint, schema proof,
and row counts.

Apply requires the exact preview digest and acknowledgement
`RECONCILE_ASSET_IDENTITY_INSERT_AUTHORIZATION`. It proceeds only when both
identity tables and every other owned contract are exact, the missing trigger
is wholly absent without a case conflict, no unexpected or incompatible
objects exist, and both identity tables contain zero rows.

The apply sequence is:

1. Rebuild and match the authorized preview descriptor.
2. Create and verify a SQLite backup through the shared PR 0 backup engine.
3. Acquire `BEGIN IMMEDIATE` and revalidate the complete source descriptor.
4. Execute only the canonical
   `ASSET_IDENTITY_INSERT_AUTHORIZATION_TRIGGER_SQL` constant.
5. Verify exact current `asset_identity.v1` and unchanged zero row counts.
6. Commit, then classify the durable state from a fresh read-only connection.

The writer lock ends at commit. A later unrelated write may commit before
verification starts. Verification checks the schema and counts in one fresh
snapshot. Its isolated index probe uses a data-free copy of that snapshot's
`files` table and index definitions and verifies their exact signature.
Opening another file reader here could block behind a writer waiting for the
snapshot to close, or observe newer schema in WAL mode. A failed snapshot,
schema mismatch, or changed identity or file count after a successful commit
still requires recovery.

Any pre-commit failure rolls back and verifies the exact historical source
state. A commit error is classified as applied, not applied, contradictory, or
indeterminate; the verified backup is retained as recovery evidence.

## Dedicated CLI

Use `tools/reconcile_asset_identity_schema.py` with an explicit configuration
that proves the requested database/profile target. Omitting `--apply` performs
preview only. Apply additionally requires `--preview-digest`, `--acknowledgement`,
and the same normalized provenance and options used for preview.

For a disposable fixture, make the target explicit:

```powershell
py -3.11 tools\reconcile_asset_identity_schema.py `
  --db-path "<fixture-db>" --backup-directory "<fixture-backups>" `
  --config "<fixture-config.json>" --profile fixture `
  --requested-by "<operator>" --reason "<reason>"
```

`--profile fixture` is a disposable/testing contract, not a target-validation
bypass. The requested database must resolve to the explicitly configured
`fixture_path`; arbitrary non-production paths are rejected, and a database
recognized as the configured production target cannot be relabeled as a
fixture. A future production procedure must also state `--profile production`
literally and use the exact configured production target.

No profile is implicit. Preview and apply bind the selected profile and target
identity into the descriptor, so a digest from one profile cannot authorize the
other.

This tool does not install `guarded_operation_checkpoint.v1`, allocate UUIDs,
run the UUID backfill, or modify registration or media. Those remain separate
review and authorization gates. Production execution is not authorized by the
implementation task that introduced this capability.
