"""Worlds for the stubs a browse of a declared group opens only because the batch check admits them as a start, beside DECLMEMBERSTUB.

Each shares DECLMEMBERSTUB's skeleton: p (STRICT) under A, g (OPEN, granted: a seed no walk from the App reaches) under p, x (STRICT,
RECORD_GROUP_LEVEL, unreadable) under A, d (OPEN, RECORD_GROUP_LEVEL, granted) under g. They are outside KH_WORLDS: Neo4j's legacy browse does not
list such a stub (docs/knowledge-hub-browse.md), so they are checked by tests that pin legacy's answer, not by the golden-world run.
"""

from __future__ import annotations

import yaml

from .scenario import World, world_from_data

SKEL = """
  - {id: A, kind: app, app_type: DRIVE}
  - {id: p, kind: group, connector: A, rule: STRICT, parents: [A], belongs: [A]}
  - {id: g, kind: group, connector: A, rule: OPEN, parents: [p], belongs: [A]%s}
  - {id: x, kind: group, connector: A, rule: STRICT, model: RECORD_GROUP_LEVEL, parents: [A], belongs: [A]}
  - {id: d, kind: group, connector: A, rule: OPEN, model: RECORD_GROUP_LEVEL, parents: [g], inherits: [g], belongs: [g]%s}
"""


def stub_world(extra: str, *, g: str = "", d: str = "", principals: str = "[{id: u}]", grants: str = "[[u, g], [u, d]]", gates: str = "[[u, A]]") -> World:
    return world_from_data(yaml.safe_load(f"principals: {principals}\nnodes:{SKEL % (g, d)}{extra}grants: {grants}\ngates: {gates}\n"))


# the stub the check admits, but every real child below it is hidden (belongs to x): d lists nothing, s is no way in
HIDDENKIDS = stub_world("""  - {id: s, kind: record, connector: A, rule: OPEN, placeholder: true, parents: [d], inherits: [d], belongs: [x]}
  - {id: r, kind: record, connector: A, rule: RESTRICTED, parents: [s], belongs: [x]}
""")
# DECLMEMBERSTUB with d hiding its children (navigation hides s)
HIDEGROUP = stub_world("""  - {id: s, kind: record, connector: A, rule: OPEN, placeholder: true, parents: [d], inherits: [d], belongs: [x]}
  - {id: r, kind: record, connector: A, rule: RESTRICTED, parents: [s], belongs: [d]}
""", d=", hide_children: true")
# DECLMEMBERSTUB with g (above d) hiding its children
HIDEABOVE = stub_world("""  - {id: s, kind: record, connector: A, rule: OPEN, placeholder: true, parents: [d], inherits: [d], belongs: [x]}
  - {id: r, kind: record, connector: A, rule: RESTRICTED, parents: [s], belongs: [d]}
""", g=", hide_children: true")
# the stub is deleted
DELSTUB = stub_world("""  - {id: s, kind: record, connector: A, rule: OPEN, placeholder: true, deleted: true, parents: [d], inherits: [d], belongs: [x]}
  - {id: r, kind: record, connector: A, rule: RESTRICTED, parents: [s], belongs: [d]}
""")
# the stub is also a child of a readable group k under the App (a walk from the App reaches it): one row, not two
TWOPARENTS = stub_world("""  - {id: k, kind: group, connector: A, rule: OPEN, parents: [A], belongs: [A]}
  - {id: s, kind: record, connector: A, rule: OPEN, placeholder: true, parents: [d, k], inherits: [d], belongs: [x]}
  - {id: r, kind: record, connector: A, rule: RESTRICTED, parents: [s], belongs: [d]}
""", grants="[[u, g], [u, d], [u, k]]")
# a chain of two unreached stubs over the member
STUBCHAIN = stub_world("""  - {id: s1, kind: record, connector: A, rule: OPEN, placeholder: true, parents: [d], inherits: [d], belongs: [x]}
  - {id: s2, kind: record, connector: A, rule: OPEN, placeholder: true, parents: [s1], inherits: [s1], belongs: [x]}
  - {id: r, kind: record, connector: A, rule: RESTRICTED, parents: [s2], belongs: [d]}
""")
# a stub the check refuses as a start (RESTRICTED, no grant), over a member of d
REFUSEDSTUB = stub_world("""  - {id: s, kind: record, connector: A, rule: RESTRICTED, placeholder: true, parents: [d], belongs: [x]}
  - {id: r, kind: record, connector: A, rule: RESTRICTED, parents: [s], belongs: [d]}
""")
# second users: v holds g only, w holds d only, z holds nothing; the stub inherits from y, granted to u alone
TWOUSERS = stub_world("""  - {id: y, kind: group, connector: A, rule: OPEN, model: RECORD_GROUP_LEVEL, parents: [x], belongs: [x]}
  - {id: s, kind: record, connector: A, rule: OPEN, placeholder: true, parents: [d], inherits: [y], belongs: [x]}
  - {id: r, kind: record, connector: A, rule: RESTRICTED, parents: [s], belongs: [d]}
  - {id: s2, kind: record, connector: A, rule: OPEN, placeholder: true, parents: [d], inherits: [d], belongs: [x]}
  - {id: r2, kind: record, connector: A, rule: RESTRICTED, parents: [s2], belongs: [d]}
""", principals="[{id: u}, {id: v}, {id: w}, {id: z}]", grants="[[u, g], [u, d], [u, y], [v, g], [w, d], [v, d]]",
    gates="[[u, A], [v, A], [w, A], [z, A]]")
