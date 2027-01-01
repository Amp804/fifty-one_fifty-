# Current-Location Model Input Contract

Status: PR A current-location model input contract. Verify that current `main`
contains this module before using it; model execution remains separately gated.

## Authority

`file_id` is the stable relational identity for model work.  The immutable
`asset_id` assigned to that row is checked again when work executes.  A path is
only a location observation.  Model code must not use `files.path`, an old
absolute path, a scan result captured earlier, or a saved `G:`/`K:` path as
authority.

`CurrentModelInputAdapter` delegates all location work to
`CurrentFileLocationResolver`.  That resolver follows the authoritative
database `root_name + relative_path` through the current configured root and
uses the existing containment, reparse, regular-file, collision, and
descriptor checks.

The model adapter uses strict asset identity validation with either the legacy
contract or the maintained checkpoint v2 foundation, including its exact
location generation schema when present. The read-only display lookup and the
controlled registration writer keep their existing schema policies.

## Execution

Queue or binding facts are represented by immutable `ModelInputBinding`:

```text
file_id, asset_id, expected_content_sha256, expected_size_bytes (optional),
job_id, model_identity, model_revision, preprocessing_identity
```

There is no physical path in the binding.  `CurrentModelInputAdapter.open()`
resolves the `file_id` again, proves its current UUID, opens a
`VerifiedCurrentFileRead`, hashes that held descriptor, and compares the
observed bytes with the expected SHA-256.  The returned `VerifiedModelInput`
exposes the descriptor-backed binary stream, a path observation for diagnostics,
and provenance containing the current root-relative location, byte evidence,
mtime, and filesystem identity.  The path observation must never be reopened as
authority.

The context manager performs a final descriptor, database-location, and content
check when it closes normally.  A caller should discard its model result if
that check raises.

## Movement and replacement

A rename or move before execution is safe when the bytes are unchanged: the
second resolution finds the new current location and the original binding
remains valid.  A replacement at the same path, an expected-hash mismatch, or
an observed content change is classified as `stale_model_input`; it is not
silently processed under the old job.  A missing, unsafe, reparse, non-regular,
ambiguous, or otherwise unresolvable location remains a precise resolver block.

The open descriptor remains tied to the object that was verified.  If the
authoritative location or descriptor changes while it is held, final
verification fails and the caller must discard the result.  PR A does not try
to lock a path for the duration of inference.

## Future remote staging

The binding and provenance can produce a path-free manifest containing
`job_id`, `file_id`, `asset_id`, `content_sha256`, `byte_count`, model identity
and revision, and preprocessing identity.  A future RunPod worker may receive
staged bytes plus those facts; it must not receive a database authority or use a
machine-local `K:` path.  Result persistence and remote execution are outside
PR A.

## Scope boundary

PR A itself adds no migration, writer, receipt table, queue framework,
model-package dependency, transformers/SigLIP import, mover operation,
registration, UUID generation, or production operation. PR B now consumes this
contract for whole-image SigLIP2 only; its separate narrow receipt/writer is
documented in [`SIGLIP2_CURRENT_LOCATION.md`](SIGLIP2_CURRENT_LOCATION.md).
PR-A's path-free, descriptor-bound input contract remains the sole authority for
that integration. PR B requires an immutable model commit SHA and processor/config
digest, and its trusted receipt vectors are directly consumable by exact-policy
semantic search; legacy embeddings remain untouched.
