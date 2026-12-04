# GitHub Teams connector against the GitHub simulator: integration tests

The `github_teams_sim` suite (`github_teams_sim_*_test.py`, marker `github_teams_sim`) runs the real PipesHub stack
against the connectors-simulator's GitHub simulator (`connsim serve github`), so it can create the cases a shared
GitHub organisation cannot: every way of reaching a repository (owners, nested teams, direct grants, the base
permission, the security manager role, outside collaborators with and without a public e-mail, pending invitations,
two accounts behind one address), private, internal, public and archived repositories, e-mail changes under one
account id, faults and rate limits. The live `github_teams` suite (`github_teams_integration_test.py`) keeps running
against a real organisation.

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes. Then:

```bash
cd deployment/docker-compose
integration/github-sim/make-certs.sh "$PWD/github-sim-tls"
export GITHUB_SIM_TLS_DIR=$PWD/github-sim-tls
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.github-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/github_teams_sim.env; set +a
pytest -m github_teams_sim -v
```

The `github-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at a commit with the `set_user`, `set_org_role` and `invite_member` operations and `id_base`). The
connector calls GitHub's fixed hosts over HTTPS, so `github-tls` answers `api.github.com` and `github.com` for the
whole stack with a certificate from a CA made for the run: no suite that needs the real GitHub can share the stack.
The tests drive the simulator's control API on `127.0.0.1:8119`.

## How a test decides

`sim_world.py`: each test loads an organisation (`sim_instances.py`), creates a connector for its repositories,
syncs, changes the organisation and syncs again. Then every probed person (seventeen PipesHub accounts and the
suite's admin, who created the connector) opens every record of the connector, and that must match the simulator's
oracle: LEAK, DENIED, MISSING, STALE, DUPLICATE, UNSETTLED, and any request the simulator does not model, fail the
test. A fault that never fired fails the test too.

Who should open what follows GitHub's rules and two product decisions, both in the `sim_world.py` docstring: a
public repository's records are open to the whole PipesHub organisation, and a person is tied to an account by the
address the connector can learn for it (an organisation member's verified-domain e-mail, else the public profile
e-mail). An outside collaborator whose e-mail is private is tied to no one: GitHub gives the connector no way to
find it, so that person sees only public records (and must never see more).

## Cases

| ID | What it guards | File |
| --- | --- | --- |
| TC-GHSIM-ACL-001 | First sync: every way of access, private, internal, public and archived repositories | `github_teams_sim_access_test.py` |
| TC-GHSIM-ACL-002 | Team membership granted and revoked, a child team moved under another parent | same |
| TC-GHSIM-ACL-003 | A direct grant added, an outside collaborator removed, a member removed from the organisation | same |
| TC-GHSIM-ACL-004 | The base permission raised to read and back to none | same |
| TC-GHSIM-ACL-005 | Visibility changes: private to internal, internal to private, public to private | same |
| TC-GHSIM-ACL-006 | A pending invitation accepted | same |
| TC-GHSIM-ACL-007 | The security manager role removed | same |
| TC-GHSIM-ACL-008 | An account's e-mail changes under the same GitHub id (strict xfail: known bug) | same |
| TC-GHSIM-ACL-009 | Two accounts behind one address keep their grants over several syncs (strict xfail: known bug) | same |
| TC-GHSIM-SYNC-001 | Issue, pull request and file changes on one incremental sync; edited items keep their records | `github_teams_sim_sync_test.py` |
| TC-GHSIM-SYNC-002 | A deleted issue and a merged pull request | same |
| TC-GHSIM-SYNC-003 | A renamed repository keeps its records and access | same |
| TC-GHSIM-SYNC-004 | A deleted repository's records go, and come back when it is restored | same |
| TC-GHSIM-SYNC-005 | Full resync: same ids, deleted items gone, issues the incremental sync could not see picked up | same |
| TC-GHSIM-SYNC-006 | Archiving and unarchiving change no access | same |
| TC-GHSIM-FILT-001 | Repository filter narrowed and widened | `github_teams_sim_filter_test.py` |
| TC-GHSIM-FILT-002 | Branch filter | same |
| TC-GHSIM-FILT-003 | Exclude paths | same |
| TC-GHSIM-FILT-004 | "Updated since" window | same |
| TC-GHSIM-IDX-001 | Issue indexing off: synced, not indexed | same |
| TC-GHSIM-IDX-002 | Manual indexing: synced unindexed, indexed when asked | same |
| TC-GHSIM-EDGE-001 | Two 503s on a listing are retried | `github_teams_sim_edge_test.py` |
| TC-GHSIM-EDGE-002 | A listing that keeps failing removes nothing | same |
| TC-GHSIM-EDGE-003 | A secondary rate limit is waited out | same |
| TC-GHSIM-EDGE-004 | More issues than one page, odd titles | same |
| TC-GHSIM-EDGE-005 | A renamed account keeps its access | same |
| TC-GHSIM-EDGE-006 | A revoked token fails the sync and removes nothing | same |

## Not covered here

The organisation filter (it only narrows the people the connector reads; repositories are chosen by the required
repository filter), OAuth sign-in, uploads and attachments, and GitHub Enterprise's suspended users: the simulator's
harness (connectors-simulator `harness/github/`) covers the first three in-process with the real connector.
