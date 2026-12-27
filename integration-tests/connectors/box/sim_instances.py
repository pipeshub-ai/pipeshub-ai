# pyright: ignore-file

"""Enterprises the box_sim tests start from (the document is the connectors-simulator's ``PUT /_sim/box/scenario``,
``connsim.sources.box.db.World.load_spec``; it grows the simulator harness's ``SCENARIO``,
harness/box/connector_in_process_box.py).

One job: a Box enterprise with every way to reach an item in known places, and one person per way:

  alice  owns Docs, Private, Inbox and notes.txt
  bob    a viewer on Docs; owns Bob's, which he shares with carol (previewer) and erin (access-only, on Nested)
  carol  in Engineering (editor on Docs), and a previewer on Bob's
  dan    owns Public (open link), Company (company link) and Team (collaborators link); a viewer on notes.txt
  erin   a pending invite on Private, an access-only invite on Nested
  frank  an uploader on Inbox: Box shows him the names, nothing else
  gina   a co-owner on Sub, which also inherits Docs' collaborations
  hal    an editor on notes.txt (a file collaboration)
  ivan   viewer uploader on Inbox; judy previewer uploader on Inbox
  kim    only through Sales, a group with a viewer collaboration on Sub and on the app user's Reports
  leo    inactive, a viewer on Team: reads nothing
  mia    "active, view only" (cannot_delete_edit), a viewer on Team: keeps her access
  ned    a managed user nothing is shared with
  olga   a Box admin; owns Admin; a co-owner on Reports. A Box admin reads only what she owns or is invited to
  pat    an external user (another enterprise's account) with a viewer collaboration on Team
  rex    a viewer on Team with no PipesHub account, on purpose
  sam    a viewer on plan.txt whose Box login has capitals (PipesHub keeps emails lower-cased)
  the app user (no login anyone signs in with) owns Reports, shared with Sales and olga

Every person but rex and the app user has a PipesHub account with the same email (sim_world.py).
"""

from __future__ import annotations

import copy
from typing import Any

DOMAIN = "simcorp.example.com"
KEYS = ("alice", "bob", "carol", "dan", "erin", "frank", "gina", "hal", "ivan", "judy", "kim", "leo", "mia", "ned",
        "olga", "pat", "rex", "sam")
STATUS = {"leo": "inactive", "mia": "cannot_delete_edit"}
ROLE = {"olga": "admin"}
USER_TYPE = {"pat": "external"}
# Box users with no PipesHub account.
NO_ACCOUNT = {"rex"}
APP_USER = {"key": "robot", "name": "Reports bot", "login": "AppUser_9_sim@boxdevedition.com", "user_type": "app"}


def login(key: str) -> str:
    return "BoxIT-Sam@Simcorp.Example.com" if key == "sam" else f"boxit-{key}@{DOMAIN}"


USERS = [{"key": k, "name": f"Box IT {k.title()}", "login": login(k), "status": STATUS.get(k, "active"),
          "role": ROLE.get(k, "user"), "user_type": USER_TYPE.get(k, "managed")} for k in KEYS] + [APP_USER]

GROUPS = [{"key": "eng", "name": "Engineering", "members": ["bob", "carol"]},
          {"key": "sales", "name": "Sales", "members": ["kim"]},
          {"key": "empty", "name": "Empty group", "members": []}]

ITEMS = [
    {"key": "docs", "type": "folder", "owner": "alice", "name": "Docs"},
    {"key": "sub", "type": "folder", "parent": "docs", "name": "Sub"},
    {"key": "spec", "parent": "sub", "name": "spec.md", "size": 300},
    {"key": "plan", "parent": "docs", "name": "plan.txt"},
    {"key": "uni", "parent": "docs", "name": "Ünïcödé 日本語 ✓ notes.txt"},
    {"key": "old", "parent": "docs", "name": "old.txt", "trashed": True},
    {"key": "notes", "owner": "alice", "name": "notes.txt"},
    {"key": "priv", "type": "folder", "owner": "alice", "name": "Private"},
    {"key": "secret", "parent": "priv", "name": "secret.txt"},
    {"key": "inbox", "type": "folder", "owner": "alice", "name": "Inbox"},
    {"key": "drop", "parent": "inbox", "name": "drop.txt"},
    {"key": "pub", "type": "folder", "owner": "dan", "name": "Public"},
    {"key": "flyer", "parent": "pub", "name": "flyer.pdf"},
    {"key": "co", "type": "folder", "owner": "dan", "name": "Company"},
    {"key": "memo", "parent": "co", "name": "memo.txt"},
    {"key": "team", "type": "folder", "owner": "dan", "name": "Team"},
    {"key": "roster", "parent": "team", "name": "roster.csv"},
    {"key": "mine", "type": "folder", "owner": "bob", "name": "Bob's"},
    {"key": "todo", "parent": "mine", "name": "todo.txt"},
    {"key": "nest", "type": "folder", "parent": "mine", "name": "Nested"},
    {"key": "deep", "parent": "nest", "name": "deep.txt"},
    {"key": "reports", "type": "folder", "owner": "robot", "name": "Reports"},
    {"key": "q3", "parent": "reports", "name": "q3.log"},
    {"key": "admin", "type": "folder", "owner": "olga", "name": "Admin"},
    {"key": "audit", "parent": "admin", "name": "audit.docx"},
]

