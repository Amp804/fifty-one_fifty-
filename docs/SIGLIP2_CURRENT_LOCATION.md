# Whole-Image SigLIP2 Current-Location Integration

Status: this merge completes the independently rereviewed PR B implementation
on the `150d048462e8fb5e3abfea73ee43b1f043ddf94f` baseline. No production model
run, receipt-schema installation, or embedding write has occurred.

## Scope

This is one whole-image model-family adapter. It has no queue, scheduler,
generic model registry, network worker, batch CLI, source-file mutation, or
other model-family integration.

`run_verified_siglip2_whole_image()` accepts a PR-A `ModelInputBinding` and a
`CurrentModelInputAdapter`. It opens the adapter's verified descriptor, decodes
that held stream with Pillow, applies EXIF orientation and RGB conversion, and
passes the detached RGB pixels plus a path-free manifest to the narrow runner
protocol. The runner receives no absolute path and cannot reopen a current
location as authority.

PR A validates the descriptor and authoritative location before inference and
again when its context closes. The integration invokes its final validation
after runner return. Before persistence, the writer opens a fresh PR-A verified
input from the same binding; it validates again inside its transaction and once
more immediately before commit. A path-only move before execution remains valid.
Content replacement, descriptor/path-chain change, database root/relative drift,
or UUID mismatch fails closed and no receipt is committed.

## Model and preprocessing facts

Historical repository evidence proves the whole-image family as:

* model: `google/siglip2-so400m-patch14-384`;
* output dimension: 1152; and
* legacy destination: `image_embeddings`, under `file_id`, `model`, and
  `model_kind=full_image`.

The historical script revision, exact processor constants, normalization, and
legacy float encoding are not proven by the retained repository evidence. A
current invocation therefore requires an immutable model revision in the
lowercase 40-hex-character Hugging Face commit-SHA form and a separate
`processor_config_identity` in the `sha256:<64 lowercase hex>` form. The
library preprocessing policy is exactly
`siglip2_whole_image_pil_exif_transpose_rgb_v1`; it is not a substitute for
the processor/config digest. Normalization is exactly `none_v1` for this
integration. Branches, tags, `main`, `master`, `latest`, `current`, blank
values, and other free-form policy text are rejected. The adapter records
float32 little-endian embedding bytes as `float32_le_v1` and validates exactly
1152 finite values.

## Trusted current receipt

`image_embeddings` has no enforceable primary/unique key or durable asset UUID,
content SHA-256, byte count, revision, preprocessing, job ID, or receipt link.
It cannot transactionally prove a new embedding's exact input. Existing rows
remain legacy evidence and are never changed in this work.

PR B consequently adds only `siglip2_current_embedding_receipts`. One row is
both the current trusted embedding and its content receipt, keyed by:

```text
file_id + model_identity + model_revision + preprocessing_identity + processor_config_identity
```

It records the immutable file UUID, exact source SHA-256 and byte count, model
and preprocessing facts, output encoding/dimension/blob/digest, job ID, and
timestamp. It has a foreign key to `files`. The receipt schema has an exact DDL
fingerprint and rejects partial/incompatible variants. Its installer requires an
explicit target/path match and rejects configured production unless an exact
confirmation is supplied; it is never called implicitly by the writer.

The writer begins an immediate transaction, checks the current file/asset facts,
detects an existing current receipt or historical embedding, inserts one row,
checks its postcondition, performs final PR-A verification, then commits. Any
failure rolls back. A legacy `image_embeddings` result yields
`legacy_existing_requires_policy`; it is not overwritten or silently treated as
current-byte verified. A current receipt with different content yields
`stale_existing_requires_explicit_recompute`.

## Search compatibility

The receipt table is the canonical vector store for new trusted whole-image
SigLIP2 output. Global and setting similarity search can select it by supplying
all five trusted policy selectors (model identity, immutable model revision,
library preprocessing policy, processor/config digest, and normalization policy).
The reader filters the exact 1152-dimensional `float32_le_v1` rows and preserves
file ID, UUID, content digest, and policy metadata in result provenance. A
trusted receipt is authoritative for that exact policy and is never combined
with a legacy row for the same requested result. With no trusted policy
selection, existing search behavior continues to use `file_visual_embeddings`
or legacy `image_embeddings`; those rows remain untouched and are not upgraded.

## Remote boundary

No RunPod networking is included. A future remote worker may receive staged
bytes and the path-free PR-A manifest (`job_id`, file ID, asset UUID, content
SHA-256, byte count, model/revision/preprocess identities). It must not receive
or trust `K:`/`G:` location authority. Returned output must be locally
validated through this contract before the guarded writer is considered.

## Production boundary

The next step after independent review and merge is a separately authorized,
small SigLIP2 production pilot. It must prove only a handful of files through:

```text
file_id -> current verified descriptor -> exact bytes -> SigLIP2
-> validated 1152-float output -> atomic trusted receipt
```

No full-library catch-up is authorized.
