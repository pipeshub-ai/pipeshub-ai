# pyright: ignore-file

"""Dropbox teams the dropbox_sim tests start from (the document is the connectors-simulator's
``PUT /_sim/dropbox/scenario``, ``connsim/sources/dropbox/model.py``; ops are its ``/_sim/dropbox/ops``).

One job: a Dropbox Business team with every way to reach an item in known places, and one person per way:

  sync   the team admin whose token the connector holds, with no PipesHub account and an empty home. The suite
         stores the token for the connector instead of signing in through Dropbox's pages, so the PipesHub admin who
         creates the connector is not linked to this account and reads nothing
  alice  owns the shared folder Design; her home has notes.txt (shared on its own with dan and the Sales group), a
         Plans folder and a file with a unicode name
  bob    in Engineering (an editor on the Projects team folder); an editor on Design; owns todo.txt, shared with sam
  carol  in Engineering; owns the shared folder Carol's, with erin (viewer, no comment) and frank (traverse)
  dan    a viewer on Projects himself, and a member of notes.txt
  erin   viewer_no_comment on Carol's
  frank  traverse on Carol's: Dropbox opens him nothing in it
  gina   a viewer on Design
  hal    a viewer on Inner only, a shared folder nested in Design that inherits Design's members
  ivan   the only member of Secret, nested in Projects without inheriting
  judy   only through Ops, a group with a viewer seat on the Handbook team folder
  kim    only through Sales: a member of notes.txt, and of the Archive team folder, which is archived (reads nothing)
  leo    suspended, in Engineering: reads nothing
  mia    an invited (not yet joined) member, a viewer on Design: reads nothing
  ned    an active member nothing is shared with
  olga   a support admin: an admin role reads only her own home
  pat    outside the team (another Dropbox account), a viewer on Design
  rex    a viewer on Design with no PipesHub account, on purpose
  sam    a member of todo.txt whose Dropbox email has capitals (PipesHub keeps emails lower-cased)

Every person but sync and rex has a PipesHub account with the same email (sim_world.py).
"""

from __future__ import annotations

import copy
import os
from typing import Any

DOMAIN = "simcorp.example.com"
# The simulator's own OAuth app and refresh token for these teams: none of them works at Dropbox.
APP_KEY = os.getenv("DROPBOX_SIM_CLIENT_ID", "dbxit-app-key")
APP_SECRET = os.getenv("DROPBOX_SIM_CLIENT_SECRET", "dbxit-app-secret")
REFRESH_TOKEN = os.getenv("DROPBOX_SIM_REFRESH_TOKEN", "dbxit-refresh-token")
TEAM_SCOPES = ["account_info.read", "events.read", "file_requests.read", "files.content.read", "files.metadata.read",
               "groups.read", "members.read", "sharing.read", "sharing.write", "team_data.member",
               "team_data.team_space", "team_info.read"]
PERSONAL_SCOPES = ["account_info.read", "files.content.read", "files.metadata.read", "sharing.read", "sharing.write"]

KEYS = ("sync", "alice", "bob", "carol", "dan", "erin", "frank", "gina", "hal", "ivan", "judy", "kim", "leo", "mia",
        "ned", "olga", "rex", "sam")
STATUS = {"leo": "suspended", "mia": "invited"}
ROLE = {"sync": "team_admin", "olga": "support_admin"}
# Dropbox people with no PipesHub account.
NO_ACCOUNT = {"sync", "rex"}
OAUTH_MEMBER = "sync"
EXTERNALS = [{"key": "pat", "name": "Dropbox IT Pat", "email": f"dbxit-pat@{DOMAIN}"}]


def email_of(key: str) -> str:
    return "DbxIT-Sam@Simcorp.Example.com" if key == "sam" else f"dbxit-{key}@{DOMAIN}"


MEMBERS = [{"key": k, "name": f"Dropbox IT {k.title()}", "email": email_of(k), "status": STATUS.get(k, "active"),
            "role": ROLE.get(k, "member_only")} for k in KEYS]

GROUPS = [{"key": "eng", "name": "Engineering", "members": ["bob", "carol", "leo"]},
          {"key": "sales", "name": "Sales", "members": ["kim"]},
          {"key": "ops", "name": "Ops", "members": ["judy"]},
          {"key": "empty", "name": "Empty group", "members": []}]

TEAM_FOLDERS = [{"key": "projects", "name": "Projects", "members": {"group:eng": "editor", "user:dan": "viewer"}},
                {"key": "handbook", "name": "Handbook", "members": {"group:ops": "viewer", "user:alice": "editor"}},
                {"key": "archive", "name": "Archive", "members": {"group:sales": "viewer"}}]

SHARED_FOLDERS = [{"key": "design", "name": "Design", "owner": "alice",
                   "members": {"user:bob": "editor", "user:gina": "viewer", "user:mia": "viewer", "ext:pat": "viewer",
                               "user:rex": "viewer"}},
                  {"key": "carols", "name": "Carol's", "owner": "carol",
                   "members": {"user:erin": "viewer_no_comment", "user:frank": "traverse"}}]