COLLABORATIONS = [
    {"key": "c-docs-bob", "item": "docs", "who": "user:bob", "role": "viewer"},
    {"key": "c-docs-eng", "item": "docs", "who": "group:eng", "role": "editor"},
    {"key": "c-sub-sales", "item": "sub", "who": "group:sales", "role": "viewer"},
    {"key": "c-sub-gina", "item": "sub", "who": "user:gina", "role": "co-owner"},
    {"key": "c-notes-dan", "item": "notes", "who": "user:dan", "role": "viewer"},
    {"key": "c-notes-hal", "item": "notes", "who": "user:hal", "role": "editor"},
    {"key": "c-plan-sam", "item": "plan", "who": "user:sam", "role": "viewer"},
    {"key": "c-priv-erin", "item": "priv", "who": "user:erin", "role": "viewer", "status": "pending"},
    {"key": "c-priv-mail", "item": "priv", "who": "email:outsider@" + DOMAIN, "role": "viewer"},
    {"key": "c-inbox-frank", "item": "inbox", "who": "user:frank", "role": "uploader"},
    {"key": "c-inbox-ivan", "item": "inbox", "who": "user:ivan", "role": "viewer uploader"},
    {"key": "c-inbox-judy", "item": "inbox", "who": "user:judy", "role": "previewer uploader"},
    {"key": "c-mine-carol", "item": "mine", "who": "user:carol", "role": "previewer"},
    {"key": "c-nest-erin", "item": "nest", "who": "user:erin", "role": "viewer", "access_only": True},
    {"key": "c-team-leo", "item": "team", "who": "user:leo", "role": "viewer"},
    {"key": "c-team-mia", "item": "team", "who": "user:mia", "role": "viewer"},
    {"key": "c-team-pat", "item": "team", "who": "user:pat", "role": "viewer"},
    {"key": "c-team-rex", "item": "team", "who": "user:rex", "role": "viewer"},
    {"key": "c-reports-sales", "item": "reports", "who": "group:sales", "role": "viewer"},
    {"key": "c-reports-olga", "item": "reports", "who": "user:olga", "role": "co-owner"},
    {"key": "c-reports-empty", "item": "reports", "who": "group:empty", "role": "editor"},
]

LINKS = [{"item": "co", "access": "company"}, {"item": "pub", "access": "open"},
         {"item": "team", "access": "collaborators"}]


def base_enterprise(**overrides: Any) -> dict[str, Any]:
    doc = {"seed": 11, "users": copy.deepcopy(USERS), "groups": copy.deepcopy(GROUPS), "items": copy.deepcopy(ITEMS),
           "collaborations": copy.deepcopy(COLLABORATIONS), "links": copy.deepcopy(LINKS)}
    doc.update(overrides)
    return doc


def small_enterprise(files: int = 3, folders: int = 1, owner: str = "alice", readers: tuple[str, ...] = ("bob",)) -> dict[str, Any]:
    """``folders`` folders of ``files`` plain files each, owned by ``owner`` and shared with ``readers`` as viewers:
    for scenarios about one mechanism."""
    keys = sorted({owner, *readers})
    users = [u for u in copy.deepcopy(USERS) if u["key"] in keys]
    items: list[dict[str, Any]] = []
    collabs: list[dict[str, Any]] = []
    for f in range(folders):
        items.append({"key": f"f{f}", "type": "folder", "owner": owner, "name": f"Folder {f}"})
        items += [{"key": f"f{f}_{i}", "parent": f"f{f}", "name": f"file {f}.{i}.txt"} for i in range(files)]
        collabs += [{"item": f"f{f}", "who": f"user:{r}", "role": "viewer"} for r in readers]
    return {"seed": 12, "users": users, "groups": [], "items": items, "collaborations": collabs, "links": []}
