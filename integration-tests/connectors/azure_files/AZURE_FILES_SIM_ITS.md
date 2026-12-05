# Azure Files against the simulator (`azure_files_sim`)

How it runs and the cases shared with the GCS and Azure Blob suites:
[../object_storage_sim/README.md](../object_storage_sim/README.md). The connector refuses a file endpoint that is not
https at a public address, so the compose override adds a TLS front on a local network whose addresses count as public.

IDs are `TC-AZFILESSIM-<shared id>`. Azure Files' own cases, and the shared ones that fail today (strict xfail):

| ID | What it guards | Today |
| --- | --- | --- |
| ACC-003 | A read-and-list SAS syncs and streams; a list-only SAS is refused when pasted and removes nothing | pass |
| SYNC-004 | A real directory rename keeps the files' records | pass |
| SYNC-008 | Empty directories are records; a deleted one goes | pass |
| EDGE-002 | A name ending in a dot streams | xfail |
