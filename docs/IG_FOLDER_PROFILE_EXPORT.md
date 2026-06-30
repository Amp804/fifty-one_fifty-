# IG Folder Profile Export

The IG folder profile is a derived cache/report, not an authoritative record.

Implemented fixture-tested function:

```text
library_manager.profiles.ig_folder.build_ig_folder_profile(db, folder, root_name="ig")
```

The output includes:

- generation timestamp;
- `authoritative: false`;
- root and folder;
- candidate primary person from current identity evidence;
- aliases;
- file counts;
- face/read-error counts;
- IG timestamp range;
- provisional tag summary;
- notes explaining that folder evidence is not confirmation.

## Future Fields

Future profile exports may include:

- confirmed/suggested/excluded/context identity counts;
- DINO/SigLIP coverage;
- decode failures;
- original metadata summary;
- duplicate summary;
- source events;
- database/source high-water mark.

## Rules

- Do not write profile JSON into every IG folder in Phase 1.
- Do not make profile JSON authoritative.
- Do not treat a dominant IG folder as confirmed identity.
- Preserve manual exclusions as stronger than future folder/model suggestions.
- Generate profile/report paths from logical roots and relative paths so a future SSD relocation can regenerate derived exports without changing identities or history.
