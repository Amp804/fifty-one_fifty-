That should become the immediate priority. The full script/model inventory can wait until we are ready to connect processing workers.

Search through the API already exists. What is missing is a safe way to register newly arrived files without requiring embeddings, scores, crops, or tags first.

The practical workflow should be:

Your downloader or you place files inside a configured intake root.
The API preflights that folder.
It reports new, changed, unchanged, unsupported, duplicate, missing, and conflicting files.
You confirm registration.
SQLite adds the files and an audited ingestion batch.
New files receive pending-processing states.
Basic root/path/folder/batch searches work immediately.
Embedding and scoring workers process the backlog later.

A newly registered file would not appear in face or global similarity results until its embeddings exist. It should still appear in ordinary file inventory, intake-batch, root, path, and processing-status API searches.

I would split this into two short PRs:

PR #16: API startup verification plus read-only ingestion preflight. It inspects existing scan/import code and reports what would be registered, with no database writes.
PR #17: Explicitly enabled, transactional registration endpoint with ingestion batches, idempotency, audit records, duplicate handling, and pending processing flags.

The initial API should register files already present within approved local roots. It should not accept large image uploads, copy media, move files, or expose arbitrary filesystem paths. That keeps it fast and avoids turning the API into a file-transfer service.

Write access should be disabled by default and require an explicit local configuration setting. Search endpoints stay read-only. Registration should be restricted to configured roots, use stable hashes and relative paths, and never run models automatically.

After registration works, we can add workers gradually:

Metadata/EXIF extraction
Exact and perceptual duplicate processing
Face detection and embeddings
Global and regional embeddings
Blur, watermark, NSFW, and quality scoring
Identity and style review queues

So the next step is PR #16 for ingestion preflight and practical API operation. That gets you close to using the system daily without forcing the entire AI pipeline to be finished first.
