# Personal connectors against the connectors-simulator: integration tests

A personal connector shows what it syncs to its creator and to nobody else. These suites create each one as an
ordinary member (`psim-creator@simcorp.example.com`, not the admin), connect it to a simulated account that carries
another person's address, and check after every sync that

- the connector holds exactly the items the connected account reads (inside the sync filters): no MISSING, STALE or
  DUPLICATE record;
- the creator opens every record and the knowledge hub lists them for the creator;
- nobody else opens or lists any of them (LEAK): the admin, the person whose address owns the source account, the
  people the source shares things with, and strangers, at least 15 accounts in each test.

A record kept after a filter change or a full resync that nobody can reach is reported as UNLINKED, not as a failure:
the connectors unlink what leaves their scope and may keep the record. A record anyone can still reach is STALE.

Code: `personal_sim.py` (shared), `<connector dir>/<name>_personal_sim_test.py`. The worlds, instances and compose
overrides are the team suites' (`dropbox_sim`, `gitlab_sim`, `github_teams_sim`, `notion_sim`, `outlook_sim`); each
test carries that marker too, so the shard or dispatch that runs a team suite runs its personal tests. Markers of
their own: `dropbox_personal_sim`, `gitlab_personal_sim`, `github_personal_sim`, `notion_personal_sim`,
`outlook_personal_sim`.

## Which connectors

| Connector | Suite | Note |
|---|---|---|
| Dropbox Personal | `dropbox/dropbox_personal_sim_test.py` | |
| GitLab Personal | `gitlab/gitlab_personal_sim_test.py` | no date filters: the connector offers none. `gitlab_sim_personal_test.py` (admin as creator) stays |
| GitHub (personal) | `github_teams/github_personal_sim_test.py` | |
| Notion Personal | `notion/notion_personal_sim_test.py` | no sync filters: only indexing ones |
| Outlook Personal | `outlook/outlook_personal_sim_test.py` | |
| `local_folder/` | none | not a registered connector: the base of Local Repository, which is push-based |
| `localKB/` | none | its sync does nothing |
| `local_fs/` | none | `local_fs_sim` already covers it |

## Cases (TC-<DBX|GL|GH|N|OL>PSIM-nnn)

| Id | What it guards |
|---|---|
| 001 | First sync: the creator alone reads; content streams for the creator only; another user cannot see the connector |
| 002 | Incremental: add, edit, rename, move, delete (and restore or share where the source has it); same record after a rename or move |
| 003 | Full resync: same record ids, an item the connector never saw is picked up, a deleted one is gone or unreachable |
| 004 | Sync filters (Dropbox extensions In and Not in, modified; GitLab exclude paths and repository; GitHub repository, branch, exclude paths; Outlook folders In and Not in, received date); GitHub 007: updated since on a first sync. Notion 004: Index Pages off |
| 005 | Manual indexing: every record waits; the creator indexes one on demand; another user may not; only that one leaves the waiting state |
| 006 | Faults (429, 5xx, expired token): nothing lost, nothing leaked, the next clean sync is right |

## Running them

As the team suites (compose override of the simulator, its `*_sim.env`), e.g. `pytest -m dropbox_personal_sim`. The
admin's login must be the one in `.env.local`; the suite makes its other accounts (kept after the run).
`PERSONAL_SIM_KEEP_CONNECTOR=1` keeps the connectors for inspection.

## Known behaviour the suites accept (not defects of the connectors, by their own comments)

- GitHub: narrowing "updated since" after a sync keeps the stored issues and pull requests
  (`github_teams/connector.py`, `full_sync_coverage`); the suite tests the filter on a first sync.
- GitLab Personal, GitHub, Outlook: after a repository, branch, folder or path filter change, or after a full sync, a
  record of what left the scope may stay stored but unreachable (UNLINKED).

## Results on a temporary stack (2026-12-05, OSS image of main at 323476ea, Neo4j, simulator `sim/it-batch2`)

31 tests, 31 passed, 14.5 min in one session (no xfails). Per suite, first sync (source items / records held /
creator opens / others that open or list anything):

| Suite | Source | Records | Creator | Others probed |
|---|---|---|---|---|
| Dropbox Personal | 5 | 6 (a mounted folder too) | 6 | 19, 0 |
| GitLab Personal | 13 | 13 | 13 | 16, 0 |
| GitHub (personal) | 6 | 8 (folders) | 8 | 18, 0 |
| Notion Personal | 6 | 6 | 6 | 15, 0 |
| Outlook Personal | 78 mails | 126 (48 attachments) | 126 | 21, 0 |

A check made apart from the suite's helper (all 86 accounts that could sign in opened every record of the five kept
connectors and listed them in the knowledge hub): only the creator opened (6, 13, 126, 6, 8) or listed anything; the
admin opened none. With the creator added to the probed "others", TC-DBXPSIM-001 fails with a LEAK, so the check can fail.

The OAuth token helper (`helper/oauth_token_helper.py`) read a stored connector config as JSON-quoted text; the
backend now stores the ciphertext bare, so every suite that stores a token failed before its first sync. The hunk is
the one `it/sim-gmail` makes too.
