# Dropbox connectors against the Dropbox simulator: integration tests

The `dropbox_sim` suite (`dropbox_sim_*_test.py`, marker `dropbox_sim`) runs the real PipesHub stack against the
connectors-simulator's Dropbox simulator (`connsim serve dropbox`, docs/DROPBOX-SIMULATOR.md there). It builds what a
shared Dropbox Business team cannot: a team with every way to reach an item (home folders, team folders with users and
groups, shared folders with each member role, nested shared folders that inherit or not, files shared on their own,
shared links, outside collaborators, suspended, invited and removed members, an archived team folder), the team's
activity log and each member's `list_folder/continue` cursor for incremental syncs, and faults. One test runs the
personal connector (`Dropbox Personal`).

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes. Then:

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.dropbox-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/dropbox_sim.env; set +a
pytest -m dropbox_sim -v                      # the default cases, as CI's shard 4 runs them
DROPBOX_SIM_ALL=1 pytest -m dropbox_sim -v    # every case (a dispatch of dropbox_sim sets it)
```

The `dropbox-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at a commit with `connsim/sources/dropbox`). The Dropbox SDK pins its own CA bundle, so instead of a TLS
front the override sets the backend's `DROPBOX_API_BASE_URL` (`app/sources/client/dropbox/endpoint.py`), which sends
Dropbox's API hosts to the simulator by service name. The simulator's temporary links point at the same name, which
the override adds to `WEB_CONNECTOR_ALLOWED_HOSTS`. The tests drive the simulator's control API on `127.0.0.1:8126`.

