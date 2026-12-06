# pyright: ignore-file

"""
GitLab Personal on the simulator
================================

The signed-in account is the instance's ``admin``, whose address is the PipesHub admin's; the connector's creator is
an ordinary member (personal_sim.py), so neither the PipesHub admin nor any member of the project may read anything.
The creator reads what the account reads of ``acme/widgets``.

  TC-GLPSIM-001  First sync: the creator alone reads; members at every role, the admin and strangers read nothing
  TC-GLPSIM-002  Incremental: new issue, rename, new commit (content), delete, a member removed, a member added
  TC-GLPSIM-003  Full resync: same record ids, a new issue picked up, a deleted one gone
  TC-GLPSIM-004  Sync filters: exclude paths, the exclusion cleared, another repository (the old one's records may
                 stay stored, but nobody may reach them). GitLab Personal has no date filters
  TC-GLPSIM-005  Manual indexing, then one record indexed on demand
  TC-GLPSIM-006  503 and 429 on listings: nothing lost, nothing leaked

``gitlab_sim_personal_test.py`` (admin as creator) stays as it is.
"""

from __future__ import annotations

import pytest
from connectors.gitlab.sim_instances import PEOPLE, base_instance
from connectors.gitlab.sim_world import (  # noqa: F401 - gitlab_sim is a fixture
    CONNECTOR_URL,
    GitLabSim,
    Scope,
    fault,
    gitlab_sim,
    norm,
    sync_filters,
    wanted_records,
)
from connectors.personal_sim import (
    CREATOR,
    PersonalConnector,
    personal,  # noqa: F401 - fixture
    succeeded,
)
from helper.oauth_token_helper import inject_access_token

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session"), pytest.mark.gitlab_sim, pytest.mark.gitlab_personal_sim]

PROJECT = "acme/widgets"
HELPERS = "/acme/widgets/-/blob/HEAD/src/util/helpers.py"


def filters(**values: object) -> dict:
    return sync_filters(PROJECT, **values)["sync"]["values"]


def ops(sim: GitLabSim, *changes: dict) -> None:
    # GitLab's clock moves between a run and a change, and before the next run, as on a real instance.
    sim.g("POST", "/ops", [{"op": "advance", "seconds": 60}, *changes, {"op": "advance", "seconds": 180}])


async def check(p: PersonalConnector, sim: GitLabSim, label: str, exclude: set[str] = frozenset(),
                project: str = PROJECT, unlinked_ok: bool = False) -> None:
    want = set(wanted_records(sim.expected(), Scope(projects=[project], exclude=set(exclude))))
    await p.assert_owner_only(label, want, norm=norm, unlinked_ok=unlinked_ok)


async def start(p: PersonalConnector, sim: GitLabSim, *, sync: dict | None = None) -> str | None:
    loaded = sim.load(base_instance())
    p.probe(PEOPLE)
    app = p.oauth_app("GitLab Personal", {"clientId": "gitlab-sim-client", "clientSecret": "gitlab-sim-secret",
                                          "instanceUrl": CONNECTOR_URL})
    p.create("GitLab Personal", {"oauthConfigId": app, "instanceUrl": CONNECTOR_URL}, sync=sync or filters())
    inject_access_token(p.connector_id, loaded["tokens"]["oa"])
    return await p.enable()


async def test_tc_glpsim_001_creator_only(personal: PersonalConnector, gitlab_sim: GitLabSim) -> None:  # noqa: F811
    assert succeeded(await start(personal, gitlab_sim))
    await check(personal, gitlab_sim, "first sync")
    readme = (await personal.by_ext(norm))["/acme/widgets/-/blob/HEAD/README.md"]
    assert b"widgets" in personal.assert_hidden(readme["id"])


