# Face Search Benchmark

Generated artifacts:

- `reports/face_search_benchmark/face_search_benchmark.json`
- `reports/face_search_benchmark/face_search_benchmark.md`

## Command

```powershell
$env:PYTHONPATH='G:\Programs\library_manager\src'; python tools\benchmark_face_search.py
```

## Results

The benchmark used two IG anchors and bounded each case to 5,000 candidate rows.

| case | scanned | elapsed |
| --- | ---: | ---: |
| top 10, no extra filters | 5,000 | about 216-224 ms |
| same-folder + exact-duplicate filters | 5,000 | about 16.5-16.7 s |

The slow filtered case is dominated by per-candidate duplicate-family lookups, not cosine math.

## Recommendation

Keep exact search as the authoritative baseline. Before adding ANN, optimize filter evidence retrieval and benchmark larger bounded samples. Add FAISS/HNSW only as a rebuildable, model/dimension/normalization-specific cache if larger production benchmarks justify it.

ANN must be keyed by stable file/face IDs, never absolute paths, and must remain disposable.
