# Asset Identity And Workflow Foundation

This foundation assigns a portable UUID to each existing file record and keeps
that record identity separate from current physical location and user-defined
workflow state. The compatibility field `asset_id` means `file_record_uuid`:
exactly one UUID for exactly one `files.file_id`. It is not a logical-asset or
source-photograph identity. See `docs/IDENTITY_SEMANTICS.md` for the
authoritative vocabulary. This foundation does not migrate production,
backfill legacy rows, move a file, change local production configuration, or
write embedded metadata.

## Identity Contract

The existing numeric `files.file_id` remains the internal relational key. Every
existing value and every relationship that already points to it must remain
unchanged. A new additive `asset_identities` table maps each `file_id` to one
lowercase canonical random UUIDv4. The database/API name remains `asset_id`;
its preferred architectural term is `file_record_uuid`:

```text
files.file_id (existing, preserved) 1:1 asset_identities.asset_id (portable)
```

`asset_id` identifies that file record only. It is not derived from a path,
filename, drive, SQLite sequence, hash, mutable metadata, pixel content,
similarity evidence, person, dataset membership, or a proposed logical/source
asset. Its exact domain is SQLite `TEXT` containing 36 ASCII
bytes in lowercase canonical hyphenated UUIDv4 form with the RFC variant.
NULs, suffixes, whitespace, controls, BLOBs, numeric coercions, non-v4 values,
and non-RFC variants are rejected consistently by Python, SQLite constraints,
and planner validation after values reach their respective validation
boundaries. Python mutation helpers accept exact built-in `str` values; SQLite
constraints validate the stored SQLite type and value after driver adaptation.
SQLite enforces one mapping per `file_id` and a unique `asset_id`. Equal hashes
do not merge records.

Assignment provenance is part of the immutable record. `assigned_at` uses
`YYYY-MM-DDTHH:MM:SS.mmmZ`; `assignment_source` is a 1-64 byte ASCII machine
token matching `[a-z][a-z0-9_.:-]{0,63}`. Neither may be blank, control-only,
coerced from another SQLite type, or changed by an ordinary update.

The timestamp domain is the proleptic-Gregorian calendar from year 0001 through
9999. Python and SQLite independently validate month length, Gregorian leap
years, and time-field bounds; SQLite does not depend on a nullable
`strftime()` result.

Current hashes, face/image/visual embeddings, tags, identity links, duplicate
families, regions/crops, derivatives, pose results, watermark annotations, and
processing state remain attached through their existing direct or indirect
`file_id` relationships. At the time of this foundation assessment production
had no portable asset UUID; the legacy backfill has since completed.
`files.path` is the only location uniqueness constraint; `(root_name,
relative_path)` is not SQLite-unique and remains application-validated pending
a separate collision migration.

Schema inspection found 22 tables outside `files` with direct
`file_id`-style columns: `aliases`, `asset_families`,
`asset_family_members`, `asset_hashes`, `face_embeddings`,
`face_identity_matches`, `file_container_roles`, `file_identity_links`,
`file_visual_embeddings`, `image_derivatives`, `image_embeddings`,
`image_regions`, `image_tags`, `perceptual_hashes`, `person_instances`,
`person_label_assertions`, `person_pose_file_runs`,
`pose_derived_file_summaries`, `pose_derived_labels`,
`pose_derived_person_metrics`, `pose_derived_regions`, and
`watermark_annotations`. Some are enforced foreign keys and others are schema
conventions; further tables attach indirectly through identities, regions,
person instances, families, or policy/run keys. None is re-keyed here.

The additive table is deliberately smaller and safer than rebuilding the large
`files` table or replacing the many existing `file_id` relationships. It also
does not mistake the synthetic fixture's conceptual `assets` table for a
production identity implementation.

