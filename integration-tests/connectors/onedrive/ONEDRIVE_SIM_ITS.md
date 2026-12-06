# OneDrive and Outlook against the Microsoft Graph simulator: integration tests

The `onedrive_sim` suite (`connectors/onedrive/onedrive_sim_*_test.py`) and the `outlook_sim` suite
(`connectors/outlook/outlook_sim_*_test.py`) run the real PipesHub stack against the connectors-simulator's
Microsoft Graph source (`connsim serve graph`). It generates one Microsoft 365 organisation that a shared tenant
cannot provide: members, guests and disabled accounts; security and Microsoft 365 groups, nested too; each
person's OneDrive with files shared with people, groups, "Everyone except external users" and sharing links
(specific people, organization, anyone; some expired), folders that break inheritance, locked drives; each
person's mailbox with folders, attachments, shared mailboxes, delegates, shared folders and group conversations;
and faults. Both connectors share one simulator, so one module serves both: `onedrive/graph_sim_world.py`. The
live `outlook` suite keeps running against a real tenant.

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes. Then:

```bash
cd deployment/docker-compose
integration/sharepoint-sim/make-certs.sh "$PWD/sharepoint-sim-tls"
export SHAREPOINT_SIM_TLS_DIR=$PWD/sharepoint-sim-tls
docker compose -f integration/docker-compose.integration.neo4j.yml \
  -f integration/docker-compose.integration.sharepoint-sim.yml \
  -f integration/docker-compose.integration.graph-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/graph_sim.env; set +a
pytest -m onedrive_sim -v      # or -m outlook_sim
```

There is no second TLS front: `docker-compose.integration.graph-sim.yml` overrides the SharePoint simulator's
override, keeping its `sharepoint-tls` front, certificates and the app's trust in their CA, and runs the `graph`
source in `sharepoint-sim` instead. So a stack runs either `sharepoint_sim` or these two suites, and no suite that
needs the real Microsoft 365 (`sharepoint`, `outlook`). The image is the connectors-simulator's
(`docker build -t pipeshub/connectors-simulator:graph-it .` in that repository). The tests drive the simulator's
control API on `127.0.0.1:8107`. In CI both suites run on shards `connectors-3` (OneDrive) and `connectors-10` (Outlook), each with
`NEEDS_GRAPH_SIM`: on a shared dev stack the Outlook suite took about 45 minutes and the OneDrive suite about 85 a leg.

On a stack that already has accounts (a shared dev stack), the suite never gives an existing account a new password:
it logs in with `GRAPH_SIM_EXISTING_PASSWORD` / `GRAPH_SIM_EXISTING_PASSWORD_2` and skips anyone it cannot log in
as. New accounts are made only on reserved `example` domains, so no test mails a real person, and the simulator
sends no mail at all.

## How a test decides

Each test resets the organisation (`/_sim/reset`), creates a connector (OneDrive with a certificate made for the run,
Outlook with the simulator's app secret), syncs, changes the organisation through `/_sim/graph/clock/advance`, syncs
again, and compares at least 15 probed people (the org admin, members spread over the organisation, every guest and
disabled person, an account the organisation does not know) with the oracle `/_sim/graph/access`. Per person, the
records the knowledge hub lists and the records they open (attachments with their mail) must be exactly the oracle's:

| Difference | Meaning |
| --- | --- |
| LEAK | a person sees a record Microsoft does not let them open (for mail: that is not their own) |
| DENIED | a person may open an item, PipesHub has its record, and refuses it |
| MISSING | an item in the connector's reach has no live record |
| STALE | a record of an item that is gone, or outside the sync's filters, still shows |
| DUPLICATE | two live records for one item |
| UNSETTLED | opening a record answered neither 200 nor a refusal |

A record of an item that is gone or outside the filters may stay in the graph while nobody can open it: a full sync
unlinks what it no longer sees and deletes it only outside `fullSyncDelete`'s default dry run. The comparison opens
every such record as two people to prove that.

What the connectors leave out on purpose narrows the oracle:

- OneDrive reads the drives of people with a PipesHub account (a disabled account's too: what it shared stays
  visible); files without an extension are skipped; nobody is granted through an organization or anyone link,
  because Graph never lists who redeemed one.
- Outlook reads the mailboxes of enabled members with a PipesHub account and gives each mail to its owner only:
  delegates, people a folder is shared with and members of a shared mailbox do not see it in PipesHub. Deleted Items
  and hidden folders are not synced by default. Group conversations go to the group's members.

## Cases

| Id | What it guards |
| --- | --- |
| TC-ODSIM-ACC-001 | First sync: every probed person sees exactly the OneDrive items Microsoft lets them open |
| TC-ODSIM-ACC-002 | Disabled people and an outsider see nothing; a guest only what was shared with them |
| TC-ODSIM-ACC-003 | "Everyone except external users" reaches every member (known bug, strict xfail) |
| TC-ODSIM-ACC-004 | An expired specific-people link opens nothing (known bug, strict xfail) |
| TC-ODSIM-SYNC-001 | Edit, add, rename (same record), move, recycle bin, restore, permanent delete |
| TC-ODSIM-SYNC-002 | Shares to people and groups, sharing links, unshare, inheritance restored, link expiry |
| TC-ODSIM-SYNC-003 | Group members added and removed, a person disabled and one enabled, drive lock and unlock, licence removed |
| TC-ODSIM-SYNC-004 | Full resync: same ids, new files picked up, purged ones gone |
| TC-ODSIM-FLT-001 | `file_extensions` In, then Not in: scope follows for everyone |
| TC-ODSIM-FLT-002 | `modified` after, then `created` before |
| TC-ODSIM-IDX-001 | Manual indexing: nothing indexed until one record is indexed on demand |
| TC-ODSIM-IDX-002 | Index Shared Items off: shared files wait, private ones are indexed |
| TC-ODSIM-FAIL-001 | Transient 503s on drive deltas and 429s on the user listing recover |
| TC-ODSIM-FAIL-002 | A drive answering 500 through a full resync loses none of its records |
| TC-OLSIM-ACC-001 | First sync: everyone sees exactly their own mail and their groups' conversations |
| TC-OLSIM-ACC-002 | Delegates and shared-folder holders do not see others' mail; guests, disabled people, outsiders see none |
| TC-OLSIM-SYNC-001 | New mail, replies, updates, moves (same record), deletes, purges, attachments added and removed |
| TC-OLSIM-SYNC-002 | Folders made, renamed, moved, deleted |
| TC-OLSIM-SYNC-003 | Conversations and posts, group members, a person disabled, licences, delegates, shared folders |
| TC-OLSIM-SYNC-004 | Full resync: same ids, new mail picked up, purged mail gone for everyone |
| TC-OLSIM-SYNC-005 | A deleted group conversation leaves PipesHub (known bug, strict xfail) |
| TC-OLSIM-FLT-001 | Standard folders In [Inbox] (custom folders stay on by default); then custom folders off, which also drops folders below a standard one |
| TC-OLSIM-FLT-002 | `received_date` after, then before (group posts too) |
| TC-OLSIM-FLT-003 | `users` In; then `groups` In |
| TC-OLSIM-IDX-001 | Manual indexing: nothing indexed |
| TC-OLSIM-IDX-002 | Index Emails and Group Conversations off, attachments on |
| TC-OLSIM-FAIL-001 | Transient 503s on message listings and 429s on the user listing recover |
| TC-OLSIM-FAIL-002 | Every mail delta token expired: the next sync reads again, nothing lost or doubled |
