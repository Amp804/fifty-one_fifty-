# Managed File Move v1

## Boundary

`managed_file_move.v1` moves or renames already-registered regular files while
keeping SQLite current-location facts synchronized. It is CLI-only and does not
register files, change identity, create location history, write metadata,
copy/delete files, or run models.

SQLite is the source location authority. The manifest supplies no source path:

```json
{
  "moves": [{
    "file_id": 123,
    "destination_root_id": "decided_good",
    "destination_relative_path": "people/example/image.jpg"
  }]
}
```

The manifest is bounded to 1,000 entries. File IDs and canonical destinations
must be unique. Entries are normalized into ascending `file_id` order so an
equivalent manifest has one descriptor and batch order.

## Resolution and authorization

Every source is resolved as:

```text
file_id -> files.root_name + files.relative_path
        -> proven configured logical root
        -> current physical root + canonical relative path
```

`files.path` participates only as an exact compatibility fact in the guarded DB
update; it never overrides root-relative resolution.

The prepared source keeps that compatibility fact separately as `stored_path`.
It is the exact `files.path` value observed during preview and is used for
guarded database-state and update comparisons. The source `absolute_path` is
independently reconstructed from the current configured root and relative path
and is used only for filesystem containment, identity, hashing, and rename
operations. After a verified relocation, a legacy `files.path` may therefore
differ from the current physical source path; a successful managed move writes
the new resolved destination path into `files.path`.

The destination root must be enabled, configured, and proven by current SQLite
evidence. The canonical relative path must remain beneath it. Root and existing
parents must be stable ordinary reparse-free directories. Parents are not created.

Preview is the default and mutates no database, checkpoint, filesystem, UUID,
backup, or metadata state. Its deterministic descriptor binds the ordered move
set; source/destination roots and paths; source filesystem identity, size, mtime,
and freshly verified SHA-256; destination root/parent evidence; `file_id` and `asset_id`; schema and
database-instance facts; target profile; move/safety policy; provenance; and
timeout. The descriptor also binds the exact authoritative configuration-file
identity and SHA-256 and every configured/proven database-root identity that can
resolve each physical destination. Apply requires that lowercase SHA-256 plus acknowledgement
`MOVE_MANAGED_FILES`. Drift fails closed.

Preview, apply, and resume acquire the authoritative configuration through a
retained Windows file handle opened for read access with only `FILE_SHARE_READ`.
That lease denies incompatible writers and denies deletion, renaming, and atomic
replacement of the config object. Apply/resume retain it across preparation,
physical rename, database/checkpoint commits, and terminal verification. Resume
must reproduce the durable descriptor and prepared root mappings under a new
lease before physical mutation.

## Rejected plans

The whole plan is rejected for unknown/duplicate/identity-less files, duplicate
destinations, filesystem or DB collisions, overwrite, swap, cycle, chain, another
source as destination, traversal/alias paths, missing parents, reparse traversal,
directory/non-regular moves, cross-volume moves, unproven roots, or relevant
identity/schema/root/filesystem drift.

Database collision checks operate on the physical namespace rather than only the
requested root ID. Configured/proven roots are resolved once; for each physical
destination, the mover derives its canonical relative identity under every root
that contains it. Queries are grouped by database root, so an outer-root row and
a nested-root row cannot silently claim the same physical pathname. The same
bindings are retained in prepared evidence and rechecked while SQLite writer
exclusion is held. Distinct manifest destinations are also compared by canonical
absolute Windows identity.

Configured physical ancestors that have no explicit database-root intent and no
current SQLite namespace evidence are treated as containers and omitted from
these database bindings. An explicit-but-unproven mapping or ambiguous evidence
still blocks the move, and every proven overlapping database root remains bound
and collision-checked. A container cannot be selected as the direct destination
root; direct destinations require a proven database namespace.

There is no copy/delete fallback. On Windows, the source object is opened with
`GENERIC_READ | DELETE | SYNCHRONIZE` and only `FILE_SHARE_READ`; its final SHA-256
is read through that retained object. The verified destination parent is opened
with list/add/traverse/read-attributes/synchronize access and
`FILE_SHARE_READ | FILE_SHARE_WRITE`, deliberately denying delete/rename of that
directory. Native `NtSetInformationFile(FileRenameInformation)` receives the
source handle, the retained parent as `RootDirectory`, a simple relative Unicode
filename, and `ReplaceIfExists = FALSE`. This binds the rename to both verified
objects and makes a late destination creation fail without replacement. Other
supported platforms require `renameat2(RENAME_NOREPLACE)`.

## Durable lifecycle

The existing `guarded_operation_checkpoint.v1` schema is reused unchanged. One
file is one batch in manifest order:

```text
initialized -> prepared(N) -> no-replace rename
 -> mapping_applied(N) + files UPDATE (one SQLite transaction)
 -> committed(N) -> ... -> complete
```

The canonical prepared payload commits before rename and becomes the sole
recovery authority. It stores both locations, immutable IDs, and exact source
filesystem identity. The location update changes only `path`, `root_name`,
`relative_path`, `parent_folder`, `top_folder`, `filename`, `stem`, and
`extension`, and only if the row still matches all prepared source facts.
Those facts include the exact prepared source `stored_path` separately from
the prepared physical filesystem identity. Recovery uses the same distinction
when recognizing a source row after a rename.
`file_id`, `asset_id`, content evidence, UUIDs, and retirement state never change.