New controlled registrations reserve IDs explicitly under `BEGIN IMMEDIATE`.
The next ID is one greater than the highest current `main.files.file_id`,
durable `main.asset_identity_retirements.retired_file_id`, or
`main.sqlite_sequence` high-water value whose table name matches `files`
case-insensitively. Only the main catalog participates; TEMP and attached
catalogs cannot raise or redirect the allocation floor. A missing
`sqlite_sequence` table or missing `files` row is normal, while a malformed
non-integer high-water value fails closed. The allocator never edits the
sequence directly. A batch consumes consecutive values from the resulting
floor. The `files` row and identity mapping are inserted in one transaction. A
failure in either insert rolls back both. An idempotent repeat returns the
original `file_id` and `asset_id`.

## Identity Retirement Lifecycle

Ordinary update, delete, reassignment, UPSERT, and replacement of an active
identity are blocked. Ordinary raw insertion of a new mapping is also blocked
by a persistent authorization trigger. The controlled insert helper grants
that trigger one connection-local use only when all five persisted values
(`file_id`, `asset_id`, `assigned_at`, `assignment_source`, and
`schema_version`) exactly match its validated bound values. It temporarily
enables and then restores `trusted_schema` only when SQLite requires it to run
the private Python function from the persistent trigger. A future backfill can
invoke this single-row helper repeatedly within its caller-owned transaction;
it does not receive a batch-wide authorization grant. Authorized removal uses
one controlled helper inside a caller-owned transaction. For only the duration
of its ledger INSERT, that
helper installs an ephemeral connection-local authorization function and
invalidates its one-use private state in cleanup, replacing the callable with
an always-deny connection-local function where cleanup succeeds. The owned
retirement trigger checks that capability
before any lifecycle mutation, so caller-supplied ledger values and ordinary
raw SQL cannot activate retirement. The helper appends the complete original
assignment and available parent path to the immutable
`asset_identity_retirements` ledger before the active mapping is removed.
Retired UUIDs and numeric `file_id` values remain permanently reserved.
Neither can identify a later file record.

The supported actions are:

- `file_retirement`: retire the identity and parent row atomically;
- `orphan_repair`: retire a still-canonical historical mapping only when its
  parent is already absent.

Generic committed-assignment rollback and labeled registration rollback are
disabled. A failed uncommitted registration uses ordinary transaction rollback.
After commit, an intentional removal is recorded truthfully as
`file_retirement`. Any future migration/backfill or operation-specific
correction needs a separately reviewed operation ledger and exact authorization
evidence; caller-supplied source/reason/action text is not authorization.

If a downstream relationship blocks parent deletion, the retirement ledger
insert and identity removal roll back with it. An uncommitted registration uses
ordinary transaction rollback and creates no retirement event. Archive or
tombstone operations that retain the `files` row also retain its active
identity.

Supported identity mutation helpers require a caller-owned active transaction,
`PRAGMA foreign_keys=ON`, exact schema readiness, and the required parent
state. Owned before/after triggers block ordinary missing-parent insertion,
mapped-parent deletion, replacement through either declared conflict key, and
explicit, implicit, or UPDATE-based reuse of retired numeric IDs even on an
FK-off connection. The controlled helper itself refuses FK-off operation.

The same connection-local boundary prepares, but never executes, the exact
identity INSERT and retirement-ledger INSERT programs before helper work. It
rejects any caller-local TEMP trigger activated by those programs, including a
TEMP trigger reached by the retirement trigger's nested active-identity
DELETE. This prevents a TEMP trigger from suppressing a requested assignment,
stealing the retirement helper's one-use authorization, redirecting retirement,
creating a shadow mapping or ledger row, or leaving commit-able partial state
through SQLite `RAISE(FAIL)`. Rejection occurs before UUID/numeric allocation,
callback execution, or row mutation and does not end an outer transaction or
savepoint.

The controlled helpers are the only supported identity mutation protocols.
Application code must not insert directly into either canonical table; without
the connection-local capability, such an INSERT is rejected before its
destructive trigger body can run. This boundary is an application integrity
control, not a sandbox against privileged Python that deliberately registers
the private function or a privileged caller that changes or drops owned schema
objects. Those actions and other deliberate integrity disabling are outside
the supported guarantee.

## Legacy And Migration Boundary

Schema installation is explicit. Imports, API startup, health checks, ordinary
reads, previews, and the read-only planner never create or change a table and
never allocate an ID. When `asset_identity.v1` is absent, incompatible, or does
not cover every legacy `files` row:

