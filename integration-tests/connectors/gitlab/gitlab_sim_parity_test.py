# pyright: ignore-file

"""
GitLab on the simulator – many people at once, and what the shared live instance showed
=======================================================================================

  TC-GLSIM-ACL-011  sixteen people, one project: every kind of GitLab person (owner and maintainer through the group,
                    developer, reporter, planner, guest, a group shared in at Reporter, Minimal Access on the group,
                    blocked, deactivated, awaiting, an external member, an instance administrator and an auditor, two
                    PipesHub people who are not on GitLab) reads in PipesHub exactly what GitLab lets them read, after
                    the first sync and after one incremental sync that moves several of them at once. The administrator
                    and the auditor may be refused what GitLab shows them (TC-GLSIM-ACL-008, a known gap), never more.
  TC-GLSIM-SYNC-013 strict gap: an issue and a merge request that have the same id (GitLab numbers them in two
                    sequences) are two records. The connector keys both by the bare id, so one replaces the other.
  TC-GLSIM-SYNC-014 an image upload linked from an issue has no file record: the connector embeds it in the issue's
                    text (a data URI), and the issue's readers read it there. A non-image upload beside it keeps its
                    record.

  TC-GLSIM-ACL-012  a member whose e-mail GitLab hides (no public e-mail): with the sync account's token PipesHub cannot
                    match her to a person, so she is refused (never shown more) and nobody else changes; with an
                    instance administrator's token GitLab shows her address and she reads what GitLab lets her read.
  TC-GLSIM-SYNC-015 the sync account has a PipesHub login of its own and someone else set the connector up: both read
                    what the account reads, after the first sync and after a full sync.
  TC-GLSIM-SYNC-016 the token moves from a developer's (or an instance administrator's) account to the sync account:
                    after a full sync everyone equals GitLab and the sync account's own login reads its records.

TC-GLSIM-SYNC-013 and -014 are the two causes, beside the four folders the knowledge hub counts apart and an upload
linked only from an internal note, of the 62-of-69 gap a person saw on a generated instance (GITLAB_SIM_ITS.md).
"""

import base64
import logging

import pytest

from connectors.gitlab.sim_instances import (
    DOMAIN,
    PEOPLE,
    SYNC_EMAIL,
    _user,
    base_instance,
    email_of,
    with_instance_admins,
)
from connectors.gitlab.sim_world import KNOWN_GAPS, GitLabWorld, succeeded
from helper.oauth_token_helper import inject_access_token

logger = logging.getLogger("gitlab-sim")

# A 1x1 PNG.
PNG = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")).decode()
# The ids the collision case gives an issue and a merge request (far from the simulator's own counter).
SHARED_ID = 7_000_001
# The instance administrator and the auditor: refused what GitLab shows them (TC-GLSIM-ACL-008, a known gap).
ADMINS = {email_of("root"), email_of("audit")}


def many_people() -> dict:
    """The base instance with every kind of person in it (see TC-GLSIM-ACL-011)."""
    doc = with_instance_admins(base_instance())
    doc["users"] += [_user("mini"), _user("gone", state="deactivated")]
    for u in doc["users"]:
        if u["username"] == "ext":
            u["external"] = True
    acme = next(g for g in doc["groups"] if g["key"] == "acme")
    acme["members"]["mini"] = "minimal"
    widgets = next(p for p in doc["projects"] if p["key"] == "widgets")
    widgets["members"].update({"gone": "developer", "ext": "reporter"})
    widgets["shared_with"] = {"platform": "reporter"}     # olga, a Guest of platform, reads through the share (capped)
    return doc


