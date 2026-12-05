"""Which rows a group that hides its children hides from the knowledge hub: ``kgl.hidden_row``, decided by each row's own ancestors,
against the set form the listing read before it (every row below the connector's hiders, and their members, with no depth bound)
and a model of the rule, on generated hierarchies: chains deeper than one level and than 50, hierarchy links, membership links,
groups below hiders, cycles, hiders of another connector, and another organisation's rows under the same keys."""
from __future__ import annotations

import os
import random
import re
import secrets
from dataclasses import dataclass, field

import asyncpg
import pytest

from app.services.graph_db.postgres.kg import listing as kgl

from .pg_support import new_org

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

# The set form, as the listing read it before each row was decided by its own ancestors: the rows below a hider of the connector $2 by
# the hierarchy (the primary parent and the hierarchy links), and the members (the group, a membership link) of a hider or of a row below one.
SET_FORM = """WITH RECURSIVE hid AS (SELECT sk FROM kg.records WHERE org_id = $1 AND app_sk = $2 AND hide_children),
  seed(sk) AS (
    SELECT c.sk FROM hid h CROSS JOIN LATERAL (SELECT c.sk FROM kg.records c WHERE c.org_id = $1 AND c.parent_sk = h.sk OFFSET 0) c
    UNION SELECT l.child_sk FROM hid h CROSS JOIN LATERAL (SELECT l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = h.sk AND l.kind = 1 OFFSET 0) l),
  below(sk) AS (
    SELECT sk FROM seed
    UNION SELECT x.sk FROM below b CROSS JOIN LATERAL (
      SELECT c.sk FROM kg.records c WHERE c.org_id = $1 AND c.parent_sk = b.sk
      UNION ALL SELECT l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = b.sk AND l.kind = 1) x),
  scope AS (SELECT sk FROM hid UNION SELECT sk FROM below)
SELECT coalesce(array_agg(x.sk), '{}') AS sks FROM (
  SELECT sk FROM below
  UNION SELECT r.sk FROM scope s CROSS JOIN LATERAL (SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.group_sk = s.sk OFFSET 0) r
  UNION SELECT l.child_sk FROM scope s CROSS JOIN LATERAL (SELECT l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = s.sk AND l.kind = 2 OFFSET 0) l) x"""

APPS = (1, 2)
BASE = 1_000


@dataclass
class World:
    rows: dict[int, dict] = field(default_factory=dict)      # sk -> app, parent, group, hide, kind
    links: set[tuple[int, int, int]] = field(default_factory=set)      # (parent, kind, child)