- existing read-only capabilities continue where their own contracts permit;
- identity-aware reads represent the missing mapping explicitly;
- controlled registration apply fails closed with `migration required`;
- no row is silently backfilled.

The read-only identity planner reports schema readiness, total registered
records, mappings present, missing mappings, malformed UUID and provenance
rows, malformed retirement provenance, duplicate UUID, active-file, and
retired-file mappings, orphans, retirement rows, and any active/retired UUID or
numeric-ID conflict. One authoritative query-only connection and explicit
SQLite read transaction cover structural inspection and all counts. A separate
isolated query-only connection compiles index-maintenance programs without
executing them. A second data-free schema clone compiles the supported
`main.files` INSERT, UPDATE, and DELETE programs described below. Complete
coverage requires exact equality among total files, distinct linked files, and
active identity rows, plus zero malformed, duplicate, orphan, conflict, and
count-invariant findings. Damaged structures never trigger an unsafe join, and
the configured progress-handler timeout applies to the complete snapshot.

Readiness is an exact versioned contract, not SQL-fragment matching. Inspection
requires `files.file_id` to be the sole declared `INTEGER PRIMARY KEY` and a
true SQLite rowid alias. `WITHOUT ROWID` parents and indexed primary-key
variants are rejected even when table metadata otherwise looks similar.
`files.path` must be visible `TEXT NOT NULL`. The existing UNIQUE conflict
contract is unchanged: every non-primary-key UNIQUE key must be a non-partial,
ascending, single-column BINARY key on `files.path`. Nullable, missing, partial,
composite, expression, descending, or differently collated uniqueness fails
closed. Parent-path checks and comparisons use explicit BINARY semantics.
Separately, every key term of every maintained `main.files` index, unique or
non-unique, must use SQLite's built-in BINARY, NOCASE, or RTRIM collation.
Inspection also compiles `EXPLAIN REINDEX` separately for every actual
`main.files` index on an isolated collation-vanilla query-only probe whose
`main.files` schema signature matches the caller. REINDEX is never executed.
This detects custom collation dependencies hidden inside expression logic or
partial predicates. Missing dependencies are registered as dummy callbacks only
on that isolated probe so inspection can enumerate further dependencies; they
are never installed on the caller or writer connection and are never persisted.
A custom declared/default column collation alone remains
acceptable when no maintained index depends on it. Built-in-collated non-unique
composite, expression, partial, and descending indexes remain acceptable under
this separate check only when their compiled maintenance programs expose no
custom dependency; the UNIQUE key-shape restrictions are not applied to them.
If a maintained index requires another unavailable application function, fresh
maintenance compilation is separately reported as unready and the parent fails
closed rather than leaking a later SQLite write error.
Persistent non-owned triggers targeting `main.files` are incompatible even
when their direct dependencies are built-in: their side effects are outside the
identity contract and can create, replace, or remove parent rows without the
corresponding identity transition. Inspection retains every persistent trigger
fact privately and reports exact unexpected-trigger totals with bounded
samples.

Inspection also prepares three schema-qualified write programs: the controlled
registration INSERT column surface, one UPDATE assigning every writable column
to itself, and DELETE. To avoid both the incomplete DML bytecode SQLite emits
for a filesystem `mode=ro` database and any full-data copy, inspection builds a
small data-free in-memory schema clone. It creates only schema definitions and
column-compatible placeholders, never source rows. Exact table DDL and unique
indexes are retained only for direct `files` foreign-key targets so valid
parent-key contracts are not reduced to false `foreign key mismatch` findings;
unrelated broken views do not taint files readiness. The builder does not
evaluate a trigger, CHECK expression, generated expression, or maintained index
expression. It is closed, and its data-free schema is reopened on a fresh
connection with `PRAGMA query_only=ON` before any `EXPLAIN` program is prepared.
Missing functions and collations are temporarily represented only on that probe
so further dependencies can be enumerated. The callbacks are never installed
on the caller/writer connection, never persisted, and never invoked by
inspection.