`committed` requires matching destination filesystem and DB facts. `complete`
requires all final postconditions while SQLite writer exclusion and the
operation-wide configuration lease are held. Source and parent handles exist only
for one file's critical interval and are deterministically closed; handle values
are never serialized. A rename that succeeded before a later database/checkpoint
failure leaves a prepared batch whose exact destination object is safely resumed.

Multi-file operations may have legitimate committed progress before any later
batch failure or terminal check blocks completion. Already-committed moves are
not rolled back. Blocked results report the total durably committed move count
and database write state; `head_checkpoint_type` identifies where recovery
stopped. Resume continues from that committed state after the blocking condition
is removed, and operators must not manually move committed files back merely
because the command returned `blocked`.

## Recovery

| Source observation | Destination observation | Action |
| --- | --- | --- |
| exact prepared file | absent | rename without replacement, then DB phase |
| absent | exact prepared file | continue DB phase |
| exists | exists | block as ambiguous/overwrite risk |
| absent | absent | block; durable location unknown |
| absent | different file | block; destination mismatch |
| changed file | absent | block; source identity changed |

Contradictory SQLite state also blocks. Commit errors are not speculatively
retried; a separately authorized resume re-observes the chain and both paths.

Common stable classifications include `destination_exists`,
`destination_database_collision`, `destination_parent_missing`,
`unsafe_destination_parent`, `cross_volume_move`, `stale_preview`,
`recovery_source_and_destination_both_exist`,
`recovery_source_and_destination_both_absent`, `recovery_source_changed`,
`recovery_destination_mismatch`, `relevant_state_drift`, and the checkpoint
helper's `commit_outcome_indeterminate`. Invalid path/manifest framing and schema
or root-resolution errors also block before mutation.

An operator must never repair an interrupted move with Explorer, `Move-Item`,
manual SQL, deletion of either pathname, UUID replacement, or checkpoint edits.
Preserve both pathnames and the database, record the operation ID and result, and
run only a separately authorized `--resume` with the exact original authorization
material. If both/neither path exists or identity differs, stop for review.

## CLI

Preview:

```powershell
py -3.11 tools\move_managed_files.py `
  --db-path <database.sqlite> `
  --manifest <moves.json> `
  --config <config.json> `
  --profile fixture `
  --requested-by <operator> `
  --reason <reason>
```

Apply adds `--apply`, `--preview-digest <sha256>`, and
`--acknowledgement MOVE_MANAGED_FILES`; `--operation-id` is optional. Resume
repeats the exact manifest/config/provenance/timeout/digest/acknowledgement and
operation ID with `--resume`. Prepared payloads, never caller path claims,
reconstruct in-progress entries.

Production use requires a new production preview and separately authorized apply.
Fixture tests and branch publication do not authorize a production move.

For a production catalog with checkpoint schema v2, use `--profile production`
and pass `--v2-backup-directory <existing-directory>` in the preview, apply and
resume commands. The backup directory must be outside the repository, configured
media roots and source catalog directory. The production v2 path requires the
exact v2 checkpoint, location generation and asset identity schemas. It uses the
same no-replace, same-volume move protocol as the v1 CLI.

The verified SQLite backup is published before any move checkpoint. Its name,
SHA-256 and starting location generation are recorded in the operation. The
preview binds the backup directory and starting generation. Resume checks the
backup digest and rolls the original authorization forward through the recorded
checkpoints. Use the same operation ID, manifest, preview digest, backup
directory, config and provenance. Stop on an unexplained path, identity,
generation or backup mismatch. A catalog backup does not undo filesystem
renames. Recovery normally completes the existing operation using its prepared
records and the verified source or destination file.

A future pilot should select one low-risk registered regular file, pre-create and
review its destination parent, run and archive a fresh preview, separately approve
apply, then verify the destination identity/content, missing source, unchanged
`file_id`/`asset_id`, coherent current resolver, and valid complete checkpoint
chain. Expand to five files only after that evidence is independently reviewed.

## Relationship to model work

Existing embeddings, tags, decisions, captions, and other rows remain attached
because they reference the unchanged `file_id`. New or recomputed model jobs must
resolve paths through `CurrentFileLocationResolver`; they must not consume stale
absolute-path caches. Historical direct SQLite producers for Buffalo-L face/face
crop, SigLIP2, DINOv3, perceptual hashes, identity/tag/watermark imports, and the
quarantined RTMW/YOLO pose family are not move-safe execution contracts. The
inventory in [`MODEL_PIPELINE_INVENTORY.md`](MODEL_PIPELINE_INVENTORY.md) records
26 direct writers and 5 source/EXIF mutators; none should be run after relocation
until replaced by a reviewed bounded current-location adapter.

## Fixture verification

Focused tests cover zero-mutation preview, successful move/DB update, identity
preservation, stale/absent authorization, parent and destination safety, DB
collision, invalid manifests, ordered two-file batches, interruption after rename,
resume, and ambiguous both-paths-present recovery. Windows-specific coverage also
proves config overwrite/atomic-replace/rename/delete denial and incompatible-writer
failure; outer/nested/case-only physical namespace collisions; source mutation,
replacement, rename, and deletion denial through a retained handle; destination
parent replacement denial; late destination creation with no replacement; and
resume immediately after a successful native handle-bound rename.
