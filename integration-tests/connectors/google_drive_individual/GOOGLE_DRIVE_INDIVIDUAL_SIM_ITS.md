# Google Drive (personal) connector against the Google Workspace simulator (`google_drive_individual_sim`)

`google_drive_individual_sim_test.py`. The live `google_drive_individual` suite keeps running against real Google
(it needs `GOOGLE_DRIVE_*` secrets); this one needs none and runs on the same stack as
`google_drive_workspace_sim` (`docker-compose.integration.google-sim.yml`, see
[the Workspace suite's guide](../google_drive_workspace/GOOGLE_DRIVE_WORKSPACE_SIM_ITS.md)).

```bash
cd integration-tests && set -a && . connectors/google_drive_workspace_sim.env && set +a && \
  pytest -m google_drive_individual_sim -v
```

The connected account is the active simulated person who lists the most. Sixteen people are probed: the account's
person and the org admin who connected it must list and open exactly what the account lists in Drive outside the
trash; the other fourteen nothing. Two things are not items of Drive for this purpose: a shortcut (the connector
stores its target instead) and a placeholder for a parent the account cannot see (TC-GDISIM-ACC-002).

| Id | Guards |
| --- | --- |
| TC-GDISIM-ACC-001 | First sync: own, shared-with-me and shared-drive items; not trashed items, not others' private files |
| TC-GDISIM-ACC-002 | A placeholder parent is listed and opened by nobody and does not carry the folder's name |
| TC-GDISIM-SYNC-001 | Add (unicode name), rename, move, edit, trash, delete, share, unshare, then restore from the trash |
| TC-GDISIM-SYNC-002 | Full resync: same record ids, new item picked up, deleted item gone |
| TC-GDISIM-FLT-001 | `folder_ids` set on a synced connector: only the subtree is listed or opened |
| TC-GDISIM-FLT-002 | `file_extensions`, then switched to another extension |
| TC-GDISIM-FLT-003 | `modified` after, `created` after |
| TC-GDISIM-FLT-004 | Excluded records leave the graph even when they are most of it. **Known limit, strict xfail** |
| TC-GDISIM-IDX-001 | Manual indexing, then on demand |
| TC-GDISIM-IDX-002 | "Index shared items" off |
| TC-GDISIM-EDGE-001 | 429, 503 and short pages |
| TC-GDISIM-EDGE-002 | The change feed answering 503: picked up by the next run |
| TC-GDISIM-EDGE-003 | Access removed in Google: the run fails, nothing is removed |

Not covered: file content and Google-native exports (indexing needs an LLM), webhooks.
