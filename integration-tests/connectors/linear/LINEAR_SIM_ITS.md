# Linear connector against the Linear simulator: integration tests

The `linear_sim` suite (`linear_sim_*_test.py`, marker `linear_sim`) runs the real PipesHub stack against the
connectors-simulator's Linear simulator (`connsim serve linear`), so it can make the cases a shared Linear workspace
cannot: private, restricted and public teams with sub-teams, guests in one, two and no team, suspended people, a
private team the sync account was never added to, issues moved into and out of private teams, archive and restore,
team privacy and membership changes, Linear's rate limit and RATELIMITED answers, 503s, and a revoked key.
The live `linear` suite (`linear_integration_test.py`, `linear_scenario_matrix_test.py`) keeps running against real
Linear.

## Running it

Set up the integration suite as [integration-tests/README.md](../../README.md) describes. The stack reads
`SECRET_KEY` from `deployment/docker-compose/integration/.env`; it must match the one in `integration-tests/.env.local`. Then:

```bash
cd deployment/docker-compose
integration/linear-sim/make-certs.sh "$PWD/linear-sim-tls"
LINEAR_SIM_TLS_DIR=$PWD/linear-sim-tls docker compose -f integration/docker-compose.integration.neo4j.yml \
  -f integration/docker-compose.integration.linear-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/linear_sim.env; set +a
pytest -m linear_sim -v
```

The `linear-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at a commit with `connsim/sources/linear`). The connector calls Linear's fixed hosts
(`api.linear.app`, `uploads.linear.app`, `linear.app`) over HTTPS, so the override puts a TLS front under those names
and has the app trust a CA made for the run. Every Linear call of that stack then goes to the simulator: the live
`linear` suite cannot share it; other overrides that set `SSL_CERT_FILE` can, as the "Trust every simulator front" step merges the CAs. In CI the
suite runs on shard `connectors-8` (no live `linear` suite there) and alone through a dispatch (`connectors: linear_sim`). The tests drive the simulator's control API on
`127.0.0.1:8114`.

The suite never uses the simulator core's fault file (`/_sim/faults`), which simulators sharing one data directory
share: its faults are the Linear simulator's own `op-faults` and switches. Each test replaces the simulator's
workspace; on a stack whose simulator other connectors read, serve the generated workspace again afterwards
(`POST /_sim/linear/generated`) and resync them.

## How a test decides

`linear_sim_world.py`: each test loads a workspace (`linear_sim_workspaces.py`, or the simulator's generated one),
creates a connector, syncs, changes the workspace, syncs again, and then every probed person (a PipesHub account with
a Linear user's e-mail, plus an outsider and the connector's creator) opens every record of the connector. That must
match the simulator's oracle (`/_sim/linear/expected`, Linear's visibility rules) exactly: LEAK, DENIED, MISSING,
STALE, DUPLICATE, TEAM (the synced teams), UNSETTLED, and any request the simulator does not model or that breaks
Linear's schema, fail the test. A fault that never fired fails the test too. Only reserved example domains get
accounts, and an account whose password the suite does not know is never touched (it is left out of the probe).

## Cases

| ID | Guards |
| --- | --- |
| TC-LINSIM-ACL-001 | First sync: 16 people, an outsider and the creator open exactly what Linear shows them (public, private and restricted teams, sub-teams, guests, a suspended member, a private team the sync account is not in, projects across a public and a private team) |
| TC-LINSIM-ACL-002 | The generated workspace (27 teams, 600 issues, 20 projects): 16 of its people across admins, guests, suspended people, private- and restricted-team members |
| TC-LINSIM-ACL-003 | Membership: added to and taken off a private team, a member and a guest taken off a public team, a guest added |
| TC-LINSIM-ACL-004 | Privacy: a public team made private, a private sub-team made public |
| TC-LINSIM-ACL-005 | People: a member suspended (Linear's removal of a user), a suspended one reinstated, a member turned guest, a member renamed |
| TC-LINSIM-ACL-006 | A project's teams change (one gains a team, one loses one, one moves to only a private team) |
| TC-LINSIM-ACL-007 | Teams come and go: added, archived, deleted, re-keyed |
| TC-LINSIM-SYNC-001 | New, edited and renamed issues, comments with files, attachments, documents, projects, links; a rename keeps its record; a file a comment edit unlinked goes |
| TC-LINSIM-SYNC-002 | Trashed and deleted issues, documents, attachments, projects and links disappear for everyone |
| TC-LINSIM-SYNC-003 | Archive, restore and unarchive of issues, projects and documents |
| TC-LINSIM-SYNC-004 | Issues moved into a private team (with sub-issues), out of it, into a team the sync account cannot see, and back |
| TC-LINSIM-SYNC-005 | A full resync keeps record ids, picks up an issue incremental syncs never listed, drops deleted ones |
| TC-LINSIM-SYNC-006 | Listings over 5-node pages, with a delete and a create between two pages |
| TC-LINSIM-FLT-001 | Teams In [ENG, SEC], then Not in [ENG, SEC]: the newly excluded teams' records are readable by nobody (they stay in the graph: the full sync's delete is a dry run by default, `dataRetention.fullSyncDelete`) |
| TC-LINSIM-FLT-002 | Created after a date (issues and projects) |
| TC-LINSIM-FLT-003 | Modified before a date (issues and projects) |
| TC-LINSIM-IDX-001 | Manual indexing: synced, not indexed until indexed on demand |
| TC-LINSIM-IDX-002 | Indexing off for issues and projects, then for issue attachments, documents and files: each record is indexed or not as its switch says (a project's documents, links and files follow the project's) |
| TC-LINSIM-ERR-001 | RATELIMITED (429 + Retry-After) on the issue listing is waited out |
| TC-LINSIM-ERR-002 | 503s on the team and issue listings are retried |
| TC-LINSIM-ERR-003 | Linear's own allowance (5 requests per 4 s) is waited out on a first sync |
| TC-LINSIM-ERR-004 | A revoked key stops the sync and removes nothing; a new key recovers |
| TC-LINSIM-ERR-005 | Unicode, 255-character and odd titles, a long and an empty description, a 120-comment thread |

## Not covered here

OAuth sign-in (the browser flow; the simulator's harness `oauth_connector` covers it), broken cursors (they are core
faults, in the shared fault file), issue sharing (`Issue.sharedAccess`; the connector does not read it), and the
connector's agent toolset.
