# Decode Failure Audit

Generated artifacts:

- `reports/decode_failures/decode_failures.csv`
- `reports/decode_failures/decode_failures_summary.json`
- `reports/decode_failures/decode_failures_report.md`
- `reports/decode_failures/decode_failures.html`

## Production Findings

Production was inspected read-only using SQLite URI `mode=ro` and `PRAGMA query_only=ON`.

| metric | count |
| --- | ---: |
| total face read-error rows | 750 |
| failed all core pipelines | 740 |
| HEIC/HEIF failures | 0 |
| Unicode/special-character paths in failure set | 0 |

By extension:

- `.jpg`: 748
- `.webp`: 2

By root:

- `ig`: 740
- `erome2`: 10

By pipeline:

- face: 750
- SigLIP: 740
- DINO: 740
- pose: 740
- pHash: 740
- dHash: 740

## Interpretation

The repeated approximate 740-file failure set is not HEIC/HEIF. It is an IG-root set of `.jpg` and `.webp` files that failed all inspected decode-based pipelines.

The ten EroMe 2 files are different: they failed face decode but have successful SigLIP, DINO, pose, pHash, and dHash rows. Those should be investigated separately as face-loader-specific issues or stale face statuses.

Many sampled IG failures are tiny or empty files. The audit did not retry model inference or modify files.

## Loader Evidence

Existing loaders differ:

- face queue: OpenCV `np.fromfile` plus `cv2.imdecode`;
- DINO: Pillow `Image.open` and EXIF transpose;
- pHash/dHash: Pillow-style image decode;
- pose: shared pose loader path;
- scan inventory: records dimensions/read errors and skips unsupported HEIC/HEIF with explicit status.

The shared failure across multiple loaders suggests corrupt/truncated/non-image files more strongly than an unsupported HEIC hypothesis.

## Next Read-Only Checks

- Produce thumbnails only for files that decode successfully; keep broken files listed by path/size/error.
- Sample first bytes of failure files read-only to distinguish zero-byte, HTML/error-page, and truncated JPEG cases.
- Decide whether failed IG download artifacts should become future tombstone/do-not-reingest candidates.
