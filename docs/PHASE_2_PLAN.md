# Phase 2 Plan

## Goal

Add read-only Phase 2 surfaces without replacing the Phase 1 service:

- provider-neutral local/cloud model adapters;
- relocation-safe contracts and fixture tests;
- bounded production face-search benchmark;
- richer face-search review artifacts;
- broken-file classification;
- central image-loader policy;
- first read-only FiftyOne plugin scaffold.

## In Scope

- Provider registry and routing preview endpoints.
- Environment-variable-only API key discovery.
- Fixture-backed relocation preview and validation contracts.
- Bounded read-only production benchmark/report generation.
- Report-cache thumbnails and face crops for review HTML.
- Read-only file-signature/Pillow classification of decode failures.
- Read-only FiftyOne plugin that calls the local API only.
- Documentation and synthetic fixture tests.

## Out Of Scope

- Production migrations or writes.
- Actual SSD relocation.
- Filesystem copy/move/delete/repair/quarantine.
- EXIF or caption rewrites.
- Universal model inference.
- ANN index creation as an authoritative artifact.
- Cloud image submission without explicit configuration and approval.
- Write-enabled FiftyOne operators.

## Acceptance Notes

Phase 2 should stop after review. Phase 2B or Phase 3 can decide whether to optimize exact search filters, benchmark larger candidate sets, or add a rebuildable ANN cache.
