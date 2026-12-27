# Studio isolated organization pilot

Double-click `tools\launch_studio_workspace.bat` in the maintained Windows checkout. Wait for **Studio ready**. The launcher opens the loopback URL and prints it for manual reopening. Keep that window open and press Ctrl+C there to stop. The default port is 8768, with an available local port chosen if busy. Close the running workspace before maintenance. A Windows lock prevents two launchers from changing generations concurrently.

| Mode | Command from checkout | Authority |
| --- | --- | --- |
| Organization | `tools\launch_studio_workspace.bat` | Live catalog read-only, local organization editable |
| Browse | `tools\launch_studio_workspace.bat --read-only` | Live catalog including its existing identity evidence, no editing |
| Synthetic | `tools\launch_people_fixture.bat` | Existing marked fixture and separate edits |

The two live modes require the configured library roots, a readable catalog with a valid installation ID, UUID lookup and retirement tables, and the existing core Python environment on G:. Neither live mode offers file management, catalog migrations or model inference. Use `--check` to test startup without serving.

## Identity and transaction boundaries

The production catalog owns file IDs, asset UUIDs, locations, hashes, embeddings and analysis. The pilot creates an empty, versioned database in `G:\Programs\fifty_one_fifty\organization\studio`. Its active.txt pointer identifies the active generation, workspace and catalog installation. Keep this directory private. The configuration supplies no organizational write path. An invalid pointer, redirected file or different catalog installation blocks activation. Never reset the directory to resolve a mismatch.

Legacy identities, aliases and manual links lack the pilot's verified person UUID mapping. The pilot does not import or merge them. Its local identities reuse Studio's schema and APIs. Person UUIDs are public keys. Integer person IDs are local. Aliases, favorites, pins, user definitions, attribute values and indexed terms, association reviews, image classifications, saved definitions, collections and history stay together. A local files row contains only an asset UUID and a unique verified integer join key for an edited image. Covers use UUIDs directly. No paths, image bytes, hashes or embedding indexes are copied. Future crop coordinates and reviewed dictionary mappings can reference these local keys without modifying the catalog.

Read-only SQLite connections join the stores through temporary views. Positive image filters start with matching local IDs. Profile aliases are batched. Root checks probe configured candidate names without listing all catalog files per thumbnail. Pages retain existing limits and query budgets. The launcher keeps an idle read-only connection to avoid competing WAL recovery at startup. It holds no long-running read transaction.

A writer uses only the local generation with foreign keys and an immediate transaction. A separate query-only connection resolves up to 200 selected UUIDs. There is no cross-file atomic commit. A source change after validation may leave a stale record. Subsequent joins require the same installation, UUID and file ID and exclude missing or retired records. A location change alone leaves the relationship intact. A physically offline drive can prevent previews even when the catalog still marks the file present. Reconnect it and refresh.

Run `tools\launch_studio_workspace.bat --reconcile 0` for the first 100 stored image keys. Increase the offset by 100 per page. The report flags missing UUIDs, conflicts, retirement and unavailable catalog rows. It never deletes or rebinds records. For catalog replacement, stop Studio and retain both databases. A changed installation or remapped IDs require separate reviewed reconciliation. Restart after an upstream replacement. No automatic reconciliation, legacy merge, crop editor or dictionary service is included. Saved definitions with transient image-ID scopes or reference vectors are rejected. Concurrent ordinary profile edits serialize and retain history, but the last submitted value can win. Preview digests and saved-item revisions reject stale changes.

## Independent recovery

From a terminal in the checkout with Studio closed, run the commands below, substituting the printed backup UUID for BACKUP_ID.

```bat
tools\launch_studio_workspace.bat --backup
tools\launch_studio_workspace.bat --verify BACKUP_ID
tools\launch_studio_workspace.bat --restore BACKUP_ID
tools\launch_studio_workspace.bat --check
```

Backup uses SQLite's backup API on the organization file alone. Keep the matching backup-UUID.sqlite and backup-UUID.sha256 together. These local snapshots are unencrypted and share the disk's failure domain. The checksum detects corruption, not malicious replacement of both files. Backup, verification and restoration can run with the catalog offline. They check the digest, application marker, schema, integrity and foreign keys. Restore creates a new generation and atomically switches the pointer after verification. The former generation remains for recovery. If the pointer or database is invalid, recover a verified matching snapshot before resuming. Do not copy live SQLite files by hand or remove journal files. Existing catalog backup requirements are unchanged.

Run `python -B -m unittest tests.test_studio_organization` with the checkout's src on PYTHONPATH and TEMP and TMP set to a private run folder. The tests create disposable synthetic catalogs and workspaces only.
