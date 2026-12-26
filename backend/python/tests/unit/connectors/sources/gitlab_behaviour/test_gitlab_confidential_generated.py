"""Generated worlds for the confidential re-judge and its leaver trim, against an oracle. A fixed list of seeds always
runs (it holds the ones that once exposed an over-removal of a deactivated member's grant), and each run adds fresh
ones, printed so that a failure can be replayed with GITLAB_GENERATED_SEEDS=<seed,...>.

Oracle, after the members change and enough runs for the removal ceiling:
- an author or assignee who no longer reads the project holds no direct grant on the issue and cannot read it;
- an active member who wrote or is assigned it holds their grant;
- a deactivated member keeps a grant they held;
- on an issue the token's account wrote, the grant the token's id may own (owner@) stays.
"""

from __future__ import annotations

import contextlib
import os
import random

import pytest
from gitlab_server_fake import DEVELOPER, GUEST, REPORTER
from gitlab_world import BOB, BOT, CAROL, DAVE, WEB, build_acme

from app.connectors.sources.gitlab.connector import GitLabSyncIncompleteError
from app.models.permission import EntityType, Permission, PermissionType

EXTRA = {6: "erin", 7: "fred", 8: "gina", 9: "hugo", 10: "ivan"}
NO_ADDRESS = {DAVE, 10}  # pseudo-groups
OWNER_STUB = Permission(email="owner@example.com", type=PermissionType.OWNER, entity_type=EntityType.USER)
FIXED_SEEDS = [166784514, 208314900, 291469032, 313731086, *range(1, 17)]
# GITLAB_GENERATED_SEEDS=<seed,...> replaces the list, to replay a seed or to try fresh ones (a random draw at
# collection would differ between xdist workers).
SEEDS = [int(s) for s in os.environ.get("GITLAB_GENERATED_SEEDS", "").split(",") if s] or FIXED_SEEDS


def principal(uid: int) -> str:
    if uid in NO_ADDRESS:
        return f"group:{uid}"
    names = {BOB: "bob", CAROL: "carol", **EXTRA}
    return f"{names[uid]}@example.com"


def grants(db, key: str) -> set[str]:
    return {str(p.email or f"group:{p.external_id}").lower() for p in db.record_permissions.get(key, [])}


async def runs(harness, n: int) -> None:
    for _ in range(n):
        with contextlib.suppress(GitLabSyncIncompleteError):
            await harness.sync()


@pytest.mark.parametrize("seed", SEEDS)
async def test_generated_world_matches_the_oracle(harness, gitlab, db, seed) -> None:
    await check_world(harness, gitlab, db, seed)


async def check_world(harness, gitlab, db, seed) -> None:
    rnd = random.Random(seed)
    build_acme(gitlab)
    for uid, name in EXTRA.items():
        gitlab.add_user(uid, name, email=None if uid in NO_ADDRESS else f"{name}@example.com")
    people = [BOB, CAROL, DAVE, *EXTRA]
    members = gitlab.projects[WEB].members
    for uid in people:
        members[uid] = rnd.choice([GUEST, GUEST, REPORTER, DEVELOPER])
    if rnd.random() < 0.5:
        harness.set_sync_filter("project_ids", "in", ["acme/web"], "select")
    tickets: dict[str, set[int]] = {}
    for iid in range(1, rnd.randint(4, 9)):
        author = rnd.choice([BOT, BOT, *people])
        assignees = rnd.sample(people, rnd.randint(0, 3))
        gitlab.add_issue(WEB, iid, f"secret {iid}", f"2026-09-01T10:{iid:02d}:00Z", confidential=True, author=author,
                         assignees=assignees)
        tickets[str(WEB * 1000 + iid)] = {author, *assignees}
    gitlab.add_issue(WEB, 99, "later", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    for key, ids in tickets.items():
        if BOT in ids:
            db.record_permissions[key].append(OWNER_STUB)
    held_before = {key: grants(db, key) for key in tickets}

    leavers = set(rnd.sample(people, rnd.randint(1, 4)))
    dormant = set(rnd.sample([p for p in people if p not in leavers], rnd.randint(0, 2)))
    for uid in leavers:
        del members[uid]
    for uid in dormant:
        gitlab.users[uid].state = "deactivated"
    await runs(harness, 5)

    problems = []
    for key, ids in tickets.items():
        now = grants(db, key)
        for uid in ids - {BOT}:
            p = principal(uid)
            if uid in leavers:
                if p in now or (not p.startswith("group:") and db.can_read(p, key)):
                    problems.append(f"{key}: leaver {p} keeps it ({sorted(now)})")
            elif uid in dormant:
                if p in held_before[key] and p not in now:
                    problems.append(f"{key}: dormant {p} lost it")
            elif p not in now:
                problems.append(f"{key}: member {p} missing ({sorted(now)})")
        if BOT in ids and "owner@example.com" not in now:
            problems.append(f"{key}: the token id's grant was removed")
    assert not problems, f"seed {seed}: leavers {sorted(leavers)} dormant {sorted(dormant)}: {problems}"