This compile surface detects write-required CHECK constraints, virtual and
stored generated columns, trigger `WHEN` clauses and bodies, writer-owned
columns that have become generated, malformed stored expressions, and other
prepare failures. Unavailable functions, unavailable collations, malformed
definitions, and other failures remain distinct complete private facts.
`files_write_dependencies_ready`, `unexpected_files_trigger_count`, and
`files_write_dependency_error_count` expose exact decisions and totals; their
public name/error lists are deterministic bounded samples with truncation
flags. Built-in functions and BINARY, NOCASE, and RTRIM remain accepted.
Constant-folded expressions that SQLite proves it never evaluates do not become
theoretical blockers. TEMP and attached objects are excluded from persistent
main-schema diagnostics. A caller-local TEMP trigger that actually compiles for
a supported `main.files` mutation, identity INSERT, retirement INSERT, or the
retirement program's nested identity DELETE is nevertheless rejected before
installer or mutation work, because it is active on that connection rather
than a harmless decoy. TEMP triggers on unrelated, TEMP, or attached tables and
identity-owned events that the supported programs cannot invoke remain
ignored. A fresh planner connection cannot inherit another connection's TEMP
state, so persistent inspection and planning remain intentionally separate
from this runtime guard.

Inspection also validates exact ordered identity and retirement
columns, types, nullability, defaults, primary and unique keys, BINARY
collations, foreign keys, owned indexes, owned triggers, and canonical owned
DDL. Missing clauses, weakened or comment-spoofed checks, unexpected required
columns, extra identity-table indexes or triggers, and other write-incompatible
variants are rejected. Parent discovery reads typed main-schema object rows in
a deterministic order and follows SQLite's case-insensitive identifier
resolution while retaining actual spelling. A case-variant alias, view, or
other wrong object type is therefore classified deterministically rather than
being treated as absent or selected through arbitrary row order. TEMP objects
do not redirect main-schema helpers, and installation fails before DDL when a
conflicting TEMP name is present. Discovered names are passed through
parameterized structural SQLite interfaces qualified to SQLite's built-in
`pragma` namespace, so a legal table named like a table-valued PRAGMA cannot
redirect or crash inspection. Before any such structural inspection, the
connection's typed database list is checked and any attached alias matching
`pragma` case-insensitively produces a bounded incompatible result; installer
and mutation entry points reject it. Main-schema reserved-name conflicts are
also incompatible. Legal quoting cannot become SQL or crash inspection.

Schema status is:

- `absent`: the parent is valid and no identity-owned object exists;
- `partial`: a recognizable compatible subset exists but is incomplete;
- `damaged`: the parent or an owned object type/shape is structurally unusable,
  including a wrong parent object/type, rowid contract, UNIQUE key shape, or a
  stored `main.files` write definition proven malformed by compilation;
- `incompatible`: complete-looking owned objects differ from the exact contract,
  or a structurally inspectable parent has a maintained index that requires a
  collation outside BINARY, NOCASE, and RTRIM, or a per-index maintenance
  program cannot compile on a fresh supported probe, or a non-owned
  `main.files` trigger or non-malformed stored files-write dependency is outside
  the supported fresh-connection contract;
- `ready`: every structural and canonical-DDL condition matches.

The explicit installer enables foreign keys, acquires `BEGIN IMMEDIATE` before
inspection, treats `ready` as a successful no-op, installs only from `absent`,
and fails closed for every other status. Any failed installation rolls back
the complete attempt. Emergency recovery first disables persistent progress
cancellation so it cannot repeatedly interrupt rollback, then attempts the
installer-owned rollback. If rollback fails or the transaction remains active
such that atomic recovery cannot be proven, the installer raises an explicit
recovery error chained from the original failure and reports whether
cancellation disabling also failed; callers must discard that connection and
must not report a clean rollback. After a successful install, successful no-op,
or proven
rejected/rolled-back attempt reached with no caller transaction, the connection
is left with foreign-key enforcement on. Compatible concurrent installers
converge in DELETE and WAL journal modes. Imports, startup, health checks,
planners, previews, and ordinary reads still never install schema.

