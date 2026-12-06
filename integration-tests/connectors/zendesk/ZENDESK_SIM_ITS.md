# Zendesk connector against the Zendesk simulator: integration tests

The `zendesk_sim` suite (`zendesk_sim_*_test.py`, marker `zendesk_sim`) runs the real PipesHub stack against the
connectors-simulator's Zendesk simulator (`connsim serve zendesk`), so it can create the cases a shared Zendesk
trial cannot: agents restricted to their groups, a private group, their organization or the tickets assigned to them,
custom roles that read everything or add public groups, a light agent, followers and CCs, organizations that share
their tickets and ones that do not, suspended and deleted people, Help Center articles behind every kind of user
segment, internal and public comments with files, solved, closed, merged and deleted tickets, and faults in the
middle of the incremental exports. The live `zendesk` suite (`zendesk_integration_test.py`) keeps running against a
real Zendesk account.

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes: its
[prerequisites](../../README.md#prerequisites) and the PipesHub login, organization, admin account and graph
database settings in its [environment variables](../../README.md#environment-variables-reference). The connector's
sign-in is written where the app keeps connector credentials, so the suite also needs the stack's `SECRET_KEY` and
its Redis (`REDIS_HOST`, `REDIS_PORT`, `REDIS_PASSWORD`), as the live zendesk suite does. Then:

```bash
deployment/docker-compose/integration/zendesk-sim/make-certs.sh /tmp/zendesk-sim-tls
export ZENDESK_SIM_TLS_DIR=/tmp/zendesk-sim-tls
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.zendesk-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/zendesk_sim.env; set +a
pytest -m zendesk_sim -v
```

The `zendesk-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at a commit with `connsim/sources/zendesk`; CI pins `CONNSIM_ZENDESK_REF`). The connector builds every
URL from the subdomain (`https://acme.zendesk.com`) and follows attachment links to Zendesk's CDN host, so the
override puts a TLS front (`zendesk-tls`) under those two names with a CA made for the run, and the PipesHub container
trusts it through `SSL_CERT_FILE`. That is the trust setting the SharePoint, Google, GitHub and Box overrides set
with CAs of their own; the "Trust every simulator front" step merges them, so a stack may hold several fronts, but never the live `zendesk` suite. Only `acme.zendesk.com` goes to the
simulator. The tests drive the simulator's control API on `127.0.0.1:8115`. CI runs the suite on shard `connectors-1`
and alone through a dispatch (`connectors: zendesk_sim`): see "Cost" below.

## How a test decides

`sim_world.py`: each test loads an account (`sim_instances.py`), creates a connector signed in as the account's admin,
syncs, changes the account, syncs again. After each sync the simulator's oracle (`GET /_sim/zendesk/expected`) says
who may read each ticket and article. Every person of the account with an address, a person with no Zendesk account
and an address one agent moves to (21 in all, `sim_instances.py`) has a PipesHub account with that e-mail, logs in,
and opens every record of the connector (`GET /api/v1/knowledgeBase/record/:id`,
the check search and chat rely on). The rules encoded are Zendesk's, not the connector's:

- an admin, or an agent whose custom role or restriction gives all tickets, reads every ticket; an agent restricted
  to groups reads the tickets of the live groups they belong to; a custom role with public groups adds every public
  group and the tickets with no group; an organization-limited agent reads the tickets of her organizations; an
  assigned-only agent the tickets assigned to her; a follower or a CC'd person reads that ticket whatever their
  access; a suspended or deleted person reads nothing;
- an end user reads a ticket they requested or are CC'd on, and the tickets of an organization that shares them, but
  only once the ticket has a public comment;
- a published Help Center article with no user segment is everyone's; a segmented one belongs to its segment.

The connector's scope is part of the rules: tickets that are not deleted, the files of their public comments (an
inline image is embedded in the comment instead), published unsegmented articles and their files. Internal notes and
their files stay in Zendesk by design: a ticket is one record, readable by its requester too.

Differences: MISSING, STALE, ORPHAN (a live record of something gone or out of scope that nobody can open), DUPLICATE,
PARENT (another group or section than Zendesk's), UNSETTLED (opening answered neither 200 nor a refusal),
`LEAK:<kind>`, `DENIED:<kind>`, SIM_UNMODELED and SIM_SPEC fail a test, except the two in `KNOWN_GAPS`:

- `DENIED:segmented-article`: segment members cannot open segmented articles, which the connector does not sync.
  TC-ZDSIM-ACL-007 pins it with a strict xfail; remove the entry when the connector syncs them.
- `DENIED:public-article-gate`: Zendesk shows a public article to anyone; a PipesHub team connector shows its records
  only to the people it registers (docs/connectors/06-permissions.md). The connector lists agents and admins only and
  reaches an end user through the tickets of theirs it syncs, so a person with no Zendesk account, a deleted one, a
  suspended end user and an end user none of whose tickets is synced (a group or date filter leaves them all out) do
  not open public articles. By design of the product and of the connector's scope.

A sync whose reads were refused or kept failing must not report `succeeded` and must leave every record and grant as
it was (`assert_holdings_kept`); the next sync must match Zendesk. A fault that never fired fails the test. The
suite's faults match Zendesk's own paths only (`^/api/v2/`, `^/oauth/`), so a fault file shared with other simulators
keeps theirs.

## Cases

Each test file's docstring lists its cases with what each guards: TC-ZDSIM-ACL (who opens what, access taken away and
given with no ticket changing, custom roles, reused addresses, segmented articles), TC-ZDSIM-SYNC (incremental ticket
and Help Center changes, merged tickets, full resync, paging, a change between export pages, links to deleted tickets,
unicode and large items), TC-ZDSIM-FLT and -IDX (group and date filters, manual indexing, indexing switches) and
TC-ZDSIM-FAIL (revoked token, an agent's token, the export rate limit, a failing export, transient faults, a bad
cursor, no Help Center). They are the stories of the simulator harness's scenarios (connectors-simulator
`harness/zendesk/scenarios.py`) told through the deployed product.

## Not covered here

Help Center permission groups (they govern who may edit an article, not who may read it, and the simulator does not
model them), article comments, the OAuth sign-in page (the connector starts with a pre-registered token), token
refresh and rotation (the injected credentials carry no refresh token), and the generated, preset-sized account
(the people the stack pins into it are probed by hand, not by this suite).

## Cost

About 40 minutes per graph database for the 28 cases on a busy shared stack (each test syncs a fresh connector and
has 21 people open every record; most take one to four minutes), which with its shard's other suites fits one nightly shard
(`connectors-1`).
