# Phase 2 Implementation Report

Date: 2026-06-29

## Summary

Phase 2 added provider-neutral adapters, relocation-safe contracts, bounded face-search benchmarking, richer review artifacts, broken-file classification, a central image-loader policy, and a read-only FiftyOne plugin scaffold.

No production writes, migrations, filesystem moves, EXIF writes, caption rewrites, cloud submissions, universal model runs, ANN index creation, or write-enabled FiftyOne actions were performed.

## Validation

- `python -m unittest discover -s tests`: 34 tests passed.
- `python -m compileall src tests tools`: passed.
- `python tools\\benchmark_face_search.py`: wrote `reports/face_search_benchmark`.
- `python tools\\classify_broken_files.py`: wrote `reports/broken_files`.
- FiftyOne Python import check: `LibraryManagerReadOnlyPanel` imported and exposed config name `library_manager_readonly_panel`.
- FastAPI smoke test: `/providers`, `/providers/local_ollama/capabilities`, `/routing/policies`, `/roots/ig/locations`, `/roots/ig/relocation-readiness`, `/routing/preview`, fixture relocation preview, and `/openapi.json` returned 200.

## Production DB/WAL Safety

Pre-report state:

| file | length | last write |
| --- | ---: | --- |
| `library_index.sqlite` | `35073220608` | `2026-06-27 18:40:34` |
| `library_index.sqlite-wal` | `0` | `2026-06-27 18:55:58` |
| `library_index.sqlite-shm` | `32768` | `2026-06-29 01:56:48` |

Post-report/smoke-test state:

| file | length | last write |
| --- | ---: | --- |
| `library_index.sqlite` | `35073220608` | `2026-06-27 18:40:34` |
| `library_index.sqlite-wal` | `0` | `2026-06-27 18:55:58` |
| `library_index.sqlite-shm` | `32768` | `2026-06-29 09:05:18` |

The production database file and WAL size remained unchanged. The SHM timestamp changed during read-only WAL-mode access.

## Findings

- Bounded exact cosine without extra filters scanned 5,000 candidates in about 216-224 ms.
- Filtered search with same-folder and exact-duplicate exclusion took about 16.5-16.7 s for 5,000 candidates because filter evidence currently uses per-candidate DB lookups.
- ANN is not yet justified as the immediate fix; optimize filter retrieval and benchmark larger bounded samples first.
- Shared 740 decode failures: 726 zero-byte, 12 HTML/error-page, 2 tiny invalid files.
- Ten EroMe 2 face-only failures are decoder-specific under current probes and should stay separate from the shared corrupt-download set.

## Provider Status

Providers are disabled unless configured. The local Ollama provider preserves the existing read-only tool contracts. Cloud OpenAI-compatible providers require explicit config and an API key environment variable.

## Relocation Status

Fixture-backed relocation preview preserves stable IDs and relative paths while regenerating absolute paths. Apply and rollback are intentionally not implemented.

## FiftyOne Status

The plugin scaffold is read-only and calls the local API. It does not access SQLite directly.

## Recommended Next Scope

- Review provider and relocation contracts.
- Optimize face-search filter evidence retrieval before deciding ANN.
- Run larger bounded production benchmarks.
- Install/review the read-only FiftyOne plugin in the configured plugin directory.
- Defer ANN until after filter optimization and larger benchmark data.