Production schema installation is available only through the explicit guarded
installer and remains separate from the resumable UUID backfill. The repository
has no general migration framework; this is one schema-only installation
primitive and is never invoked automatically.

The installer reserves one cryptographically nonced temporary backup basename
in a separately classified safe directory. On a backup or verification
failure, cleanup considers exactly four possible candidates derived without a
directory scan or glob: that temporary database and its exact `-wal`, `-shm`,
and `-journal` companions. Reserving the nonce and pathname proves ownership of
the exclusively created temporary database only; it does not prove ownership
of a sidecar that may appear later. Stable filesystem identity means the device
and file identity plus file type, Windows attributes, and link count. It is
deliberately distinct from complete stat evidence, which additionally binds the
canonical path, safe-parent identity, full mode, size, highest-resolution atime,
mtime and ctime exposed by Python, and creation/birth time where the platform
exposes it.
A sidecar becomes cleanup-eligible only when the installer seals that complete
evidence after its final controlled SQLite operation while the owning connection
is still open. Repeated live observations must retain stable identity. Close-time
disappearance is accepted; a retained artifact must exactly match the sealed
complete evidence after close and again immediately before pathname unlink.
Same-inode content or metadata changes therefore block deletion.

The temporary primary database remains mutable during copying and logical
verification, so its reservation-time metadata is not treated as a final seal.
After all controlled SQLite handles retire, streaming SHA-256, fsync, and a
complete stat snapshot establish publication evidence. Publication revalidates
that seal, rehashes and reseals immediately before the no-overwrite hard link,
then validates the post-link complete evidence again before unlinking the
temporary name. A same-inode content or metadata change blocks publication and
unlink.

One authoritative retirement outcome covers every backup connection, every
cursor it creates (including cursors created inside database-identity capture),
and its progress/trace callbacks. Every tracked cursor is explicitly offered one
independent close attempt before final sidecar observation, callback retirement,
and connection close. Retirement must be proven before hashing, fsync/final
sealing, publication, any cleanup or temporary-name unlink, production-writer
construction, `BEGIN IMMEDIATE`, or schema DDL. Observation, cursor close,
callback removal, or connection-close failure is permanent for that attempt:
all temporary artifacts are preserved, the primary failure remains primary,
and cleanup reports `failed_cleanup_unproven`. Published backups, their
sidecars, unobserved exact-path files, replacements, and unrelated neighbors
are preserved. Complete removal or proven absence reports
`failed_cleanup_proven`.

Windows pathname unlink still has an unavoidable narrow race after the final
validation. This path-based implementation does not claim handle-relative
atomic deletion; detected ambiguity fails closed rather than eliminating that
OS boundary.

Operational evidence from the blocked 2026-08-23 production attempt showed
that backup copying plus logical verification exceeded the explicitly bound
120-second timeout before any schema DDL. The default remains 120 seconds. A
future production preview must explicitly bind a separately reviewed longer
timeout before any corresponding apply can be authorized; an apply must not
silently widen the previewed deadline.

## Identity Versus Location

A location is:

```text
logical root_id + root-relative path + current configured physical root
```

The current physical root is replaceable configuration. Changing the physical
path from `G:` to `K:` must not change `root_id`, `database_root_name`,
`relative_path`, `file_id`, or `asset_id`. Cached absolute paths in legacy
`files.path` are diagnostic history, not authority for resolving the current
file.

The read-only reconciliation preview reconstructs both locations from the
current logical-root configuration and safe relative paths. It reports
evidence and a decision classification; it never updates a cached path, moves
or copies a file, overwrites a destination, allocates an ID, or changes
configuration. It distinguishes:

- the recorded location;
- a move candidate when only the proposed location has matching identity;
- a copy/duplicate candidate when both locations are present;
- an occupied destination;
- duplicate or conflicting identity evidence;
- a missing identity;
- exact-hash-only and weak-evidence candidates;
- an unregistered file.

Filename alone is never move evidence. A stored exact hash corroborates
identity but is neither an identity nor permission to merge. Default preview
hashes zero files; explicit pair verification is bounded to the two requested
files. Windows case/separator/Unicode aliases, containment, traversal,
reparse/special entries, and canonical path collisions are validated before a
decision.

