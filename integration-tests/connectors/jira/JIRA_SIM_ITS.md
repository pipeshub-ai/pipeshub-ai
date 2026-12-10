# Jira Cloud connector against the Jira simulator: integration tests

The `jira_sim` suite (`jira_sim_*_test.py`, marker `jira_sim`) runs the real PipesHub stack against the
connectors-simulator's Jira Cloud simulator (the `jira-sim` service of the `atlassian-sim` profile) and asks one
question many times: does every person list exactly the issues Jira shows them? The other Jira suites
(`jira_integration_test.py`, `jira_regression_test.py`, `jira_scenario_matrix_test.py`) check the graph, the
content and the connector's own behaviour as the connector's account; this one checks people.

## Running it

Set up the integration suite as [integration-tests/README.md](../../README.md) describes. The simulator needs
its image and dataset pack first: check out `pipeshub-ai/connectors-simulator` at the ref `CONNSIM_JIRA_REF` pins in
`.github/workflows/integration-tests.yml`, build it (`docker build -t pipeshub/connectors-simulator:it .`), and unpack the
dataset pack the workflow's "Use the connector simulators" step downloads into a directory named by
`CONNSIM_PACK_DIR`. Then start the stack with the `atlassian-sim` profile and run:

```bash
cd integration-tests
set -a; . connectors/atlassian_sim.env; set +a
pytest -m jira_sim -v
```

`JIRA_SIM_URL` is the simulator's published port (its control API, `/_sim/jira/...`, and Jira's REST API);
the connector reaches it as `JIRA_CONNECTOR_BASE_URL`. The suite needs a simulator with `/_sim/jira/access`
(`ids=true`), `/_sim/jira/profiles` and `/_sim/users?detail=true`; TC-JSIM-ACC-004 and ACC-005 also need
`/_sim/jira/mutate` and skip without it. Optional settings: `JIRA_SIM_PEOPLE` (simulated people probed, default
16), `JIRA_SIM_SYNC_TIMEOUT_SEC`, `JIRA_SIM_SETTLE_TIMEOUT_SEC`, `JIRA_SIM_KEEP_CONNECTOR=1`.

## How a test decides

`jira_sim_world.py`. The oracle is `/_sim/jira/access?email=..&ids=true`: the issue ids Jira shows that person
(`jira_ids`, Jira's own rule: permission schemes, project roles, groups, product access, issue security levels,
inactive and unlicensed accounts), less the ones the connector's account cannot read (`not_syncable_ids`), within
the projects and dates the sync filters admit. The oracle counts issues only; attachments are checked against
their issue: a person lists an attachment exactly when they list its issue.

The people: one per access path the simulator names (`/_sim/jira/profiles`: project lead, role member, security
level member, reporter, unlicensed, inactive), two inactive and two unlicensed people, the licensed people with
the most and the fewest issues, the connector's own Jira account, a PipesHub user who is not on the site, and the
creator, who reaches what the connector's account reaches. Only reserved example domains get accounts.

Each person lists the connector's records in the Knowledge Hub and opens a few listed and unlisted ones. LEAK,
DENIED, MISSING, STALE, DUPLICATE, OPEN (opening disagrees with listing) and UNSETTLED (neither 200 nor a refusal)
fail the test, after a settle window.

## Cases

| ID | File | What it guards |
| --- | --- | --- |
| TC-JSIM-ACC-001 | `jira_sim_access_test.py` | First sync of the smallest project of every access pattern plus the smallest one with security levels: parity for at least 15 people |
| TC-JSIM-RES-001 | `jira_sim_access_test.py` | A full resync keeps every record id and the same parity |
| TC-JSIM-INC-001 | `jira_sim_incremental_test.py` | A new issue with an attachment |
| TC-JSIM-INC-002 | `jira_sim_incremental_test.py` | Summary and description edited: same record, renamed |
| TC-JSIM-INC-003 | `jira_sim_incremental_test.py` | Comment added, attachment removed, another added |
| TC-JSIM-INC-004 | `jira_sim_incremental_test.py` | An issue moved to a project with other readers |
| TC-JSIM-INC-005 | `jira_sim_incremental_test.py` | An issue given each security level in turn, then cleared |
| TC-JSIM-INC-006 | `jira_sim_incremental_test.py` | An issue deleted, with its attachment |
| TC-JSIM-ACC-002 | `jira_sim_incremental_test.py` | Group membership granted, then revoked |
| TC-JSIM-ACC-003 | `jira_sim_incremental_test.py` | Project role granted, then revoked |
| TC-JSIM-ACC-004 | `jira_sim_incremental_test.py` | Security level membership granted, then revoked (no issue changes) |
| TC-JSIM-ACC-005 | `jira_sim_incremental_test.py` | A person deactivated in Jira, then reactivated |
| TC-JSIM-EDGE-001 | `jira_sim_incremental_test.py` | 429s and 503s during a sync |
| TC-JSIM-FIL-001 | `jira_sim_filter_test.py` | Project keys: one, two, then only the second |
| TC-JSIM-FIL-002 | `jira_sim_filter_test.py` | Created date after, then before, a cut (xfail, see below) |
| TC-JSIM-FIL-003 | `jira_sim_filter_test.py` | Modified date after a cut (xfail, see below) |
| TC-JSIM-IDX-001 | `jira_sim_filter_test.py` | Issue indexing off: issues synced, not indexed |

## Known bugs

- TC-JSIM-FIL-002 and TC-JSIM-FIL-003 xfail (and fail once fixed): when a date filter keeps an issue but leaves
  out its parent in the same project, the full sync that applies the filter unlinks the stored parent, and the
  kept issue, which inherits only from that parent, is served to nobody, with its sub-tasks and attachments.
  Only a placeholder parent is noted as seen by a full sync
  (`backend/python/app/connectors/core/base/data_processor/data_source_entities_processor.py:1347`).

## Not covered here

Restricted comments and the files shown only in them, comment pages, inline images, the changelog window, moves
out of the selection, renamed and trashed projects (`jira_regression_test.py`); manual indexing
(`TC-JIRA-IDX-001`); placeholders of parents outside the scope (`TC-JIRA-PH-001`). Anonymous access (`anyone`
with the site open to signed-out visitors) is not probed: no PipesHub user is signed out. An issue the
connector never saw being picked up by a full resync is not built: every change the simulator can make moves
the issue's `updated` or is an access change, which the access tests cover.
