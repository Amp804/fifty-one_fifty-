# Metadata discovery and import foundations

The read-only engine in `src/library_manager/metadata_discovery.py` batches up to 64
images per ExifTool call and reads adjacent XMP sidecars. It retains each ExifTool
field name, decoded raw value, source file and source kind. Filename dates, usernames,
numeric IDs, UUIDs and social profile URLs are **candidates**, never automatic person
links or confirmed posting dates. The observed pattern
`username_<10-digit number>_<long number>_<number>.webp` can yield a username and a
plausible Unix-time candidate; the other numbers remain unidentified without review.

Run the bounded assessment with `python -m tools.assess_metadata_discovery --config
<existing-config> --output <private-report.json> --limit 1000 --exiftool <exiftool>`.
It caps directory entries and balances the observed roots and formats. Supply known
tagged images with repeated `--known-tagged` options when available. The sample is
not statistically random; the full-library time estimate is a linear extrapolation
from its measured extraction rate. Keep the report outside the repository.

Recommended import path: preserve raw observations in a separate, indexed review
store; map candidate fields to proposed aliases, dates and accounts; resolve field
conflicts and dictionary spellings with human review; then apply selected facts
through the organizational write boundary. Registration should be independent of
AI processing. Source images and sidecars must remain untouched during discovery.

Future work, not implemented here:

- User-selected source folders and managed destinations, including optional
  folder-specific processing presets and configurable roots.
- Independent image UUID generation without AI, separate stable person and folder
  UUIDs, and portable `person.json` recovery manifests.
- Individual person statistics and chronological galleries.
- Reviewed identity and alias suggestions, editable filename parsing templates,
  dictionary normalization and reviewed metadata imports.
- Keep-only registration and optional user-selected models and processing.

Current limits: ExifTool must be installed separately; XMP is the supported sidecar
format for extraction; there is no metadata persistence or import API yet. The
extractor does not access social sites or infer demographics or identities.
