# Slack Workspace connector against the Slack simulator: integration tests

The `slack_sim` suite (`slack_sim_*_test.py`, marker `slack_sim`) runs the real PipesHub stack against the
connectors-simulator's Slack simulator (`connsim serve slack`): a generated workspace with public and private
channels, a Slack Connect channel, an archived channel, DMs and group DMs, single- and multi-channel guests, a
deactivated user, threads, broadcast replies, bot posts, edits, deleted thread parents (tombstones) and files shared
in one or two channels. It can change membership, privacy, archiving and accounts between syncs, delete messages,
backdate them, and inject 429s, 5xx and refusals, which a real workspace cannot do on demand.

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes. Then:

```bash
cd deployment/docker-compose
integration/slack-sim/make-certs.sh /tmp/slack-sim-tls && export SLACK_SIM_TLS_DIR=/tmp/slack-sim-tls
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.slack-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/slack_sim.env; set +a
pytest -m slack_sim -v
```

The `slack-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at a commit whose Slack simulator has the `share` op, and, for `slack_sim_fields_test.py`, posts with `app`, `webhook`,
`broadcast`, `blocks` and `attachments`). The connector calls `https://slack.com/api/`, so the override
gives a TLS front the name `slack.com` and has the app trust its CA; every Slack call from that stack goes to the
simulator. The tests drive its control API on `127.0.0.1:8120`.

On a shared stack whose people already have PipesHub logins, `SLACK_SIM_LOGINS` names a file of
`email<TAB>password` lines: those people log in with their own password, which is never replaced. Accounts are made
only for addresses in `SLACK_SIM_ACCOUNT_DOMAINS` (default `simcorp.example.com`); anyone else in the workspace is a
person without an account.

## How a test decides

`sim_world.py`: each test resets the workspace, creates a connector with the bot token (and the filters it is about),
syncs, changes the workspace, syncs again, and compares two answers of the simulator with PipesHub:

