# Model processing configuration

The model_processing_config.v1 recipe records the model family, immutable commit or content identifier, weights SHA-256, processor and configuration file hashes, preprocessing and orientation, feature extraction, normalization, input and inference precision, output encoding and dimension, and dependency versions. Its fingerprint is SHA-256 of sorted, compact ASCII JSON, with dependency and processor pairs ordered by name. Paths and cache locations are outside the fingerprint.

## SigLIP2 whole image

The reviewed recipe is config/siglip2_whole_image_l2_v1.json. It pins SO400M/14-384 at e8e487298228002f3d8a82e0cd5c8ea9c567f57f with the existing EXIF-transpose/RGB, FP16 CUDA and image-only pooler path. Before model load, the configured runner checks local cached weights, processor files and installed dependency versions. Exact completed receipts require no model load.

| Policy | Output and identity |
| --- | --- |
| none_v1 | Original raw pooler values in little-endian float32. Existing manifests and receipts retain their meaning. |
| l2_float64_to_float32_v1 | L2-normalize the raw pooler vector in float64 and store exactly 1,152 little-endian float32 values. The stored norm must be within 1e-6 of one. Zero and non-finite vectors are rejected. |

The normalized receipt's existing preprocessing_identity key combines the input-preprocessing identifier with :recipe_sha256: and the complete recipe fingerprint. The real preprocessor byte digest remains in processor_config_identity. This separates the normalized, raw and differing recipe keys without a schema migration. Reuse requires the exact recipe, UUID and current input bytes, with matching output checksum and a valid unit norm.

For a bounded normalized manifest, construct the policy using ModelProcessingConfig.from_dict on the pinned JSON and SigLIP2WholeImagePolicy.normalized(config). Serialize with dataclasses.asdict in the manifest's policy field before computing manifest_sha256. All existing preview, scope, digest and authorization gates still apply.

The standardized executor reports legacy_existing_requires_policy before inference for covered files without an exact standardized receipt. It preserves existing vectors. Raw receipts without a complete recipe fingerprint also cannot be promoted automatically to standardized receipts. Changes to the recipe require a new manifest and distinct receipts.

## Search and reference tests

Trusted similarity selects the exact model, revision, preprocessing/recipe identifier, processor digest and normalization policy. Cosine normalizes vectors in memory, and standardized receipt selection rejects non-unit outputs. Historical whole-image SigLIP2 is selected explicitly with legacy_siglip2=true. It uses cosine, accepts the archived siglip model kind, and labels results legacy_unverified without imputing a revision. This option cannot be combined with trusted selection. Historical vectors are never substituted for missing trusted receipts or silently blended into their candidate pool.

Historical compatibility is cohort-specific. Qualify any cross-pool bridge in a separately reviewed cohort with known inputs and provenance. A successful reference does not implicitly qualify all historical vectors.

Disposable tests cover the [3, 4] to [0.6, 0.8] normalization reference, raw and normalized coexistence, legacy preservation, changed recipe/input, corrupted receipts, reuse, and cosine ranking through separate search selectors. The opt-in test_siglip2_processing_reference uses a generated JPEG and the previously measured RTX 3090 output digest. It tests the whole pinned offline runner, normalization, storage and reuse without production media. Set RUN_SIGLIP2_GPU_REFERENCE=1, HF_HUB_OFFLINE=1 and TRANSFORMERS_OFFLINE=1 in the pinned local model environment. A different hardware/runtime combination needs its own numerical qualification. For future changes, record authorized fixture input digests, pinned recipes, score and rank thresholds, and device/driver evidence.

## Next services

| Service | Adoption plan |
| --- | --- |
| DINOv3 | Pin the audited ViT-L/16 revision, safetensors and 224-square processor. Keep full-image and primary face crop recipes separate. Record orientation/crop, BF16 input and inference, pooler output and L2-normalized 1,024-float storage. Require a current-location adapter and golden-vector evidence before guarded writes. |
| InsightFace Buffalo-L | Use a content-addressed bundle manifest for all ONNX graphs. Identify BGR decoder/orientation, detection size, landmarks, primary selection, ONNX provider settings, raw 512-float output and separate centroid policy. Qualify detection and comparison with fixed fixtures. |
| RTMW | Pin both RTMW and detector component hashes. Record orientation, upright BGR, affine crop at 288×384, pixel constants, SimCC decoding, raw confidence and visibility, provider precision and 133-keypoint output layout. Retain historical results under their current scheduling policy. |
| YOLO | Pin checkpoint bytes, Ultralytics/Torch and device precision, size/letterbox, thresholds, NMS and coordinate remapping. Give detector boxes and standalone pose distinct recipes. |

These are adoption specifications. No production inference, schema migration or legacy provenance backfill is part of this change.