# a stub of another connector B hangs under d (read by its own connector's rules: no row of A)
FOREIGNSTUB = world_from_data(yaml.safe_load(f"""principals: [{{id: u}}]
nodes:{SKEL % ("", "")}  - {{id: B, kind: app, app_type: DRIVE}}
  - {{id: s, kind: record, connector: B, rule: OPEN, placeholder: true, parents: [d], inherits: [d], belongs: [B]}}
  - {{id: r, kind: record, connector: A, rule: RESTRICTED, parents: [s], belongs: [d]}}
grants: [[u, g], [u, d]]
gates: [[u, A], [u, B]]
"""))


def many_stubs(n: int, members: set[int]) -> World:
    """d with ``n`` stubs s000.. each over one record, a member of d for the indexes in ``members`` and hidden (belongs to x) otherwise."""
    extra = "".join(
        f"  - {{id: s{i:04d}, kind: record, connector: A, rule: OPEN, placeholder: true, parents: [d], inherits: [d], belongs: [x]}}\n"
        f"  - {{id: r{i:04d}, kind: record, connector: A, rule: RESTRICTED, parents: [s{i:04d}], belongs: [{'d' if i in members else 'x'}]}}\n"
        for i in range(n))
    return stub_world(extra)


MANY10 = many_stubs(10, {1, 4, 8, 9})
WORLDS = {"hiddenkids": HIDDENKIDS, "hidegroup": HIDEGROUP, "hideabove": HIDEABOVE, "delstub": DELSTUB, "twoparents": TWOPARENTS,
          "stubchain": STUBCHAIN, "refusedstub": REFUSEDSTUB, "twousers": TWOUSERS, "foreignstub": FOREIGNSTUB, "many10": MANY10}


def stub_undecided_world(n: int) -> World:
    """A stub s under the declared group d (DECLMEMBERSTUB's shape) over ``n`` records, each a member of d: the browse rules leave them undecided and
    the batch check admits them; opening s lists all of them."""
    kids = "".join(f"  - {{id: r{i:04d}, kind: record, connector: A, rule: RESTRICTED, parents: [s], belongs: [d]}}\n" for i in range(n))
    return stub_world("  - {id: s, kind: record, connector: A, rule: OPEN, placeholder: true, parents: [d], inherits: [d], belongs: [x]}\n" + kids)
