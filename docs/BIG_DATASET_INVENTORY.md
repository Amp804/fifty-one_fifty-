# big_dataset_good_Copy Inventory

Generated artifacts:

- `reports/big_dataset_inventory/big_dataset_inventory.json`
- `reports/big_dataset_inventory/big_dataset_inventory.md`

## Bounded Phase 1 Sample

Command:

```powershell
$env:PYTHONPATH='G:\Programs\library_manager\src'; python tools\inventory_big_dataset.py --max-files 20000 --max-overlap-checks 50
```

Results:

| metric | value |
| --- | ---: |
| root exists | true |
| total files scanned | 20,000 |
| image files | 10,000 |
| caption/sidecar files | 10,000 |
| images missing `.txt` caption | 0 |
| filename+size overlap checks | 50 |
| filename+size production matches | 0 |
| scan limit reached | true |

Extensions in sample:

- `.txt`: 10,000
- `.jpeg`: 6,960
- `.png`: 3,007
- `.jpg`: 33

## Interpretation

The bounded sample looks like paired image/text caption data. No `.txt` caption gaps appeared in the sample. No old GPT-prefix examples were detected by the simple `GPT:`, `ChatGPT`, or `Caption:` heuristic in the first collected examples.

The overlap check is intentionally weak and bounded: filename plus byte size for 50 images. It is useful as a signal only, not duplicate authority.

## Future Intake Plan

- Run a full read-only inventory with progress/resume support.
- Parse caption formats and classify old/new caption styles.
- Compare exact hashes against production only after deciding whether this root should be registered.
- Add embeddings incrementally only after approval; do not run a universal embedding job by default.
- Export machine-readable manifests, but keep SQLite authoritative.
