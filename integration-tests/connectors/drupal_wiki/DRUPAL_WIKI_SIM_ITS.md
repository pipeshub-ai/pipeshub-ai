# Drupal Wiki connector against the Drupal Wiki simulator: integration tests

The `drupal_wiki_sim` suite (`drupal_wiki_sim_*_test.py`, marker `drupal_wiki_sim`) runs the real PipesHub stack against
the connectors-simulator's Drupal Wiki simulator (`connsim serve drupalwiki`), so it can create the cases a shared wiki
cannot: private spaces with user and group roles, spaces of every type and access status, shares, disabled users and
users with no email, a wiki that refuses the internal GraphQL queries (Drupal Wiki 8.44), the switches for what the
vendor's documentation leaves open, a redirected download, and faults on every endpoint the sync calls.

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes: its
[prerequisites](../../README.md#prerequisites) and the PipesHub login, organization, admin account and graph
database settings in its [environment variables](../../README.md#environment-variables-reference). Then:

The stack reads `SECRET_KEY` from `deployment/docker-compose/integration/.env`: copy `integration/env.template` there and set the value `.env.local` has.

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.drupal-wiki-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/drupal_wiki_sim.env; set +a
pytest -m drupal_wiki_sim -v
```

The `drupal-wiki-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at a commit with `connsim/sources/drupalwiki`). It serves its seed wiki and holds no secret; the token is
its default `pat:dash`. The connector reaches it as `http://drupal-wiki-sim.internal` (a private address, allowed for a
self-hosted source unless PIPESHUB_BLOCK_PRIVATE_ADDRESSES is on); the tests drive its control API on `127.0.0.1:8108`.

## How a test decides

`sim_world.py`: each test puts the seed wiki back (`POST /_sim/reset`, with the knobs it names), creates a connector,
syncs, changes the wiki (`POST /_sim/drupalwiki/mutate`), syncs again. After a sync the simulator's oracle
(`GET /_sim/drupalwiki/expected`, computed from its tables, never through its routes) says which spaces, pages and
attachments a correct sync holds, where each sits and who may read it, and PipesHub's permission query
(`filter_accessible_record_ids`, what search relies on) is asked, for each of nine people, which records of the
connector they may read: five seed users (one disabled), three the tests add, and one person with a PipesHub account
and none in the wiki. The rules encoded are the wiki's, not the connector's:

- a page is read by whoever may read its home space, and by whoever may read a space it is shared into;
- an open space (anonymous or authenticated) is read by every enabled user; a private one by the holders of any role on
  it, directly or through a group; a disabled user reads nothing;
- every space the token lists is part of a sync. The oracle knows content spaces only (basic, container, corporate blog
  and news), so `sim_world.py` adds the others (`OtherSpace`): the system space and the news drafts follow the rule
  above; the trash, a personal workspace and the desktop are read by their members alone, also when the wiki reports
  them as open (handbook nodes 226 and 460).

MISSING, STALE, DUPLICATE, PARENT, MISSING-GROUP, STALE-GROUP, `LEAK:<rule>`, `DENIED:<rule>` and SIM_UNMODELED fail a
test. A difference an open pull request fixes can be named, narrowed to its exact case, in `KNOWN_GAPS` (sim_world.py) or
in a call's `known=`, whose call fails once the gap no longer shows; there is none now. Three cases without a pull request
are strict `xfail`s in the variants file. A space that is gone counts as gone once its record group is marked
`isDeletedAtSource`: the node stays until the trash is purged.

A sync whose reads were refused or failed must not report `succeeded`, must leave every record and every grant as it was,
and must give nobody a read the wiki does not (`assert_kept_not_overshared`); the next sync must match the wiki. A fault
that never fired fails the test. A refusal is different, because nobody can then be shown to have access: when the wiki
refuses the member query, private pages stay stored and nobody reads them (TC-DWSIM-VAR-001 and -002), and when it
refuses one group (403), that group gives no read (TC-DWSIM-FAIL-001). Access returns once the wiki answers. `integration-tests/unit/test_drupal_wiki_sim_compare.py` runs the comparison on a small
hand-written oracle, with a planted over-share, a missing grant, a missing, stale, duplicated and misfiled record each
required to be caught.

## Cases

Each test file's docstring lists its cases (TC-DWSIM-ACL, -AUTH, -CONT, -DEL, -FAIL, -FLT, -LIFE, -SEC, -SYNC, -VAR).

## Not covered here

Attachments
with no `fileName` exist only in the simulator's generated worlds, which this suite does not start. The wiki's
write API, webhooks and page locks are not used by the connector.