async def test_tc_glpsim_002_incremental(personal: PersonalConnector, gitlab_sim: GitLabSim) -> None:  # noqa: F811
    p, sim = personal, gitlab_sim
    assert succeeded(await start(p, sim))
    before = await p.by_ext(norm)
    ops(sim, {"op": "add_issue", "project": "widgets", "title": "Added later ✓ ünïcode", "author": "gus"},
        {"op": "set_issue", "issue": "open", "title": "Open issue renamed"},
        {"op": "commit", "project": "widgets", "files": {"README.md": "# widgets v2\n", "src/extra.py": "y = 2\n"}},
        {"op": "set_member", "project": "widgets", "user": "dev", "level": None},
        {"op": "set_member", "project": "widgets", "user": "olga", "level": 40})
    assert succeeded(await p.sync())
    await check(p, sim, "after an add, a rename, a commit and member changes")
    after = await p.by_ext(norm)
    renamed = [e for e, r in after.items() if "Open issue renamed" in str(r["name"])]
    assert renamed and after[renamed[0]]["id"] == before[renamed[0]]["id"], "the rename lost the record"
    readme = after["/acme/widgets/-/blob/HEAD/README.md"]
    assert b"v2" in p.content(CREATOR, readme["id"]).content
    ops(sim, {"op": "delete_issue", "issue": "closed"})
    assert succeeded(await p.sync())
    await check(p, sim, "after a delete")


async def test_tc_glpsim_003_full_resync(personal: PersonalConnector, gitlab_sim: GitLabSim) -> None:  # noqa: F811
    p, sim = personal, gitlab_sim
    assert succeeded(await start(p, sim))
    before = await p.by_ext(norm)
    ops(sim, {"op": "add_issue", "project": "widgets", "title": "Never seen", "author": "dev"},
        {"op": "delete_issue", "issue": "closed"})
    assert succeeded(await p.sync(full=True))
    await check(p, sim, "after a full resync")
    after = await p.by_ext(norm)
    assert set(before) - set(after) and set(after) - set(before)
    changed = [e for e in set(before) & set(after) if before[e]["id"] != after[e]["id"]]
    assert not changed, f"a full resync changed record ids: {changed}"


async def test_tc_glpsim_004_filters(personal: PersonalConnector, gitlab_sim: GitLabSim) -> None:  # noqa: F811
    p, sim = personal, gitlab_sim
    excluded = filters(exclude_paths={"operator": "in", "type": "list", "value": ["src/util/"]})
    assert succeeded(await start(p, sim, sync=excluded))
    await check(p, sim, "src/util/ excluded", {HELPERS})
    assert succeeded(await p.change_filters(sync=filters()))
    await check(p, sim, "the exclusion cleared")
    # Another repository: the first one's records go, the new one's arrive. GitLab Personal has no date filters.
    other = sync_filters("acme/oss")["sync"]["values"]
    assert succeeded(await p.change_filters(sync=other))
    await check(p, sim, "the oss repository instead", project="acme/oss", unlinked_ok=True)


async def test_tc_glpsim_005_manual_indexing(personal: PersonalConnector, gitlab_sim: GitLabSim) -> None:  # noqa: F811
    assert succeeded(await start(personal, gitlab_sim))
    await personal.assert_manual_indexing(norm, record_type="TICKET")


async def test_tc_glpsim_006_faults(personal: PersonalConnector, gitlab_sim: GitLabSim) -> None:  # noqa: F811
    p, sim = personal, gitlab_sim
    assert succeeded(await start(p, sim))
    held = set(await p.by_ext(norm))
    ops(sim, {"op": "add_issue", "project": "widgets", "title": "During faults", "author": "dev"})
    sim.call("PUT", "/_sim/faults", {"enabled": True, "rules": [
        fault(r"^/api/v4/projects/\d+/issues$", 503, first_n=1),
        fault(r"^/api/v4/projects/\d+/merge_requests$", 429, first_n=1)]})
    outcome = await p.sync()
    fired = sim.call("GET", "/_sim/faults/log")
    sim.call("DELETE", "/_sim/faults")
    assert fired, "no fault was served"
    assert held <= set(await p.by_ext(norm)), f"records lost under faults (outcome {outcome})"
    assert succeeded(await p.sync())
    await check(p, sim, "after the faults")
