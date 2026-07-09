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
