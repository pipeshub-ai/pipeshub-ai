# GCS against the simulator (`gcs_sim`)

How it runs and the cases shared with the Azure suites: [../object_storage_sim/README.md](../object_storage_sim/README.md).
The connector has no endpoint setting: `STORAGE_EMULATOR_HOST` on `pipeshub-ai` sends every Cloud Storage call of the
stack to the simulator.

IDs are `TC-GCSSIM-<shared id>`. GCS's own cases, and the shared ones that fail today (strict xfail):

| ID | What it guards | Today |
| --- | --- | --- |
| ACC-003 | A bucket not granted has no records; a list-only bucket has records whose content is refused cleanly | pass |
| ACC-004 | A bucket whose grant is taken away loses its records | xfail: kept |
| SYNC-006 | (shared) | xfail: a deleted bucket's records are never removed |
| SYNC-008 | Versioned bucket: new generation, delete, name written again | pass |
| EDGE-002 | Names with percent escapes and dot segments stream | xfail |
| EDGE-003 | Folder markers and empty segments give the folders GCS has | xfail |
| EDGE-009 | (shared) | xfail: reports success |
| EDGE-010 | (shared) | xfail: reports success |
| EDGE-011 | Every access token expires: the connector signs in again | pass |
| EDGE-012 | The API keeps answering while a bucket answers 500 | xfail: the connector service freezes |
