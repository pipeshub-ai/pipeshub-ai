# Google Drive (Workspace) connector against the Google Workspace simulator: integration tests

The `google_drive_workspace_sim` suite (`google_drive_workspace_sim_*_test.py`, marker `google_drive_workspace_sim`)
runs the real PipesHub stack against the connectors-simulator's Google Workspace simulator (`connsim serve google`),
so it can build what a shared Google account cannot: two verified domains, nested groups, shared drives restricted
to members or to the domain, user, group, domain and "anyone" shares (discoverable or by link only), limited-access
folders, suspended people, outside owners, and faults. The live `google_drive_workspace` suites keep running against
a real Google Workspace.

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes. Then:

```bash
cd deployment/docker-compose
integration/google-sim/make-certs.sh "$PWD/google-sim-tls"
export GOOGLE_SIM_TLS_DIR=$PWD/google-sim-tls
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.google-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/google_drive_workspace_sim.env; set +a
pytest -m google_drive_workspace_sim -v
```

The `google-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository). The connector calls Google's fixed host names over HTTPS; `google-tls` answers them under those names
with a certificate from a CA made for the run, which the PipesHub container trusts. Every call to those hosts from
the stack then reaches the simulator, so suites that need the real Google (`google_drive_individual`, `gcs`) cannot
share the stack. The tests drive the simulator's control API on `127.0.0.1:8123`.

On a stack that already has accounts (a shared dev stack), the suite never gives an existing account a new password:
it logs in with `GOOGLE_SIM_EXISTING_PASSWORD` / `GOOGLE_SIM_EXISTING_PASSWORD_2` and skips anyone it cannot log in
as. New accounts are made only on reserved `example` domains.

## How a test decides

`drive_sim_world.py`: each test resets the simulator, creates a connector (the simulator's administrator as the
admin, a service account key made for the run), syncs, changes the account through the simulator's
`/_sim/google/clock/advance`, syncs again, and compares at least 15 probed people (PipesHub accounts with the
addresses of simulated people) with the oracle. Per person, the records the knowledge hub lists and the records
they open must be exactly the oracle's:

* the oracle is `/_sim/google/access` (Google's documented sharing rules, `access.py` in the simulator);
* minus the trash: the connector drops trashed items by design (Drive still lets their readers open them);
* the connector's creator sees what the account it authenticates as (the Workspace administrator) sees;
* within the connector's reach: it reads Drive as the people who have a PipesHub account, so it only ever sees what
  they list (`/_sim/google/listable`). An item owned by someone without an account and reachable only through a
  domain or "anyone" share is not in reach.

LEAK, DENIED, MISSING, STALE, DUPLICATE and UNSETTLED (see the module docstring) fail the test, except the
differences a known bug causes, which the test names (`allow=`) and a strict xfail case pins.

## Cases

| Id | Guards | File |
| --- | --- | --- |
| TC-GDSIM-ACC-001 | First sync: every probed person (sync account, members, group-only, domain and "anyone" audiences, the second domain, the pinned people of a shared stack, a suspended person, an outside collaborator, the org admin in no Google account) sees exactly their items | `_access_test.py` |
| TC-GDSIM-ACC-002 | A discoverable domain or "anyone" share on an item that no synced person may share (so no one may read its permissions) reaches its audience. **Known bug, strict xfail** | `_access_test.py` |
| TC-GDSIM-ACC-003 | A suspended person sees nothing; an outside collaborator only what was shared with them | `_access_test.py` |
| TC-GDSIM-SYNC-001 | Rename keeps the record, edit, move inside My Drive, trash, restore, permanent delete | `_sync_test.py` |
| TC-GDSIM-SYNC-002 | Grant and revoke for a person, a group, the domain, "anyone"; link share made discoverable and back; limited access on and off | `_sync_test.py` |
| TC-GDSIM-SYNC-003 | Group and shared-drive membership changes, a suspended person, an ownership transfer | `_sync_test.py` |
| TC-GDSIM-SYNC-004 | Folders moved between My Drive and shared drives with their subtrees | `_sync_test.py` |
| TC-GDSIM-SYNC-005 | Full resync: same record ids, a new item picked up, permanently deleted items gone | `_sync_test.py` |
| TC-GDSIM-FLT-001 | `file_extensions`: only the chosen types; switching the filter removes and adds | `_filter_test.py` |
| TC-GDSIM-FLT-002 | `drive_ids`: one shared drive, then another | `_filter_test.py` |
| TC-GDSIM-FLT-003 | `folder_ids`: one folder's subtree | `_filter_test.py` |
| TC-GDSIM-FLT-004 | `modified` after, then `created` before a date (folders always pass, by design) | `_filter_test.py` |
| TC-GDSIM-FLT-005 | `drive_ids` also keeps out items of excluded drives that are shared directly with a synced non-member. **Known bug, strict xfail** | `_filter_test.py` |
| TC-GDSIM-IDX-001 | Manual indexing: records synced but `AUTO_INDEX_OFF` until indexed on demand, one at a time | `_filter_test.py` |
| TC-GDSIM-FAIL-001..005 | 429 on listings, 503 on permissions, repeated and short pages, token endpoint errors, a failing change feed | `_failure_test.py` |

## Not covered here

The individual (OAuth) Drive connector, Google-native exports and the content of downloads (indexing needs an
LLM), the shared-with-me and shared-by-me indexing switches, webhooks, and Drive's 10 MB export fallback (the
simulator's export links are not on Google hosts). The simulator's own harness (`harness/permissions/google_run.py`)
runs the connector in-process at larger scales.
