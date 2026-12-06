# Confluence Data Center connector against the Confluence Data Center simulator: integration tests

The `confluence_dc_sim` suite (`confluence_dc_sim_*_test.py`, marker `confluence_dc_sim`) runs the real PipesHub
stack against the connectors-simulator's Confluence Data Center simulator (`connsim serve confluencedc`) and asks one
question many times: does every person list exactly the pages, blog posts, comments and attachments Data Center lets
them read? It lives in its own folder, not beside the Confluence Cloud suites in `connectors/confluence/`: those
test another connector type, against another simulator (the `atlassian-sim` profile and its content pack), and their
conftest builds Cloud fixtures this suite does not need.

## Running it

Set up the integration suite as [integration-tests/README.md](../../README.md) describes, then:

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml \
  -f integration/docker-compose.integration.confluencedc-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/confluence_dc_sim.env; set +a
pytest -m confluence_dc_sim -v
```

The `confluencedc-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in
that repository, at a commit with `connsim/sources/confluencedc`). It generates its site from the seed and knobs in
the compose file: five shared spaces (one archived, one readable by a team's group only), two personal spaces,
nested groups, unlicensed, disabled, deleted and re-created accounts, accounts without an e-mail, view restrictions
(also on blog posts), comments, attachments and edge-case titles. The suite picks spaces, pages and people from what
the site holds, so another seed works too.

Settings: `CONFLUENCE_DC_SIM_URL` (the control API and Data Center's REST API, as the test process reaches them),
`CONFLUENCE_DC_SIM_CONNECTOR_URL` (as the connector reaches them), `CONFLUENCE_DC_SIM_TOKEN` (the sync account's
personal access token), `CONFLUENCE_DC_SIM_PEOPLE` (simulated people probed, default 16),
`CONFLUENCE_DC_SIM_SYNC_TIMEOUT_SEC`, `CONFLUENCE_DC_SIM_SETTLE_TIMEOUT_SEC`, `CONFLUENCE_DC_SIM_KEEP_CONNECTOR=1`
(keep the connector for inspection), `CONFLUENCE_DC_SIM_DUMP_DIR` (write every difference of a failed check there as
JSON). `CONFLUENCE_DC_SIM_EXTRA_PEOPLE` and `CONFLUENCE_DC_SIM_EXTRA_PASSWORD` add people who already have a PipesHub
login (never created, never given a password), for a simulator that holds pinned people.

The suite (22 tests: two first syncs of the whole site, about 1,100 records each, and about thirty incremental, full
and filtered syncs) took 21 min of pytest time on Neo4j on a quiet shared dev stack and 67 min on a busy one
(2026-12-05), so CI runs it on shard `connectors-1` with little else, and alone through a dispatch (`connectors: confluence_dc_sim`).

## How a test decides

`cdc_sim_world.py`. The oracle is `/_sim/confluencedc/expected`: every page, blog post, comment and attachment the
connector's account can read, with the people Data Center lets read it (space View for a user, a group, a nested
group or anonymous; view restrictions inherited down the tree; "Can use"; disabled and deleted accounts;
confluence-administrators). Content of archived spaces is out of scope (the connector lists current spaces only), and
so is whatever the test's sync filters leave out. Each item is compared by its kind: PipesHub's counts include
attachments and comments, the simulator's page counts do not.

The people: the connector's account, a reader of everything, unlicensed and disabled accounts, a personal space's
owner, a person with a single-user space grant, one named on a view restriction, members with the most and fewest
items, a PipesHub user who is not on the site, and the creator, who reaches what the connector's account reaches.
Only reserved example domains get accounts. Each lists the connector's records in the Knowledge Hub and opens a few
listed and unlisted ones. LEAK, DENIED, MISSING, STALE, DUPLICATE, OPEN (opening disagrees with listing) and UNSETTLED
fail the check, after a settle window. Each test that changes the site also checks that the change moved some probed
person's view, or it proves nothing.

## Cases

| ID | File | What it guards |
| --- | --- | --- |
| TC-CDCSIM-ACC-001 | `confluence_dc_sim_access_test.py` | First sync of the whole site: parity for at least 15 people, kind by kind; the archived space left out (strict xfail, see below) |
| TC-CDCSIM-RES-001 | `confluence_dc_sim_access_test.py` | A full resync keeps record ids, picks up a page it never saw, drops a trashed one |
| TC-CDCSIM-INC-001 | `confluence_dc_sim_changes_test.py` | A new page under an old one, a blog post, a comment on the old page and an attachment (strict xfail) |
| TC-CDCSIM-INC-002 | `confluence_dc_sim_changes_test.py` | An edit and a rename keep the record; its revision is the new version |
| TC-CDCSIM-INC-003 | `confluence_dc_sim_changes_test.py` | Three versions between syncs: one record at the last version (page history) |
| TC-CDCSIM-INC-004 | `confluence_dc_sim_changes_test.py` | A view restriction on an old parent reaches its subtree; removing it gives it back (audit log only) |
| TC-CDCSIM-INC-005 | `confluence_dc_sim_changes_test.py` | An old subtree moved into the team-only space takes its readers (audit log only) |
| TC-CDCSIM-INC-006 | `confluence_dc_sim_changes_test.py` | Trash (children move up), purge, restore |
| TC-CDCSIM-ACC-002 | `confluence_dc_sim_changes_test.py` | Space View granted to a user, a group and anonymous, then revoked |
| TC-CDCSIM-ACC-003 | `confluence_dc_sim_changes_test.py` | Group membership added and removed; a group nested and un-nested |
| TC-CDCSIM-ACC-004 | `confluence_dc_sim_changes_test.py` | A person disabled, one deleted, one unlicensed (strict xfail) |
| TC-CDCSIM-FIL-001 | `confluence_dc_sim_filter_test.py` | Space keys: one, two, all but one (in, in, not_in) |
| TC-CDCSIM-FIL-002 | `confluence_dc_sim_filter_test.py` | Page ids with their subtree, in and not_in; blog post ids |
| TC-CDCSIM-FIL-003 | `confluence_dc_sim_filter_test.py` | Created after, then modified before, a cut |
| TC-CDCSIM-IDX-001 | `confluence_dc_sim_filter_test.py` | Manual indexing: synced, nothing queued |
| TC-CDCSIM-IDX-002 | `confluence_dc_sim_filter_test.py` | Attachment and comment indexing off: synced, not indexed; pages are |
| TC-CDCSIM-EDGE-001 | `confluence_dc_sim_edge_test.py` | 429s and 503s during a sync; what they kept out arrives with the next sync |
| TC-CDCSIM-EDGE-002 | `confluence_dc_sim_edge_test.py` | Comment and attachment lists 2 a page, the next page named by the limit asked for (strict xfail) |
| TC-CDCSIM-EDGE-003 | `confluence_dc_sim_edge_test.py` | Restriction user and group lists one row a page (strict xfail) |
| TC-CDCSIM-EDGE-004 | `confluence_dc_sim_edge_test.py` | The user list 5 a page |
| TC-CDCSIM-EDGE-005 | `confluence_dc_sim_edge_test.py` | Group member lists without sub-groups' members (CONFSERVER-101503) (strict xfail) |
| TC-CDCSIM-EDGE-006 | `confluence_dc_sim_edge_test.py` | The site under the context path `/confluence` |

## Known bugs

Differences these bugs cause do not fail a check; a test that meets them xfails naming them, and the tests marked
strict xfail above (`raises=KnownBug`) fail once their bug is fixed. TC-CDCSIM-ACC-001 holds the first three, which
nearly every check of the whole site meets; the other tests tolerate them without xfailing (TC-CDCSIM-ACC-004 holds
`disabled-user-keeps-access` too). `KNOWN_BUGS` in `cdc_sim_world.py` holds the rules.

- `disabled-user-keeps-access` (LEAK): a disabled Data Center account keeps every page its groups and grants gave it.
  The connector lists users with `/rest/api/user/list`, which names disabled users too, and group member lists keep
  them; nothing takes their access away.
- `administrators-miss-restricted-pages` (DENIED): members of confluence-administrators read every space and every
  view-restricted page in Data Center; PipesHub grants a space only to its View grants and a restricted page only to
  the people and groups its restrictions name.
- `attachments-past-the-first-25` (MISSING): a page with more than 25 attachments keeps only the 25 of the expanded
  `children.attachment` list. The connector fetches the rest only when that list holds fewer results than its `size`,
  but `size` is the length of the list itself.
- `new-comment-on-unchanged-page` (MISSING, TC-CDCSIM-INC-001): a comment added to a page that did not change
  otherwise never arrives with an incremental sync. The sync lists pages by lastModified and reads the comments of
  those only; a new comment gives its page no new version (the simulator assumes it leaves lastModified too).
- `anonymous-space-view-ignored` (DENIED, TC-CDCSIM-ACC-002): anonymous View on a space lets every logged-in user
  read it in Data Center; the connector skips the anonymous grant, so people who read the space only through it are
  denied.
- `restriction-lists-not-paged` (DENIED, TC-CDCSIM-EDGE-003): only the first page of a view restriction's user and
  group lists is read, so people and groups named further down lose the page.
- `nested-members-from-member-list-only` (DENIED, TC-CDCSIM-EDGE-005): group members come only from
  `/group/{name}/member`; when Data Center lists a group's own members without its sub-groups' (CONFSERVER-101503),
  people who read through a nested group lose access. The connector never reads `/group/{name}/groupmember`.
- `comment-pages-follow-next-link` (DENIED, TC-CDCSIM-EDGE-002): comment pages are read from the start named in
  `_links.next`; a server that caps a page below the limit asked for and names the next page by that limit skips
  rows, and the full sync then leaves the comments it did not see live but readable by nobody. Whether a real Data
  Center names the next page that way is not documented; the simulator models it as a possibility.

## Not covered here

Comment and attachment deletion (the simulator has no Data Center route for either), edit restrictions (they never
change who may read), masked e-mail visibility (the connector maps people by e-mail, and its setup asks for visible
e-mails), expired or revoked tokens, and child lists whose next page is named by an opaque cursor (no Data Center
spec documents one; the connector stops there and marks the read incomplete).
