# Phase 1 Implementation Report

Date: 2026-06-29

## Summary

Phase 1 now has a Python package under `src/library_manager`, a strict read-only SQLite adapter, a FastAPI/OpenAPI service, deterministic fixture-tested face search over existing InsightFace embeddings, decode-failure reporting, a bounded `big_dataset_good_Copy` inventory, Ollama tool contracts, and synthetic fixture tests.

No production database writes, migrations, image moves, EXIF writes, caption rewrites, model inference, FiftyOne package edits, or legacy move/group script executions were performed.

## Files Created Or Changed

- `pyproject.toml`
- `README.md`
- `config/library_manager.example.json`
- `src/library_manager/**`
- `tools/create_synthetic_fixture.py`
- `tools/generate_decode_failure_report.py`
- `tools/inventory_big_dataset.py`
- `tests/**`
- `tests/fixtures/synthetic_library_fixture.sqlite`
- `reports/decode_failures/**`
- `reports/big_dataset_inventory/**`
- `docs/PHASE_1_IMPLEMENTATION_REPORT.md`
- `docs/FACE_SEARCH_ARCHITECTURE.md`
- `docs/DECODE_FAILURE_AUDIT.md`
- `docs/IMAGE_LOADER_NOTES.md`
- `docs/OLLAMA_TOOL_CONTRACTS.md`
- `docs/IG_FOLDER_PROFILE_EXPORT.md`
- `docs/TOMBSTONE_DESIGN.md`
- `docs/BIG_DATASET_INVENTORY.md`
- `docs/API_CONTRACT_DRAFT.md`

## Commands Executed

```powershell
rg --files
git status --short
Get-ChildItem -Path docs -Filter *.md
Get-Content C:\Users\ajone\Downloads\Codex_Phase_1_ReadOnly_Service_Face_Search_Prompt.md
python tools\create_synthetic_fixture.py
$env:PYTHONPATH='G:\Programs\library_manager\src'; python -m unittest discover -s tests
$env:PYTHONPATH='G:\Programs\library_manager\src'; python tools\generate_decode_failure_report.py
$env:PYTHONPATH='G:\Programs\library_manager\src'; python tools\inventory_big_dataset.py --max-files 20000 --max-overlap-checks 50
```

Additional bounded schema/API probes were run through Python with SQLite URI `mode=ro` and `PRAGMA query_only=ON`. The initial Unix-style heredoc dependency probe failed in PowerShell and was rerun as a PowerShell here-string. The first unbounded big-dataset inventory timed out and was replaced with the bounded command above.

## Validation

- `python -m unittest discover -s tests`: 23 tests passed.
- FastAPI `GET /openapi.json`: 200.
- Production read endpoint smoke test: `/health`, `/schema/summary`, `/models/inventory`, `/roots`, `/files?limit=2`, `/processing/gaps?limit=5`, `/datasets` returned 200/OK.
- Fixture face-search endpoint smoke test: `POST /face-search/similar?profile=fixture`, `POST /face-search/similar/review-html?profile=fixture`, and `GET /faces/101/neighbors?profile=fixture&top_k=3` returned 200.

## Production DB Safety

Immediate pre-report state:

| file | length | last write |
| --- | ---: | --- |
| `library_index.sqlite` | `35073220608` | `2026-06-27 18:40:34` |
| `library_index.sqlite-wal` | `0` | `2026-06-27 18:55:58` |
| `library_index.sqlite-shm` | `32768` | `2026-06-29 01:47:55` |

Post-report state:

| file | length | last write |
| --- | ---: | --- |
| `library_index.sqlite` | `35073220608` | `2026-06-27 18:40:34` |
| `library_index.sqlite-wal` | `0` | `2026-06-27 18:55:58` |
| `library_index.sqlite-shm` | `32768` | `2026-06-29 01:56:48` |

The SQLite database file and WAL size remained unchanged. The existing SHM timestamp changed during read-only WAL-mode access; no WAL growth was observed.