@pytest.mark.integration
@pytest.mark.gitlab_sim
@pytest.mark.asyncio(loop_scope="session")
class TestGitLabSimParity:

    async def test_tc_glsim_acl_011_sixteen_people(self, gitlab_world: GitLabWorld) -> None:
        w = gitlab_world
        assert succeeded(await w.start(many_people()))
        probed = set(w.people)
        assert len(set(w.people)) >= 16 and set(PEOPLE) <= set(w.people), sorted(w.people)

        async def parity(label: str) -> dict[str, tuple[int, int]]:
            # The administrator and the auditor may be refused (ACL-008), never shown more than GitLab shows them.
            problems = [p for p in await w.differences() if p["type"] not in KNOWN_GAPS
                        and not (p.get("user") in ADMINS and p["type"].startswith("DENIED"))]
            assert not problems, f"{label}: {len(problems)} difference(s): {problems[:25]}"
            snap = await w.snapshot()
            readers = {u["email"].lower(): u["username"] for u in snap.expected["users"]}
            wanted = [r for r in snap.expected["records"] if r["project"] == w.key("widgets")]
            # person -> (PipesHub reads, GitLab lets them read in the project): equal unless a known gap explains it
            table = {e: (len(snap.readable[e]), sum(1 for r in wanted if readers.get(e.lower()) in r["readers"]))
                     for e in sorted(probed)}
            logger.info("%s, person: (PipesHub reads, GitLab lets them read): %s", label, table)
            return table

        first = await parity("sixteen people after the first sync")
        readers = {e for e, (n, _) in first.items() if n}
        assert {email_of(u) for u in ("admin", "maya", "dev", "rita", "pat", "gus", "olga", "ext")} <= readers, first
        assert not readers & ({email_of(u) for u in ("mini", "gone", "blocked", "nina")} | {f"gl-nobody@{DOMAIN}"}), first
        w.ops({"op": "set_member", "group": "acme", "user": "mini", "level": "reporter"},
              {"op": "set_user", "user": "gone", "state": "active"},
              {"op": "set_user", "user": "ext", "state": "blocked"},
              {"op": "share", "project": "widgets", "with_group": "platform", "cap": None},
              {"op": "set_issue", "issue": "conf", "assignees": ["olga"]})
        assert succeeded(await w.sync()), "the incremental sync did not succeed"
        after = await parity("sixteen people after one incremental sync")
        moved = {e for e in probed if first[e] != after[e]}
        assert {email_of(u) for u in ("mini", "gone", "ext")} <= moved, (first, after)

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
        "an issue and a merge request with the same id are one record: both are keyed by the bare id "
        "(backend/python/app/connectors/sources/gitlab/issues.py:232, merge_requests.py:218); no open PR"))
    async def test_tc_glsim_sync_013_issue_and_merge_request_with_one_id(self, gitlab_world: GitLabWorld) -> None:
        doc = base_instance()
        widgets = next(p for p in doc["projects"] if p["key"] == "widgets")
        widgets["issues"].append({"key": "same_i", "title": "Issue sharing an id", "author": "dev", "id": SHARED_ID})
        widgets["mrs"].append({"key": "same_m", "title": "Merge request sharing an id", "author": "dev", "id": SHARED_ID})
        w = gitlab_world
        assert succeeded(await w.start(doc))
        if not w.key("same_i") == w.key("same_m") == SHARED_ID:
            pytest.fail("the simulator does not take a scenario's issue and merge request ids (connectors-simulator "
                        "too old for this case), so it proves nothing")
        names = {r["recordName"] for r in await w.records()}
        assert {"Issue sharing an id", "Merge request sharing an id"} <= names, \
            f"one of the issue and the merge request sharing id {SHARED_ID} has no record: {sorted(names)}"
        await w.assert_matches_source("an issue and a merge request with one id", settle=False)

    async def test_tc_glsim_sync_014_image_upload_is_embedded(self, gitlab_world: GitLabWorld) -> None:
        doc = base_instance()
        widgets = next(p for p in doc["projects"] if p["key"] == "widgets")
        widgets["uploads"] += [{"key": "pic", "filename": "pic.png", "base64": PNG},
                               {"key": "log", "filename": "build.log", "text": "a log"}]
        widgets["issues"].append({"key": "img", "title": "Issue with a picture", "author": "dev",
                                  "description": "see ![pic]({{upload:pic}}) and [log]({{upload:log}})"})
        w = gitlab_world
        assert succeeded(await w.start(doc))
        await w.assert_matches_source("an image and a log linked from an issue")
        records = await w.records()
        names = {r["recordName"] for r in records}
        assert "build.log" in names and "pic.png" not in names, sorted(names)
        issue = next(r for r in records if r["recordName"] == "Issue with a picture")
        assert b"data:image/png;base64," in w.stream(issue["id"]), "the image is not embedded in the issue's text"

    async def test_tc_glsim_sync_015_sync_account_with_a_login_of_its_own(self, gitlab_world: GitLabWorld) -> None:
        doc = base_instance()
        for u in doc["users"]:
            if u["username"] == "admin":
                u["email"] = email_of("late")       # the sync account's own PipesHub login; the creator is another
        w = gitlab_world

        async def check(label: str) -> None:
            # The creator, no GitLab user now, reads what the account reads by design (TC-GLSIM-SYNC-012).
            problems = [p for p in await w.differences() if p["type"] not in KNOWN_GAPS and p.get("user") != SYNC_EMAIL]
            assert not problems, f"{label}: {len(problems)} difference(s): {problems[:10]}"
            held = await w.holdings()
            assert held[email_of("late")], f"{label}: the sync account's own login reads nothing"
            assert held[SYNC_EMAIL], f"{label}: the creator reads nothing"

        assert succeeded(await w.start(doc))
        await check("first sync")
        assert succeeded(await w.sync(full=True))
        await check("after a full sync")

    @pytest.mark.parametrize("first", ["dev", "root"])
    async def test_tc_glsim_sync_016_token_moved_to_another_account(self, gitlab_world: GitLabWorld, first: str) -> None:
        doc = with_instance_admins(base_instance())
        doc["tokens"].append({"key": "t:root", "user": "root"})
        for u in doc["users"]:
            if u["username"] == "admin":
                u["email"] = email_of("late")       # the sync account's own PipesHub login; the creator is another
        w = gitlab_world

        async def check(label: str) -> None:
            # The creator reads the token's view (SYNC-012); the administrator and the auditor are ACL-008's gap.
            problems = [p for p in await w.differences() if p["type"] not in KNOWN_GAPS and p.get("user") != SYNC_EMAIL
                        and not (p.get("user") in ADMINS and p["type"].startswith("DENIED"))]
            assert not problems, f"{label}: {len(problems)} difference(s): {problems[:10]}"

        assert succeeded(await w.start(doc, token=f"t:{first}"))
        w.scope.sync_user = first
        await check(f"synced with {first}'s token")
        inject_access_token(w.connector_id, w.tokens["sync_account"])
        w.scope.sync_user = "admin"
        assert succeeded(await w.sync(full=True)), "the full sync with the sync account's token did not succeed"
        await check("after the token moved to the sync account")
        held = await w.holdings()
        assert held[email_of("late")], "the sync account's own login reads nothing after the token moved to it"

    @pytest.mark.parametrize("token", ["sync_account", "t:root"])
    async def test_tc_glsim_acl_012_member_who_hides_their_email(self, gitlab_world: GitLabWorld, token: str) -> None:
        doc = with_instance_admins(base_instance())
        doc["tokens"].append({"key": "t:root", "user": "root"})
        for u in doc["users"]:
            if u["username"] == "rita":
                u["public_email"] = ""              # GitLab shows a non-admin token no address for her
        w = gitlab_world
        assert succeeded(await w.start(doc, token=token))
        w.scope.sync_user = "root" if token == "t:root" else "admin"
        problems = [p for p in await w.differences() if p["type"] not in KNOWN_GAPS and p.get("user") != SYNC_EMAIL
                    and not (p.get("user") in ADMINS and p["type"].startswith("DENIED"))]
        rita = {p["type"] for p in problems if p.get("user") == email_of("rita")}
        others = [p for p in problems if p.get("user") != email_of("rita")]
        assert not others, f"{len(others)} difference(s) for people GitLab names: {others[:10]}"
        if token == "t:root":
            assert not rita, f"an administrator's token is shown her address, yet she differs: {rita}"
        else:
            # Nobody can match a member GitLab shows no address for: she is refused, never shown more.
            assert rita and all(t.startswith("DENIED") for t in rita), rita
