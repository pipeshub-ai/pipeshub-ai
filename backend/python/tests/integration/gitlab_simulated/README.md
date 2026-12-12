# GitLab connector against a simulated GitLab

The real GitLab connector syncs from a simulated GitLab into a real Neo4j and a real
ArangoDB. Only GitLab, the message broker and the config store are simulated.

- `glsim/`: the simulator. Every request is checked against GitLab's OpenAPI document
  (`specs/openapi_gitlab_subset.json`) and every reply against its schema. A field or
  operation the simulator does not model fails the test that used it.
- `world.py`: one PipesHub org wired to one simulated GitLab. `diff()` compares what each
  user can read in PipesHub (the search permission query) with what GitLab would show them.
- `test_gitlab_sim_*.py`: sync, deletion, access, resilience, security, content, and attacks
  on the fixes.

Run (needs the integration graph stack, see `tests/integration/real_graph.py`):

```bash
docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml up -d
cd backend/python && pytest tests/integration/gitlab_simulated -m "integration and not gitlab_scale_m and not gitlab_scale_l"
GITLAB_SIM_TRASH=1 pytest tests/integration/gitlab_simulated -m "integration and not gitlab_scale_m and not gitlab_scale_l"   # trash on (the product's default) in every test that sets no trash mode of its own
```

A module with `BOTH_TRASH_MODES = True` (deletion, sync counts) runs each test with the trash off and on; a
world of any other test starts with the trash off unless `GITLAB_SIM_TRASH` is set.

CI: `backend-matrix` runs it on both stores (the `gitlab` jobs) on pull requests that touch the connector, its
clients or the platform code under it, and nightly on main. Any skip fails the job; the strict expected failure
does not.

Scale (Neo4j only): `scale.py` builds a deterministic world at S, M or L (`scale.build(gl, "M", seed)`; its
`digest()` covers members, issues, notes, merge requests, code and uploads, and names the world). S runs in the
Neo4j leg (`gitlab · neo4j`). The `gitlab-scale` leg runs M every night and L on Sundays
(or the size given to `workflow_dispatch`); the Sunday run starts no other leg. M is a full sync plus an unchanged
incremental run; L is read by listings only (100,000 issues, an 11,000-commit merge request, 50,000 members).
GitLab's page time is scaled with `Behaviour.latency_s` (a minimum: the simulator's own work
is inside it, and only work longer than it makes the request slower and enters the measurement); the L member read also shortens the connector's operation budget to 120 s
(300 s on the same 0.4 clock). Each case writes `gitlab-scale-<size>.jsonl` (calls per route, wall time,
the simulator's time and the connector's own, longest operation, process peak RSS) to the job summary, and the
Neo4j and scale legs upload it as an artifact.
`scale/budgets.json` limits calls, wall time, the connector's own time and longest operation per run (the L issues
listing's wall time is mostly the simulator's, so its budget is on the connector's own time); there is no memory budget (the RSS
peak covers the whole test process). Known defects the baseline shows are strict expected failures that check the
world digest and the base number, so a different failure is not mistaken for them. The S budgets and the S case's
roughly 90 s assume a runner of its own (a GitHub-hosted one); on a host running other heavy work the case took 125 s.

Where each simulated behaviour comes from (docs, GitLab's source, live checks) is listed
in `SOURCES.md`, with the confidence of each. When the connector starts using a field or
an endpoint the simulator does not model, the test fails as a gap: model it here from
GitLab's docs, and add the source to `SOURCES.md`.
