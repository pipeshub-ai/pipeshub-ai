# Azure Blob against the simulator (`azure_blob_sim`)

How it runs and the cases shared with the GCS and Azure Files suites:
[../object_storage_sim/README.md](../object_storage_sim/README.md). The connector reaches the simulator through
`BlobEndpoint` in its connection string.

IDs are `TC-AZBLOBSIM-<shared id>`. Blob's own cases, and the shared ones that fail today (strict xfail):

| ID | What it guards | Today |
| --- | --- | --- |
| ACC-003 | A read-and-list SAS syncs and streams; switched to a list-only SAS, records stay and content is refused | pass |
| SYNC-008 | A metadata change and an archive tier keep the same records | pass |
| EDGE-003 | Folder markers and empty segments give the folders Blob has | xfail: `a//b` makes a second folder record |

Names with `.`/`..` segments are not tested: the SDK's own upload resolves them away, so the test cannot make them.
