# Face Search Review UI

Phase 2 extends the HTML review output with optional generated visual artifacts.

## Added

- anchor thumbnail;
- anchor face crop;
- candidate thumbnail;
- candidate face crop;
- similarity score;
- logical root and relative path;
- identity evidence;
- duplicate evidence;
- same-folder flag;
- model/version fields where available;
- structured errors for missing or broken images.

Generated thumbnails and crops are written under `reports/face_search_review/`. Source images are opened read-only and are not modified.

Review actions remain disabled:

- Confirm same person;
- Probably same person;
- Different person;
- Exclude from identity;
- Find more like this face.

No production identity decisions are written.

Compatible face search can use the same review output through `POST /face-search/compatible/review-html`. It shows visual similarity rankings inside the configured compatibility band only; it does not claim identity and does not persist review decisions.

The review endpoints call the same bounded repository service as JSON and legacy GET face search. Estimate-only and threshold-blocked requests render sizing, blocked reasons, warnings, and suggestions rather than a successful candidate table. They do not generate thumbnails or face crops even when `include_images=true`. A partial bounded execution labels the pool truncation and is not exhaustive.