def generate(seed: int, n: int = 160) -> World:
    """A connector pair's rows: groups and records in random trees (a parent among the earlier rows, sometimes a later one: a cycle),
    groups of groups, hierarchy and membership links, a few hiders of either connector, and a chain of 60 levels below a hider."""
    rnd = random.Random(seed)
    w = World()
    sks = [BASE + i for i in range(n)]
    for i, sk in enumerate(sks):
        kind = 2 if rnd.random() < 0.3 else 3
        earlier = sks[:i]
        parent = rnd.choice(earlier) if earlier and rnd.random() < 0.7 else None
        if parent is None and i > 5 and rnd.random() < 0.05:
            parent = rnd.choice(sks[i:])      # a later row, or the row itself: the walk must end on a cycle
        groups = [s for s in earlier if w.rows[s]["kind"] == 2]
        group = rnd.choice(groups) if groups and rnd.random() < 0.5 else None
        w.rows[sk] = {"app": rnd.choice(APPS) if rnd.random() < 0.15 else APPS[0], "parent": parent, "group": group,
                      "hide": rnd.random() < (0.12 if kind == 2 else 0.03), "kind": kind}
    for _ in range(n // 2):
        p, c = rnd.choice(sks), rnd.choice(sks)
        w.links.add((p, rnd.choice((1, 1, 2)), c))
    # a chain of 60 levels under a hider of the first connector, a record at its foot, and a record that belongs to a group at depth 55
    top = BASE + n
    w.rows[top] = {"app": APPS[0], "parent": None, "group": None, "hide": True, "kind": 2}
    for d in range(1, 61):
        w.rows[top + d] = {"app": APPS[0], "parent": top + d - 1, "group": None, "hide": False, "kind": 2 if d < 60 else 3}
    w.rows[top + 61] = {"app": APPS[0], "parent": None, "group": top + 55, "hide": False, "kind": 3}
    return w


def model(w: World, app: int) -> set[int]:
    """The rule as the set form states it, in Python."""
    kids: dict[int, set[int]] = {}
    for sk, r in w.rows.items():
        if r["parent"] is not None:
            kids.setdefault(r["parent"], set()).add(sk)
    for p, k, c in w.links:
        if k == 1:
            kids.setdefault(p, set()).add(c)
    hiders = {sk for sk, r in w.rows.items() if r["hide"] and r["app"] == app}
    below: set[int] = set()
    todo = [c for h in hiders for c in kids.get(h, ())]
    while todo:
        sk = todo.pop()
        if sk not in below:
            below.add(sk)
            todo += kids.get(sk, ())
    scope = hiders | below
    return below | {sk for sk, r in w.rows.items() if r["group"] in scope} | {c for p, k, c in w.links if k == 2 and p in scope}


def local(sql: str) -> str:
    """The statement on this test's own copies of kg.records and kg.links (temporary tables of the same columns): the worlds never reach
    the shared tables, so their statistics, which the listing's plan tests depend on, never see them. The statement reads no other table."""
    out = sql.replace("kg.records", "pg_temp.hr_records").replace("kg.links", "pg_temp.hr_links")
    assert "kg." not in re.sub(r"/\*.*?\*/", "", out), out      # the statement's tag comment names its site, not a table
    return out


async def plant(con: asyncpg.Connection, org: str, w: World) -> None:
    await con.executemany("INSERT INTO pg_temp.hr_records (org_id, sk, coll, id, kind, app_sk, parent_sk, group_sk, hide_children) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
                          [(org, sk, r["kind"], f"n{sk}", r["kind"], r["app"], r["parent"], r["group"], r["hide"]) for sk, r in w.rows.items()])
    await con.executemany("INSERT INTO pg_temp.hr_links (org_id, parent_sk, kind, child_sk) VALUES ($1, $2, $3, $4)", [(org, p, k, c) for p, k, c in w.links])


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6, 7, 8, "fresh"])
async def test_each_row_by_its_ancestors_hides_what_the_set_form_hides(seed: int | str) -> None:
    """Review R3-3 and R3-2: on a generated hierarchy, for each connector, the rows ``hidden_row`` marks are the set form's and the
    model's, at any depth (the chain of 60 levels included), and another organisation's rows under the same keys (its own hiders, the
    same keys hiding nothing in ours) change nothing. ``not_hidden`` with no hider decides nothing hidden."""
    if seed == "fresh":      # a new world on every run; the seed is in every assertion's message
        seed = secrets.randbelow(2**31)
    org, other = new_org(), new_org()
    w = generate(seed)
    foreign = generate(seed + 1)
    for r in foreign.rows.values():      # the other organisation hides where ours does not
        r["hide"] = not r["hide"]
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])      # a missing DSN fails
    planted = con.transaction()      # rolled back: the temporary tables go with it
    await planted.start()
    try:
        await con.execute("CREATE TEMPORARY TABLE hr_records (LIKE kg.records INCLUDING DEFAULTS); CREATE TEMPORARY TABLE hr_links (LIKE kg.links INCLUDING DEFAULTS)")
        await plant(con, org, w)
        await plant(con, other, foreign)
        every = sorted(w.rows)
        for app in APPS:
            marked = {r["sk"] for r in await con.fetch(local(kgl.HIDDEN_OF), org, every, app)}
            listed = {r["sk"] for r in await con.fetch(local(f"SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.sk = ANY($2::bigint[]) AND {kgl.not_hidden('r', '$3')}"),
                                                       org, every, app)}
            set_form = set(await con.fetchval(local(SET_FORM), org, app))
            want = model(w, app)
            assert marked == set_form == want, (seed, app, sorted(marked ^ want), sorted(set_form ^ want))
            assert listed == set(every) - marked, (seed, app)
            assert await con.fetchval(local(kgl.HIDES), org, app) is bool(want), (seed, app)      # the gate that skips the walk: hides anything iff something is hidden
        top = BASE + 160
        assert {top + 60, top + 61} <= {r["sk"] for r in await con.fetch(local(kgl.HIDDEN_OF), org, every, APPS[0])}, seed      # 60 levels down, and a member at 55
        # a connector whose hider has no child or member hides nothing, and the gate says so
        await con.execute("INSERT INTO pg_temp.hr_records (org_id, sk, coll, id, kind, app_sk, hide_children) VALUES ($1, 9999999, 2, 'lone', 2, 3, true)", org)
        assert await con.fetchval(local(kgl.HIDES), org, 3) is False and not await con.fetch(local(kgl.HIDDEN_OF), org, [*every, 9999999], 3), seed
        none = {r["sk"] for r in await con.fetch(local(f"SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.sk = ANY($2::bigint[]) AND {kgl.not_hidden('r', '$3')}"),
                                                 org, every, None)}
        assert none == set(every), seed
    finally:
        await planted.rollback()
        await con.close()