ITEMS = [
    {"key": "notes", "in": "home:alice", "name": "notes.txt"},
    {"key": "plans", "in": "home:alice", "name": "Plans", "folder": True},
    {"key": "q3", "in": "plans", "name": "q3.md"},
    {"key": "uni", "in": "home:alice", "name": "Ünïcödé 日本語 ✓ notes.txt"},
    {"key": "todo", "in": "home:bob", "name": "todo.txt"},
    {"key": "olga-file", "in": "home:olga", "name": "olga.txt"},
    {"key": "ned-file", "in": "home:ned", "name": "ned.csv"},
    {"key": "spec", "in": "projects", "name": "spec.md"},
    {"key": "internal", "in": "projects", "name": "Internal", "folder": True},
    {"key": "plan", "in": "internal", "name": "plan.txt"},
    {"key": "guide", "in": "handbook", "name": "guide.md"},
    {"key": "old", "in": "archive", "name": "old.txt"},
    {"key": "logo", "in": "design", "name": "logo.png"},
    {"key": "brand", "in": "design", "name": "Brand", "folder": True},
    {"key": "palette", "in": "brand", "name": "palette.md"},
    {"key": "draft", "in": "carols", "name": "draft.md"},
]

NESTED = [{"key": "inner", "name": "Inner", "parent": "design", "at": "brand", "members": {"user:hal": "viewer"}},
          {"key": "secret", "name": "Secret", "parent": "projects", "at": "internal", "inherit": False,
           "members": {"user:ivan": "viewer"}}]
NESTED_ITEMS = [{"key": "inner-file", "in": "inner", "name": "inner.txt"},
                {"key": "secret-file", "in": "secret", "name": "secret.txt"}]
FILE_SHARES = [{"item": "notes", "principal": "user:dan", "access": "viewer"},
               {"item": "notes", "principal": "group:sales", "access": "viewer"},
               {"item": "todo", "principal": "user:sam", "access": "viewer"}]
# Applied right after the load: an archived team folder has no spelling in the scenario document.
AFTER_LOAD = [{"op": "set_team_folder_status", "folder": "archive", "status": "archived"}]


def oauth(kind: str = "team", member: str = OAUTH_MEMBER) -> dict[str, Any]:
    return {"refresh_token": REFRESH_TOKEN, "kind": kind, "member": member,
            "scopes": TEAM_SCOPES if kind == "team" else PERSONAL_SCOPES}


def app() -> dict[str, str]:
    return {"key": APP_KEY, "secret": APP_SECRET}


def base_team(**overrides: Any) -> dict[str, Any]:
    doc = {"seed": 51, "team_name": "Dropbox IT team", "members": copy.deepcopy(MEMBERS),
           "externals": copy.deepcopy(EXTERNALS), "groups": copy.deepcopy(GROUPS),
           "team_folders": copy.deepcopy(TEAM_FOLDERS), "shared_folders": copy.deepcopy(SHARED_FOLDERS),
           "items": copy.deepcopy(ITEMS), "nested": copy.deepcopy(NESTED), "nested_items": copy.deepcopy(NESTED_ITEMS),
           "file_shares": copy.deepcopy(FILE_SHARES), "oauth": oauth(), "app": app()}
    doc.update(overrides)
    return doc


def filter_team() -> dict[str, Any]:
    """base_team plus files the sync filters tell apart: extensions (txt, md, pdf, csv and none) and dates (modified
    40 days ago and created 60 days ago, against the simulator's now)."""
    doc = base_team()
    doc["items"] += [
        {"key": "report", "in": "plans", "name": "report.pdf", "modified_days_ago": 40, "created_days_ago": 60},
        {"key": "sheet", "in": "plans", "name": "sheet.csv", "modified_days_ago": 40},
        {"key": "readme", "in": "home:alice", "name": "README"},
        {"key": "old-spec", "in": "projects", "name": "old-spec.txt", "modified_days_ago": 40, "created_days_ago": 60},
    ]
    return doc


def small_team(files: int = 3, owner: str = "alice", readers: tuple[str, ...] = ("bob",)) -> dict[str, Any]:
    """One shared folder of ``files`` plain files, owned by ``owner`` with ``readers`` as viewers: for scenarios about
    one mechanism (paging)."""
    keys = sorted({OAUTH_MEMBER, owner, *readers})
    members = [m for m in copy.deepcopy(MEMBERS) if m["key"] in keys]
    return {"seed": 52, "team_name": "Dropbox IT small team", "members": members,
            "shared_folders": [{"key": "bulk", "name": "Bulk", "owner": owner,
                                "members": {f"user:{r}": "viewer" for r in readers}}],
            "items": [{"key": f"b{i}", "in": "bulk", "name": f"file {i:04d}.txt"} for i in range(files)],
            "oauth": oauth(), "app": app()}


def personal_account() -> dict[str, Any]:
    """A personal Dropbox (kind personal): ``me`` is the connected account, with a folder ``other`` shares with it and
    a private file of ``other``'s. ``me`` carries alice's email: a colleague's account, connected by the admin."""
    return {"seed": 53, "kind": "personal",
            "members": [{"key": "me", "name": "Dropbox IT Alice", "email": email_of("alice")},
                        {"key": "other", "name": "Dropbox IT Bob", "email": email_of("bob")}],
            "shared_folders": [{"key": "fromother", "name": "From Bob", "owner": "other",
                                "members": {"user:me": "viewer"}}],
            "items": [{"key": "me-one", "in": "home:me", "name": "one.txt"},
                      {"key": "me-dir", "in": "home:me", "name": "Work", "folder": True},
                      {"key": "me-two", "in": "me-dir", "name": "two.md"},
                      {"key": "other-shared", "in": "fromother", "name": "shared.txt"},
                      {"key": "other-private", "in": "home:other", "name": "private.txt"}],
            "oauth": oauth("user", "me"), "app": app()}