## Implemented Endpoints

- `GET /health`
- `GET /environment`
- `GET /schema/summary`
- `GET /schema/objects/{name}`
- `GET /schema/columns`
- `GET /models/inventory`
- `GET /roots`
- `GET /roots/{root_id}`
- `GET /files`
- `GET /files/{file_id}`
- `GET /files/{file_id}/faces`
- `GET /processing/gaps`
- `GET /processing/decode-failures`
- `GET /processing/decode-failures/summary`
- `GET /people`
- `GET /people/{person_id}`
- `GET /people/{person_id}/candidates`
- `GET /duplicates/exact-families`
- `GET /duplicates/perceptual-candidates`
- `GET /datasets`
- `POST /face-search/similar`
- `POST /face-search/similar/review-html`
- `GET /faces/{face_id}/neighbors`

## Key Findings

- Production `face_embeddings` stores one primary face per file, keyed by `file_id`, with `buffalo_l` float32 BLOBs, 512 dimensions, bbox JSON, quality metrics, `status`, and `error`.
- Production has no ANN index table/cache discovered for face search. Phase 1 uses exact cosine similarity and keeps ANN as a future rebuildable cache.
- The repeated decode-failure set is 740 files, not HEIC/HEIF. It is 738 `.jpg` and 2 `.webp` files under `ig`, failing face, SigLIP, DINO, pose, pHash, and dHash.
- Ten additional `.jpg` files under `erome2` failed face decode but succeeded other core pipelines.
- `big_dataset_good_Copy` bounded sample hit the 20,000-file cap: 10,000 image files, 10,000 `.txt` caption sidecars, no missing `.txt` captions in that sample, and 0 filename+size production matches in a 50-image overlap sample.

## Existing Scripts Discovered

- `G:\Programs\scripts\group by size\group_by_size.py` moves files when `MOVE_FILES=True`; actual thresholds are large `>= 1.0 MP`, medium `>= 0.5 MP`, small `< 0.5 MP`. Its `instructions.txt` is stale and describes different thresholds.
- `G:\Programs\scripts\move and rename\move_images_to_input.py` moves images from input subfolders to output, prefixes folder names into filenames, appends collision suffixes, logs activity, and removes empty directories.
- `G:\Programs\scripts\library_index\scan_library_incremental.py` is the production inventory foundation and writes `roots`, `files`, `aliases`, `tombstones`, and `scan_runs`.
- `run_face_queue.py` uses InsightFace `buffalo_l`, OpenCV `np.fromfile` plus `cv2.imdecode`, and a deterministic primary-face score.
- `build_dinov3_visual_embeddings.py` uses Pillow/EXIF transpose and currently supports common raster formats but not HEIC unless dependencies change.

## Assumptions

- SQLite remains authoritative; FiftyOne and HTML reports are review surfaces only.
- A path is operational evidence, not identity.
- `face_embeddings.file_id` is treated as `face_id` only for the current production single-primary-face model.
- Current `image_tags` rows are provisional evidence unless `is_manual=1`.
- The app package targets Python 3.11 compatibility; local validation used the available app Python.

## Risks

- Exact production face search over roughly 593k face vectors is O(N). It is deterministic and memory-bounded now, but still potentially slow.
- The big-dataset inventory is explicitly bounded and not a full count.
- The SHM sidecar timestamp can change during read-only WAL-mode access even when the DB and WAL do not change.
- Existing move/group scripts are destructive if executed; they must remain read-only references until wrapped in dry-run-first contracts.

## Recommended Next Scope

- Review and approve the read-only API contracts.
- Create a dedicated Python 3.11 app venv outside the FiftyOne venv.
- Start the FastAPI service locally and test read-only FiftyOne consumption.
- Add a bounded production face-search benchmark and decide whether Phase 2 needs FAISS/HNSWlib.
- Extend report generation with optional thumbnails/crops using read-only source files.
- Keep all write operations out of scope until dry-run, confirmation, audit, and undo contracts are approved.
