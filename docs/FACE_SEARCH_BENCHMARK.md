# Face Search Benchmark

Generated artifacts:

- `reports/face_search_benchmark/face_search_benchmark.json`
- `reports/face_search_benchmark/face_search_benchmark.md`

## Command

```powershell
$env:PYTHONPATH='G:\Programs\library_manager\src'; python tools\benchmark_face_search.py
```

## Results

The benchmark uses two IG anchors and bounds each case to 5,000 candidate rows.

The benchmark harness remains separately bounded by `max_candidates`. Public/direct face-search execution now independently enforces count-only preflight, a default 50,000-candidate threshold, and a 10,000-candidate hard cap; the benchmark is not the service safety boundary.

| case | scanned | elapsed |
| --- | ---: | ---: |
| top 10, no extra filters, pre-optimization | 5,000 | about 216-224 ms |
| same-folder + exact-duplicate filters, pre-optimization | 5,000 | about 16.5-16.7 s |

The slow filtered baseline was dominated by per-candidate duplicate-family lookups, not cosine math.

## 2026-06-30 Filter Evidence Optimization

Exact search now prefetches duplicate-family and identity evidence for candidate batches and hydrates response evidence only for the final top-K results. It keeps exact cosine scoring, deterministic ordering, filter semantics, and read-only SQLite access unchanged. No ANN index is built.

Measured after the optimization on the same 5,000-candidate bounded benchmark:

| case | anchor | scanned | elapsed ms | DB read ms | filter evidence ms | filter decision ms | decode ms | similarity ms | evidence queries |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| no extra filters | 3 | 5,000 | 307.13 | 97.45 | 0.05 | 1.73 | 65.88 | 60.92 | 0 |
| same-folder + exact-duplicate filters | 3 | 5,000 | 416.70 | 103.14 | 71.36 | 8.89 | 66.06 | 59.51 | 9 |
| no extra filters | 4 | 5,000 | 300.34 | 94.69 | 0.03 | 1.74 | 66.16 | 60.23 | 0 |
| same-folder + exact-duplicate filters | 4 | 5,000 | 387.79 | 97.11 | 54.19 | 7.89 | 62.80 | 58.14 | 9 |

The filtered cases improved from about 16.5-16.7 seconds to under 0.5 seconds, clearing the 5x target and the 3-second target. The unfiltered cases measured about 300-307 ms in this run, still within the allowed regression budget and close to the earlier 216-224 ms baseline.

Remaining bottlenecks are the exact O(N) embedding scan, Python vector decode, and cosine computation. The optimized filter path no longer performs one duplicate-family lookup per candidate.

## Recommendation

Keep exact search as the authoritative baseline. Before adding ANN, optimize filter evidence retrieval and benchmark larger bounded samples. Add FAISS/HNSW only as a rebuildable, model/dimension/normalization-specific cache if larger production benchmarks justify it.

ANN must be keyed by stable file/face IDs, never absolute paths, and must remain disposable.
