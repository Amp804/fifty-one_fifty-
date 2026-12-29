# SigLIP2 bounded batch executor

`library_manager.siglip2_batch` is the narrow operator boundary for real,
whole-image SigLIP2 coverage. It consumes an immutable JSON manifest and uses
the existing current-location adapter, verified SigLIP2 seam, and trusted
receipt writer. It does not add a queue or completion table.

For the separately fingerprinted L2 output policy, see [Model processing configuration](MODEL_PROCESSING_CONTRACT.md).

## Manifest and preview

The manifest must be version `siglip2_whole_image_batch.v1`, contain the exact
policy (model, immutable revision, processor digest, preprocessing,
normalization, encoding, and dimension), ordered entries, and a
`manifest_sha256` over the canonical JSON payload excluding that field. Each
entry binds `file_id`, `asset_id`, SHA-256, size, logical root, and relative
path (mtime is optional evidence). Absolute caller paths are rejected; the
current location is resolved from authoritative SQLite at execution time.

Preview is the default and is read-only. It validates the digest, policy,
duplicates, identity, current hash/size/mtime, current resolver eligibility,
receipt state, exact trusted receipt-schema readiness/structural fingerprint, and the
configured database target. It reports total,
`already_complete`, `pending`, `stale`, and `blocked` rows without loading the
GPU model or creating progress evidence.

Example:

```powershell
$env:PYTHONPATH = "G:\Programs\library_manager\src"
python tools\run_siglip2_batch.py batch.json `
  --expected-digest <manifest-sha256> --limit 1000
```

## Apply and resume

Apply requires an explicit `--limit` within the executor maximum (5,000), the
exact `--expected-digest`, `--progress-dir`, and acknowledgement
`RUN_SIGLIP2_BATCH`. The operator supplies one already-pinned runner; the
provided Transformers runner loads the pinned model and processor once per
run, calls `get_image_features` with image inputs, selects `pooler_output`
explicitly, and rejects missing, malformed,
non-1152, or non-finite tensors. No tensor is used as a Boolean fallback.

The legacy raw policy preserves pooler values under `none_v1` and stores them as
little-endian float32. The historical embedding queue applied L2 normalization
and did not record the exact model and processor revisions in its rows. Treat
legacy vectors as a separate evidence set. Matching model names and dimensions
are insufficient to establish compatibility.

Each pending file is independently resolved, hashed, decoded, inferred,
revalidated, and persisted through the existing writer. One file is one SQLite
transaction. A path-only move is allowed when the same `file_id`, UUID, and
bytes are proven; content drift is stale and is never silently rebound.

The exact current-policy receipt is the sole completion authority. On restart,
the manifest, current input bytes and policy are revalidated and matching receipts are
skipped, regardless of the progress log. A missing log event after COMMIT is
therefore safe; a log claiming completion without a receipt is not.

The artifact directory is required to be absolute and is validated before
creation. Canonical path identity and resolved containment reject the exact,
nested, `..`-aliased, or reparse/symlinked forms of every configured managed
root. Ordinary external evidence locations are allowed. Progress is
append-only JSONL under that explicit artifact directory and records
run/row start, already-complete, completion, block, stop, and final telemetry.
It contains no vectors and is never parsed as authoritative state.

The receipt fingerprint is the deterministic SHA-256 of the shared structural
schema descriptor: table identity, ordered column declarations, nullability,
primary-key order, foreign-key actions, required uniqueness, and material CHECK
constraints. DDL whitespace, line breaks, harmless identifier quoting, and
equivalent capitalization are intentionally ignored. The current structural
fingerprint is
`c6048849a4de4f8a4b0141f163634c3ba65441ab56a4b17c36b8a0e1c3e8db4f`.

The run result reports model-load, inference, persistence, and total elapsed
seconds, attempted/completed/already-complete counts, images per second, and an
estimated remaining duration. The model is created lazily only when the first
pending row exists, so a fully completed resume performs zero inference and no
model load.

Disposable regression coverage exercises the real current-location adapter,
the exact receipt schema and fingerprint, the real fixture receipt writer, and
deterministic fake model output. It proves digest/policy/identity/content
drift, path-only moves, receipt-authoritative resume, progress non-authority,
safe artifact aliases, explicit tensor/finite-value validation, bounded
authorization, conservative failure/ambiguity stops, telemetry, legacy
preservation, and no unrelated fixture mutation without downloading model
weights.

The initial production policy is conservative: stop on the first unexpected
input/model/persistence failure. A known ambiguous commit outcome stops the
entire run immediately and must not be retried until receipt state is inspected.
Earlier committed receipts remain durable if a later row fails. Semantic search
is not run for every batch row; the pilot already proved trusted search
consumption.

The prepared first production manifest is a separate authorization artifact:
1,000 missing `ig` records, digest
`1e06e5b9418f678905bab256998834a476618c344360fe731a3d328bd0b9d50c`.
It has not been executed. That planning artifact predates this policy-bound v1
contract; it must not be silently rewritten or applied. A later publication
step must issue an immutable policy-bound manifest while preserving its
candidate facts and recorded digest/evidence.