* What the sync should hold: the bot's own reading of every channel in scope (`conversations.history`, and
  `conversations.replies` of every thread), cut to what the connector stores (no join/leave rows, no tombstones,
  replies in their thread). Records are conversational bursts, so a message is held when a live record of its place
  (its channel, or its thread) spans its ts (the `Message` node's `startTs`/`endTs`). A reply broadcast to the
  channel may be held in the channel too.
* Who may read it: the oracle (`/_sim/slack/expected`), the conversations and files each person reads in Slack.
  Every probed person opens every record of the connector (`GET /api/v1/knowledgeBase/record/:id`, the access check
  search and chat use).

LEAK, DENIED, MISSING, STALE (a record holding no live message in scope, or one that starts or ends at a message
that is gone), DUPLICATE and UNSETTLED fail the test. The per-person numbers (channels, channel messages, thread
records, files: opened/expected) are logged after every comparison.

The people (20 in the workspace): the admin, full members, a single- and a multi-channel guest, a deactivated
multi-channel guest, plus two people Slack gives nothing (the PipesHub admin, an org member Slack does not know).
Members of the Slack Connect channel's other workspace are no users of this one and have no account.

## Cases

| ID | Guards | Test |
| --- | --- | --- |
| TC-SLSIM-ACL-001 | First sync: every person opens exactly their public, private, Connect and archived channels' messages, threads and files; guests only their channels; the deactivated user nothing | `slack_sim_access_test.py` |
| TC-SLSIM-ACL-002 | A member who joins a private channel between syncs opens it | same |
| TC-SLSIM-ACL-003 | A member who leaves a private channel between syncs loses it | same |
| TC-SLSIM-ACL-004 | Public made private: only its members keep it | same |
| TC-SLSIM-ACL-005 | Private made public: every full member opens it, guests do not | same |
| TC-SLSIM-ACL-006 | Deactivated, then reactivated | same |
| TC-SLSIM-ACL-007 | A single-channel guest added to a public channel opens that one only | same |
| TC-SLSIM-ACL-008 | Archived and unarchived: same people | same |
| TC-SLSIM-ACL-009 | A deactivated member keeps no private channel [F-DEACTIVATED-MEMBER, strict xfail] | same |
| TC-SLSIM-ACL-010 | The deactivated multi-channel guest, reactivated, opens their channels only | same |
| TC-SLSIM-ACL-011 | A file shared into a second channel opens for that channel's readers too | same |
| TC-SLSIM-SYNC-001 | New messages, a new thread, a reply to a thread of the last day arrive incrementally; a reply to an older thread on the next full sync | `slack_sim_sync_test.py` |
| TC-SLSIM-SYNC-002 | The simulator's seeded batch (posts, a join or leave) arrives | same |
| TC-SLSIM-SYNC-003 | A full sync keeps every record id and picks up a backdated message | same |
| TC-SLSIM-SYNC-004 | More than one history page (1,100 new messages in a channel) | same |
| TC-SLSIM-SYNC-005 | Edits to a message of the last day and an older one reach their records on a full sync | same |
| TC-SLSIM-SYNC-006 | An edit to a message of the last day reaches its record on the next incremental sync | same |
| TC-SLSIM-DEL-001 | Of the last day: deleted message, reply, burst member and thread parent with replies (tombstone) gone after an incremental sync, replies kept | same |
| TC-SLSIM-DEL-002 | Older than a day: deleted parent with replies, reply and message gone after a full sync | same |
| TC-SLSIM-FILT-001 | Channel filter in / not in, and changing it | `slack_sim_filter_test.py` |
| TC-SLSIM-FILT-002 | Channel types public only, then both | same |
| TC-SLSIM-FILT-003 | Sync window: 30-day default, widened to 60 days | same |
| TC-SLSIM-IDX-001..003 | Index Messages / Threads / Files off: synced, not indexed | same |
| TC-SLSIM-IDX-004 | Index Bot Messages off: bot posts still synced | same |
| TC-SLSIM-IDX-005 | Manual indexing: nothing indexed until one record is indexed on demand | same |
| TC-SLSIM-FIELD-001 | Who posted: HUMAN, APP, MIXED, and a webhook keyed by its bot id with no name (never its `username`) | `slack_sim_fields_test.py` |
| TC-SLSIM-FIELD-002 | In a thread: the root's channel record no, the thread's record yes; a reply also sent to the channel is held in its thread only | same |
| TC-SLSIM-FIELD-003 | Links: a rich_text link, a mrkdwn link in a section, a legacy attachment's `title_link`; plain text has none | same |
| TC-SLSIM-FIELD-004 | Channel kind: PUBLIC and PRIVATE groups (unknown only in unit tests: Slack always says) | same |
| TC-SLSIM-FIELD-005 | App messages not indexed marks the connector; a full sync with them indexed clears the mark | same |
| TC-SLSIM-FAIL-001 | 429 with Retry-After on history during the first sync: no success with messages lost; the next sync complete | `slack_sim_failure_test.py` |
| TC-SLSIM-FAIL-002 | Transient 503 on replies: nothing lost | same |
| TC-SLSIM-FAIL-003 | One channel's history refused in a full sync: its records stay | same |
| TC-SLSIM-FAIL-004 | users.list failing in a full sync: nobody loses access [F-GUEST-UNREAD-USERS, strict xfail] | same |
| TC-SLSIM-FAIL-005 | Revoked token: not a success, nothing removed | same |
| TC-SLSIM-FAIL-006 | An archived private channel's member list unreadable: its members keep access | same |
| TC-SLSIM-FAIL-007 | A history read failing part way: nothing lost, the next sync complete | same |

## What the product does by design, and the suite follows

* The team connector syncs public and private channels only (`team/connector.py` `_sync_channels`), so DMs and group
  DMs reach no one in PipesHub; the oracle's DM access is not compared.
* The PipesHub user who set the connector up holds the bot token, and when the workspace does not list them they get
  the token's view (`connector_service.py` `authenticator_gets_token_view`): the suite expects that.
* An incremental sync reads the last day again for new replies and deletions (`THREAD_GROWTH_LOOKBACK_SECONDS`): a
  reply to an older thread, or a deletion older than that, arrives with the next full sync. The tests plant their
  incremental changes inside that day and check the older ones after a full sync.
* A full sync unlinks what it did not see (removes its edges, keeps the node:
  `IGraphDBProvider.unlink_nodes_missed_by_full_sync`). An unlinked record holds nothing; it fails the test only if
  someone can still open it.

## Known bugs (strict xfail)

* F-DEACTIVATED-MEMBER (TC-SLSIM-ACL-009): a member deactivated in Slack who has a PipesHub account keeps every
  private channel they are still listed in. `_sync_users` leaves deactivated members out of
  `user_id_to_email_cache`, but `_build_user_id_caches` adds them back from the stored users, whose `isActive` is
  the PipesHub account's, and `_channel_permissions` grants every cached member of a private channel. The other
  tests log this leak and let it through.
* F-GUEST-UNREAD-USERS (TC-SLSIM-FAIL-004): a full sync whose `users.list` fails rewrites every public channel's
  grants without its guests: `_sync_channels` leaves only private, IM and group-DM channels as they are when the user
  read failed, and `_channel_permissions` adds a guest to a public channel only from `_guest_user_ids`, which the
  failed read left empty. A single-channel guest lost all 14 records of their channel until the next good sync.

## Not covered here

DMs and group DMs (the team connector syncs public and private channels only; the oracle's DM access is not
compared), channel renames
(generated `previous_names` only), the personal (Slack Individual) connector and OAuth token rotation: the
simulator's harness (`harness/slack/`) covers those in-process.