Reconciliation preserves or challenges a claimed file-record mapping; it does
not infer a logical asset or source photograph. Equal hashes, perceptual hashes,
embeddings, filenames, metadata, or path evidence never merge file records
automatically.

Future app-controlled moves can use a reviewed preview as the input to a
separate manifest/confirmation/audit operation. Explorer moves remain
untrusted observations: the preview may identify a candidate, but no path is
silently reconciled from absence at the old location.

## Configurable Workflow Stages

Workflow stage is independent of physical root, original source, people or
collections, tags/classifications, and processing policy. Stage configuration
uses stable user-defined keys and labels with:

- one or more logical-root/path-prefix ownership scopes;
- deterministic precedence for nested scopes;
- a management policy (`managed`, `unmanaged`, or `excluded`);
- a registration policy (`never`, `explicit_promotion`, or `discovery`);
- optional human-review and processing-profile declarations;
- allowed destination stage keys.

Stage names are not hard-coded. Transitions are directional but need not be
linear; a configured return to an earlier review stage is valid. Only
`managed + discovery` authorizes future automatic discovery. Unmanaged,
excluded, unowned, and ambiguous scopes fail closed for automatic
registration. Excluded material requires `never`.

The tracked example at `docs/examples/workflow_stages.example.json` describes
possible raw social intake, review, decided material, an established
social-media identity registry, and unmanaged or generated storage. Folder
names are routing hints only. Paths that suggest race, ethnicity, NSFW status,
a person, theme, or style are not verified truth and may only seed correctable
future assertions.
The example does not prescribe renaming current `erome_new`, `erome2`,
`decided_good`, `decided_people`, or `ig` folders.

## Embedded Metadata Is Deferred

The authoritative [UUID ingestion and portability policy](UUID_INGESTION_AND_PORTABILITY_POLICY.md)
supersedes the historical proposed sequence below. Backup, schema installation,
controlled registration and legacy backfill have since been implemented.

No JPEG, PNG, WebP, GIF, HEIC, video, or production file is changed here. A
future metadata phase may use one documented custom namespaced XMP field (or a
justified portable alternative), and a reconciled embedded value must equal the
SQLite `asset_id` for that exact file record. Any embedded UUID is an untrusted
claim until reconciled; reading it must not create, replace, or merge an
identity.

That later phase must define and test:

- a supported-format matrix and explicit unsupported-format behavior;
- atomic temporary-file replacement;
- backups, recovery, and interrupted-write handling;
- pre-write and post-write byte hashes;
- pixel/content-equivalence verification;
- duplicate embedded-ID and database/embedded mismatch detection;
- metadata stripping and external-editor behavior;
- G-to-K copy verification.

Metadata changes bytes even when pixels do not change. Existing byte-hash
relocation certification therefore cannot survive metadata writing unchanged;
the relevant certification must be re-established afterward.

## Historical Proposed Order

1. Merge and review the identity/workflow foundation.
2. Implement controlled SQLite backup, schema migration, and asset-ID backfill in a separate PR.
3. Verify all production IDs and database relationships.
4. Pilot metadata writing on copied examples of every supported format.
5. Implement guarded metadata writing in another PR.
6. Embed IDs only into explicitly managed files.
7. Copy only authorized changed managed files from G to K.
8. Verify embedded IDs, bytes, and pixel/content equivalence.
9. Re-establish relevant relocation certification.
10. Complete dump-list and registration-safety work.
11. Preview and separately authorize the K root remap.
12. Preserve G until rollback and source deletion are separately approved.

The historical proposal above does not establish that a K cutover is ready.

## Read-Only Planning Commands

Identity readiness and legacy coverage:

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
py -3.11 tools\plan_asset_identity.py --profile fixture
```

One move/remap preview:

```powershell
py -3.11 tools\preview_asset_reconciliation.py `
  --profile fixture `
  --file-id 123 `
  --destination-root-id logical_root `
  --destination-relative-path "folder\image.jpg" `
  --summary
```