The connectors sign in with OAuth. The suite creates each connector with the simulator's app key and secret,
exchanges the simulator's refresh token at the simulator's token endpoint and stores the tokens for the connector
(`helper/oauth_token_helper.py`, which needs `SECRET_KEY` and the KV store's settings), as the sign-in would.

## How a test decides

`sim_world.py`: each test loads a team (`sim_instances.py`), creates a connector (manual indexing unless the test is
about indexing), syncs, changes the team through the simulator's operations, syncs again, and then every probed
person (a PipesHub account with a Dropbox member's email; 17 of them, plus the admin) opens every record of the
connector. That must match the simulator's oracle (`/_sim/dropbox/expected`) exactly. LEAK, DENIED, MISSING, STALE,
OUT_OF_SCOPE, ORPHAN, DUPLICATE, UNSETTLED and any request the simulator does not model (or answers off Dropbox's
spec) fail the test.

Shared links grant nobody in PipesHub: the connector stores grants from folder and file membership only. A person who
reads an item only through a link they hold is never required to open it, and opening it is not a leak.

The suite stores the connector's tokens rather than signing in through Dropbox's pages, so no PipesHub user is linked
to the signed-in Dropbox account (`register_authenticated_source_user`): the admin who creates a team connector must
read nothing of it, and everything the account reads of a personal one.

## Cases

| ID | What it guards | File |
|---|---|---|
| TC-DBXSIM-ACL-001 | First sync: 18 accounts open exactly what Dropbox lets them read | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-002 | Shared folder roles changed: traverse to viewer, viewer_no_comment to traverse, viewer to editor | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-003 | A member added to and removed from a group with a team folder seat | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-004 | A user and a group added to and removed from a shared folder (and its nested folder) | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-005 | A member suspended, then reactivated; a suspended member reactivated | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-006 | A member removed from the team | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-007 | An outside collaborator moved from one shared folder to another | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-008 | A nested shared folder stops inheriting; another starts | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-009 | Files shared on their own with a user and a group, and unshared | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-010 | Team, public and password links created and removed grant no one | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-011 | A team folder archived, another reactivated | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-012 | A member unmounts a shared folder (still a member); an invited member joins | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-013 | A file shared from the home of a member with no PipesHub account (strict xfail, below) | `dropbox_sim_access_test.py` |
| TC-DBXSIM-ACL-014 | A pending invitee on a file and on a shared folder (strict xfail, below) | `dropbox_sim_access_test.py` |
| TC-DBXSIM-SYNC-001 | New folder and files, a new version, renames; a rename keeps the record | `dropbox_sim_sync_test.py` |
| TC-DBXSIM-SYNC-002 | Moves between a home, a shared folder and team folders keep the record | `dropbox_sim_sync_test.py` |
| TC-DBXSIM-SYNC-003 | A file and a folder's tree deleted, then restored | `dropbox_sim_sync_test.py` |
| TC-DBXSIM-SYNC-004 | A file replaced by a new one at the same path | `dropbox_sim_sync_test.py` |
| TC-DBXSIM-SYNC-005 | A full resync keeps record ids, finds a file it never saw, drops a deleted one | `dropbox_sim_sync_test.py` |
| TC-DBXSIM-SYNC-006 | Every list_folder cursor reset | `dropbox_sim_sync_test.py` |
| TC-DBXSIM-SYNC-007 | A change made while the first sync runs | `dropbox_sim_sync_test.py` |
| TC-DBXSIM-FLT-001 | File extensions In, then Not in | `dropbox_sim_filter_test.py` |
| TC-DBXSIM-FLT-002 | Modified after a date, then created before it | `dropbox_sim_filter_test.py` |
| TC-DBXSIM-FLT-003 | Files renamed across the extension filter; the filter cleared | `dropbox_sim_filter_test.py` |
| TC-DBXSIM-IDX-001 | Manual indexing: nothing indexed until one record is indexed on demand | `dropbox_sim_filter_test.py` |
| TC-DBXSIM-IDX-002 | Automatic indexing, then manual: a new file waits | `dropbox_sim_filter_test.py` |
| TC-DBXSIM-IDX-003 | "Index Shared Items" off: shared items synced, not indexed | `dropbox_sim_filter_test.py` |
| TC-DBXSIM-EDGE-001 | Every list pages, through a first sync and list_folder/continue | `dropbox_sim_failure_test.py` |
| TC-DBXSIM-EDGE-002 | 429s with Retry-After on folder listings | `dropbox_sim_failure_test.py` |
| TC-DBXSIM-EDGE-003 | Transient 503s on shared folder member lists | `dropbox_sim_failure_test.py` |
| TC-DBXSIM-EDGE-004 | Every access token expires between syncs | `dropbox_sim_failure_test.py` |
| TC-DBXSIM-EDGE-005 | The activity log fails during an incremental sync | `dropbox_sim_failure_test.py` |
| TC-DBXSIM-PER-001 | The personal connector: only its creator opens what the account reads | `dropbox_sim_failure_test.py` |

The connector has no folder (path) sync filter, so no test covers one.

## Known connector behaviour (strict xfails)

- TC-DBXSIM-ACL-013: the connector lists the homes of members who have a PipesHub account only
  (`app/connectors/sources/dropbox/connector.py`, `run_sync`, `users_to_sync`), and Dropbox shows a file shared on its
  own only in its owner's home. A file shared from the home of a member with no PipesHub account never gets a record,
  so the people it is shared with never see it (MISSING).
- TC-DBXSIM-ACL-014: a pending invitee (invited by email, not yet a member) on a file or a shared folder breaks that
  item's grants. `getattr(invitee, "email", None)` on the SDK's `InviteeInfo` union returns its `email` constructor (a
  method), not the address (`get_email()`), and building the `Permission` raises (`connector.py`,
  `_convert_dropbox_permissions_to_permissions`; `shared_folders.py`, `folder_grants`). The file keeps no grants of its
  own ("could not be read; stored access kept") and the sync ends failed.

## Simulator fix this suite needed

connectors-simulator `sim/it-dropbox`: every activity-log event named the admin the token belongs to as its actor. A
member's own file share is logged with that member as the actor, and for a file in a team folder with no owner (the
event's context is then the team) the connector re-reads the file as the actor
(`_sync_sharing_changes_with_cursor`, `_sharing_event_member`); as the admin it was refused, so the share never
arrived (TC-DBXSIM-ACL-009 failed: ned DENIED on spec.md). File shares now name the member who made them. The same
branch corrects the simulator's docs: loading a scenario replaces the built team in the dataset file.

## Results on a dev stack (2026-12-05, Neo4j)

33 tests: 31 passed and 2 strict xfails as above (the whole suite once, 90 min of pytest time on a shared, busy
stack; the four tests a first run failed were fixed, in the simulator or in the suite's own expectations, and rerun;
the default cases once more, 16.8 min). Per person (PipesHub opens / Dropbox allows, files and folders, not counting
link-only items) after TC-DBXSIM-ACL-001: alice 9/9, bob 8/8, carol 4/4, dan 4/4, erin 1/1, frank 0/0 (traverse),
gina 4/4, hal 1/1, ivan 1/1, judy 1/1 (group only), kim 1/1, leo 0/0 (suspended), mia 0/0 (invited), ned 1/1, olga
1/1, pat 4/4 (outside), sam 1/1, the admin 0/0.

## Not covered here

The sign-in through Dropbox's pages (the suite stores the tokens; the simulator's authorize page is not driven), the
team space layout (the simulator models the classic layout only), webhooks, file requests and Paper docs (not
modelled), and the simulator's generated team (the `small` preset with its own people): the simulator's harness
(`harness/dropbox/access_check.py --world generated`) covers that one in process.
