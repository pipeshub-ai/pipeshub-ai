# Jira Data Center connector against the Jira Data Center simulator: integration tests

The `jira_dc_sim` suite (`jira_dc_sim_*_test.py`, marker `jira_dc_sim`) runs the real PipesHub stack against the
connectors-simulator's Jira Data Center simulator (`connsim serve jiradc`) and asks one question many times: does
every person list exactly the issues and attachments Data Center lets them browse? It lives in its own folder, not
beside the Jira Cloud suites in `connectors/jira/`: those test another connector type against another simulator.

## Running it

Set up the integration suite as [integration-tests/README.md](../../README.md) describes, then:

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml \
  -f integration/docker-compose.integration.jiradc-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/jira_dc_sim.env; set +a
pytest -m jira_dc_sim -v
```

The `jiradc-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at a commit with `connsim/sources/jiradc` and its `context_path` and `search_max_results` switches). It
generates its site from the seed in the compose file: eleven projects, one per permission-scheme pattern (application
role with and without a key, anyone, a group, project roles, the project lead, reporter and assignee, named users, a
mix, the connector's account only) and one archived, issue security levels, nested directory groups, deactivated and
unlicensed accounts, archived issues, comments and attachments. The suite picks projects and people from what the site
holds, so another seed works too.

Settings: `JIRA_DC_SIM_URL` (the control API and Data Center's REST API, as the test process reaches them),
`JIRA_DC_SIM_CONNECTOR_URL` (as the connector reaches them), `JIRA_DC_SIM_TOKEN` (the sync account's personal access
token), `JIRA_DC_SIM_PEOPLE` (simulated people probed, default 16), `JIRA_DC_SIM_SYNC_TIMEOUT_SEC`,
`JIRA_DC_SIM_SETTLE_TIMEOUT_SEC`, `JIRA_DC_SIM_KEEP_CONNECTOR=1` (keep the connector for inspection),
`JIRA_DC_SIM_DUMP_DIR` (write every difference of a failed check there as JSON). `JIRA_DC_SIM_EXTRA_PEOPLE` and
`JIRA_DC_SIM_EXTRA_PASSWORD` add people who already have a PipesHub login (never created, never given a password),
for a simulator that holds pinned people.

The suite (23 tests: about ten first syncs of the 300-issue site or of a few projects, and about thirty incremental,
full and filtered syncs) took 33 min of pytest time on Neo4j on a shared dev stack (2026-12-05: the access file
16 min, the other three 16 min) and 58 min while that stack was saturated (its syncs queued at the concurrency limit,
its API timing out), so CI runs it on shard `connectors-9` and alone through a dispatch (`connectors: jira_dc_sim`).

## How a test decides

`jdc_sim_world.py`. The oracle is the simulator's: `/_sim/jiradc/expected?ids=true` lists every issue a complete sync
holds (the connector's account's view, archived issues left out) with its attachments, and
`/_sim/jiradc/access?email=..&ids=true` the issues Jira lets a person browse (Browse holders of every kind, project
roles, groups and nested groups, application roles, "anyone", issue security levels, deactivated and unlicensed
accounts), within the projects and dates the sync filters admit. An attachment is browsed by whoever browses its
issue; a comment is part of its issue's content, not a record. PipesHub's Knowledge Hub lists both issues and
attachments, so they are compared kind by kind.

The suite runs the simulator with two switches (`BASE_SWITCHES`): issue security level members readable (the connector
applies a level only then) and a `user` Browse holder named by its user key (as the connector reads it). The two known
gaps below are what the other values do.

The people: the connector's account, every deactivated account, two unlicensed ones, a user named as a Browse holder,
project leads, a project-role member and a group-holder member, then one person per distinct view (the most and the
fewest issues first), a PipesHub user who is not on the site, and the creator, who reaches what the connector's
account reaches. Only reserved example domains get accounts. Each lists the connector's records in the Knowledge Hub
and opens a few listed and unlisted ones. LEAK, DENIED, MISSING, STALE, DUPLICATE, OPEN (opening disagrees with
listing) and UNSETTLED fail the check, after a settle window. Each test that changes access also checks that the change
moved a probed person's view in Jira, or it proves nothing.

## Cases

| ID | File | What it guards |
| --- | --- | --- |
| TC-JDCSIM-ACC-001 | `jira_dc_sim_access_test.py` | First sync of the whole site: parity for at least 15 people, issues and attachments |
| TC-JDCSIM-RES-001 | `jira_dc_sim_access_test.py` | A full resync keeps record ids, picks up an issue restored from the archive (its `updated` unchanged, so no incremental sync sees it), drops a deleted one |
| TC-JDCSIM-ACC-002 | `jira_dc_sim_access_test.py` | Level members unreadable (the simulator's default): leveled issues closed to everyone (strict xfail) |
| TC-JDCSIM-ACC-009 | `jira_dc_sim_access_test.py` | `user` Browse holders named by username (the simulator's default) (strict xfail) |
| TC-JDCSIM-INC-001 | `jira_dc_sim_changes_test.py` | A new issue with an attachment; an attachment and a comment on an old issue |
| TC-JDCSIM-INC-002 | `jira_dc_sim_changes_test.py` | An edit and a rename keep the record; its revision moves |
| TC-JDCSIM-INC-003 | `jira_dc_sim_changes_test.py` | An issue moved to another project keeps its record and takes the new project's readers |
| TC-JDCSIM-INC-004 | `jira_dc_sim_changes_test.py` | An issue given a security level, then cleared |
| TC-JDCSIM-INC-005 | `jira_dc_sim_changes_test.py` | An issue deleted (only the audit log says so), with its attachments |
| TC-JDCSIM-ACC-003 | `jira_dc_sim_changes_test.py` | Group membership granted, then revoked |
| TC-JDCSIM-ACC-004 | `jira_dc_sim_changes_test.py` | A group nested in a Browse-holder group, then un-nested |
| TC-JDCSIM-ACC-005 | `jira_dc_sim_changes_test.py` | Project role membership granted, then revoked |
| TC-JDCSIM-ACC-006 | `jira_dc_sim_changes_test.py` | Browse granted to a user, then to anyone (every logged-in user), each revoked |
| TC-JDCSIM-ACC-007 | `jira_dc_sim_changes_test.py` | Security level membership granted, then revoked, with no issue changed |
| TC-JDCSIM-ACC-008 | `jira_dc_sim_changes_test.py` | A person deactivated and reactivated; Jira product access removed and given back |
| TC-JDCSIM-FIL-001 | `jira_dc_sim_filter_test.py` | Project keys: one, two, all but one (in, in, not_in) |
| TC-JDCSIM-FIL-002 | `jira_dc_sim_filter_test.py` | Created after, then modified before, a cut |
| TC-JDCSIM-IDX-001 | `jira_dc_sim_filter_test.py` | Manual indexing: synced, nothing queued; one issue indexed on demand, nothing else |
| TC-JDCSIM-IDX-002 | `jira_dc_sim_filter_test.py` | Issue indexing off, then attachment indexing off: synced, not indexed; the other kind is |
| TC-JDCSIM-EDGE-001 | `jira_dc_sim_edge_test.py` | 429s and 503s during a sync; the next sync matches |
| TC-JDCSIM-EDGE-002 | `jira_dc_sim_edge_test.py` | Search pages capped at 7 rows, one embedded comment per issue: every issue read, first and incremental sync |
| TC-JDCSIM-EDGE-003 | `jira_dc_sim_edge_test.py` | The site under the context path `/jira` only |
| TC-JDCSIM-EDGE-004 | `jira_dc_sim_edge_test.py` | Jira 10.2: no `/user/list`, people from `/user/search` |

## Known bugs

Differences these bugs cause do not fail a check; the test that holds each raises `KnownBug` under a strict xfail, so
it fails once the bug is fixed. `KNOWN_BUGS` in `jdc_sim_world.py` holds the rules.

- `user-holder-named-by-username` (DENIED, TC-JDCSIM-ACC-009): a permission scheme's `user` Browse holder whose
  `parameter` is the username grants that user nothing: the connector looks the parameter up only as a user key
  (`jira_data_center/connector.py` `_fetch_project_permission_scheme`). The connector's own account is often granted
  this way, so the creator then lists none of those projects. Which one Data Center answers is not settled: the
  connector's comments cite the Java API (a user key), the simulator's documentation a live 10.3 (the username), and
  no recording decides it. Reading both would be safe either way.
- `leveled-issues-closed-without-level-members` (DENIED, TC-JDCSIM-ACC-002): without a readable
  `/rest/api/2/issuesecurityschemes/{id}/members` (not in Data Center's documented REST API) every issue at a security
  level is closed to everyone, though Jira lets the level's holders browse it. Fail-closed by design; a gap all the
  same.
- `parent-outside-date-filter` (DENIED, TC-JDCSIM-FIL-002): an issue a date filter keeps, whose parent (epic, or the
  issue of a sub-task) the filter leaves out, is synced but served to nobody, with its attachments: it inherits its
  access from the parent record, which the filtered sync does not write. The jira_sim suite holds the same bug for
  Jira Cloud.

## Not covered here

- A JQL sync filter: the connector offers none (project keys and the created and modified dates only).
- Comments as records: Data Center comments, restricted ones too, are part of their issue's content; the connector
  writes none as a record, so there is nothing per comment to compare. Comment visibility inside the content is not
  checked.
- Attachment deletion between syncs (no Data Center route in the simulator), issue renames of a project, deleted
  groups, renamed users, hidden e-mails, refused credentials and the CAPTCHA, cut-short user search on 10.6+: the
  simulator models them (`/_sim/jiradc/mutate`, switches), but this suite does not drive them yet.
- Anonymous access by signed-out visitors: `anyone` is checked as every logged-in user; no PipesHub user is signed out.