For normal non-help execution, both commands print JSON to stdout. Their
argparse `--help` output is the intentional human-readable exception and exits
without the JSON contract. They have no apply, backfill, report, or output-file
option. Reconciliation hashes zero files unless `--verify-sha256` is supplied,
and that option is hard-bounded to the requested source/destination pair.

The identity planner exits `0` only when schema and coverage are ready, `2`
when a completed inspection proves installation, migration, backfill, or
repair is required, and `1` for invalid invocation or an operational failure.
Locks, busy expiration, authorization/query-only conflicts, inaccessible or
unreadable databases, I/O failures, and corrupt databases are operational; a
healthy locked database is never labeled damaged.

For the identity planner's normal execution path, one absolute monotonic
deadline spans database opening/configuration where controllable, small
fixed-quantum busy retries, transaction start, schema and count work, plan
assembly, public projection, serialization, and the final check immediately
before stdout is written. Cleanup is always attempted. A primary timeout,
query, or planning failure retains precedence over a cleanup failure; cleanup
failure becomes the reported primary error only when no earlier failure exists.

The deadline is an automation bound, not hard real-time scheduling. Interpreter
and module startup before the operation deadline, OS scheduling and filesystem
stalls, SQLite progress-callback granularity, and a blocking stdout device after
the final write has begun cannot be preempted precisely. Non-positive CLI
timeouts are invalid arguments.

Internal computation uses complete private schema facts. Public diagnostic
collections are separate deterministic samples of at most 24 items, each at
most 160 characters, with total counts and truncation flags; truncation never
changes readiness or coverage decisions. Every normal success or failure emits
exactly one compact JSON line and no traceback. The final encoded line,
including its newline, is at most 32,768 UTF-8 bytes. Oversized or
unserializable results fail closed to a fixed bounded
`planner_output_limit`/operational error rather than reusing unbounded payload
fields.

`--db-path` accepts an ordinary filesystem path only. SQLite URI syntax such as
`file:...`, query parameters, and alternate URI modes are rejected rather than
being interpreted as a second connection-policy surface.

Previously accepted weakened draft-v1 schemas are now `incompatible`;
automation must handle exit code `2` and the added schema-status, invariant,
provenance, and retirement fields. An unsupported maintained-index collation is
also `incompatible`, not `damaged`, and reports
`files_index_collations_ready=false` with exact total counts and bounded,
deterministic samples. These are exact diagnostic totals; coverage counts are
reported unavailable rather than as misleading zeros when inspecting parent
data through the unsupported index cannot be proven safe. Other fresh
maintenance-compile failures report
`files_index_write_program_ready=false` with exact error totals and bounded
`files_index_write_program_errors`; the planner remains non-ready and its normal
CLI exit is `2`. Unexpected persistent files triggers and write-program
dependency failures likewise report
`files_write_dependencies_ready=false`, exact unexpected/error totals, and
bounded deterministic `unexpected_files_triggers` and
`files_write_dependency_errors` samples. Unavailable dependencies and other
non-malformed compile failures are `incompatible`; a proven malformed stored
definition is `damaged`. The retirement ledger is additive and does not re-key
existing relationships. This correction does not change
registration batching, Windows path semantics, reconciliation classifications,
workflow policy, unrelated report-file behavior, metadata
writing, relocation, or production migration authorization. The exact label
remains `asset_identity.v1` with schema version `1`: these are corrections to an
uncommitted, not-yet-installed foundation, not a production schema-version
upgrade. Backup, production migration, resumable backfill, verification, and
rollback remain a separately authorized correction-pass-2 scope. Pass 1D does
not register dependencies on caller or writer connections, never persists them,
and does not execute REINDEX or alter or rebuild parent indexes. Pass 1E extends
that compile-only rule to stored files-table write dependencies and never
executes a probed INSERT, UPDATE, DELETE, trigger, CHECK, or generated
expression. Temporary dummy callbacks exist only on isolated data-free probes.
Remediation of a custom collation, function, parent index, trigger, CHECK, or
generated definition remains correction-pass-2 work.
