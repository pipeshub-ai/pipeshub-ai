# pyright: ignore-file

"""Workspaces the linear_sim tests load (``PUT /_sim/linear/scenario`` of the connectors-simulator; the shape is its
``connsim.sources.linear.model.Workspace.from_spec``, and the content follows its ``tests/linear_world.py``).

One job: describe one Linear workspace with every way of reaching (or not reaching) a team in known places, so a
comparison over all its people covers each rule of https://linear.app/docs/private-teams and /docs/members-roles:

  sync    the connector's account: an admin in every team but VAULT (a private team it was never added to)
  alice   ENG and the private SEC              bob     ENG and OPS
  carol   ENG, its public sub-team ENGWEB and its private sub-team ENGHR
  dan     a member of the workspace in no team (sees every public team, none of the private ones)
  erin    the private SEC only                 frank   only SECOPS, the restricted sub-team of SEC
  jack    SEC and SECOPS                       hank    an admin outside every private team
  ivy     VAULT only (the sync account cannot read VAULT, so nothing of it is synced)
  kim     OPS only (taken off it by a test)    lee     ENG only (added to SEC by a test)
  gail    a guest in PORTAL                    gwen    a guest in PORTAL and OPS
  gus     a guest in no team (sees nothing)    sam     suspended (still ENG's member; sees nothing)
  nora    a member with no PipesHub account    dora    an app user (no PipesHub account)

Teams ENG (public, ENGWEB and ENGHR under it), OPS and PORTAL (public), SEC (private, SECOPS restricted under it),
VAULT (private) and QUIET (public, no issues). Issues have sub-issues (one under a parent of another team), comment
threads, link attachments, documents and uploaded files; projects span a public and a private team (``p3``, led by
the private one), a guest's team (``p4``), only the private SEC (``p2``) and only VAULT (``p6``); some issues,
a project and a document start trashed or archived. Every e-mail is under a reserved example domain.
"""

from __future__ import annotations

import copy
from typing import Any

API_KEY = "lin_api_simulated_0000000000000000000000000000"
# A second key of the sync account, for the test that revokes one and switches the connector to the other.
SPARE_KEY = "lin_api_it_spare_000000000000000000000000000"
DOMAIN = "linear-it.example.com"

# key, name, flags
USERS: list[tuple[str, str, dict[str, Any]]] = [
    ("sync", "Sync Admin", {"admin": True}),
    ("alice", "Alice Archer", {}),
    ("bob", "Bob Baker", {}),
    ("carol", "Carol Chen", {}),
    ("dan", "Dan Dorsey", {}),
    ("erin", "Erin Evans", {}),
    ("frank", "Frank Fox", {}),
    ("jack", "Jack Jones", {}),
    ("hank", "Hank Hill", {"admin": True}),
    ("ivy", "Ivy Irwin", {}),
    ("kim", "Kim Kerr", {}),
    ("lee", "Lee Lowe", {}),
    ("gail", "Gail Guest", {"guest": True}),
    ("gwen", "Gwen Guest", {"guest": True}),
    ("gus", "Gus Guest", {"guest": True}),
    ("sam", "Sam Suspended", {"active": False}),
    ("nora", "Nora Noaccount", {}),
    ("dora", "Dora Bot", {"app": True}),
]
# People with no PipesHub account: an app user never signs in, and nora has none on purpose.
NO_ACCOUNT = ("dora", "nora")
# A PipesHub account that is nobody in Linear.
OUTSIDER = f"outsider@{DOMAIN}"


def email(key: str) -> str:
    return f"{key}@{DOMAIN}"


TEAMS: list[dict[str, Any]] = [
    {"key": "ENG", "name": "Engineering", "members": ["sync", "alice", "bob", "carol", "lee", "sam"]},
    {"key": "ENGWEB", "name": "Web", "parent": "ENG", "members": ["sync", "carol"]},
    {"key": "ENGHR", "name": "People ops", "visibility": "private", "parent": "ENG", "members": ["sync", "carol"]},
    {"key": "OPS", "name": "Operations", "members": ["sync", "bob", "kim", "gwen"]},
    {"key": "PORTAL", "name": "Customer portal", "members": ["sync", "gail", "gwen"]},
    {"key": "SEC", "name": "Security", "visibility": "private", "members": ["sync", "alice", "erin", "jack"]},
    {"key": "SECOPS", "name": "Security operations", "visibility": "restricted", "parent": "SEC",
     "members": ["sync", "frank", "jack"]},
    {"key": "VAULT", "name": "Vault", "visibility": "private", "members": ["ivy"]},
    {"key": "QUIET", "name": "Quiet", "members": ["sync", "dan"]},
]

UPLOADS = [
    {"key": "spec", "name": "spec.pdf", "size": 4000, "mime": "application/pdf"},
    {"key": "logo", "name": "logo.png", "size": 3000, "mime": "image/png"},
    {"key": "notes", "name": "notes.txt", "size": 500, "mime": "text/plain"},
    {"key": "runbook", "name": "runbook.md", "size": 800, "mime": "text/markdown"},
    {"key": "keys", "name": "keys.txt", "size": 300, "mime": "text/plain"},
]

ISSUES: list[dict[str, Any]] = [
    {"key": "eng-1", "team": "ENG", "title": "Ship the importer", "creator": "alice", "assignee": "bob",
     "priority": 2, "state": "in_progress", "days_ago": 20,
     "description": "See the spec: [spec.pdf]({{upload:spec}}) and ![logo]({{upload:logo}})",
     "comments": [
         {"key": "c1", "user": "alice", "body": "Started. Notes: [notes]({{upload:notes}})"},
         {"key": "c1r", "user": "bob", "body": "Reply in thread", "parent": "c1"},
         {"key": "c2", "user": "bob", "body": "Second thread"}],
     "attachments": [{"key": "a1", "title": "PR 12", "subtitle": "open", "url": "https://github.example/pr/12"}],
     "documents": [{"key": "d1", "title": "Design notes", "content": "# Design\n\nBody", "creator": "alice"}],
     "relations": [{"type": "blocks", "to": "eng-2"}]},
    {"key": "eng-2", "team": "ENG", "title": "Résumé – 日本 🎉 import", "creator": "bob", "state": "todo",
     "days_ago": 18},
    {"key": "eng-3", "team": "ENG", "title": "Sub-issue of the importer", "parent": "eng-1", "creator": "bob",
     "days_ago": 17},
    {"key": "eng-4", "team": "ENG", "title": "Done thing", "state": "done", "creator": "alice", "days_ago": 16},
    {"key": "web-1", "team": "ENGWEB", "title": "Web page", "creator": "carol", "days_ago": 15,
     "attachments": [{"key": "a3", "title": "Figma", "url": "https://figma.example/file/1"}]},
    {"key": "hr-1", "team": "ENGHR", "title": "Review cycle", "creator": "carol", "days_ago": 14,
     "documents": [{"key": "d2", "title": "Review rubric", "content": "rubric", "creator": "carol"}]},
    {"key": "ops-1", "team": "OPS", "title": "Patch window", "creator": "bob", "days_ago": 13,
     "description": "Runbook: [runbook]({{upload:runbook}})",
     "attachments": [{"key": "a2", "title": "Runbook", "url": "https://wiki.example/runbook"}],
     "comments": [{"key": "oc1", "user": "kim", "body": "Window agreed"}]},
    {"key": "ops-2", "team": "OPS", "title": "Sub-issue in another team", "parent": "eng-1", "creator": "bob",
     "days_ago": 12},
    {"key": "ops-trash", "team": "OPS", "title": "Trashed", "creator": "bob", "days_ago": 11},
    {"key": "ops-archived", "team": "OPS", "title": "Archived", "creator": "bob", "days_ago": 11},
    {"key": "portal-1", "team": "PORTAL", "title": "Portal login", "creator": "gail", "days_ago": 10,
     "comments": [{"key": "pc1", "user": "gwen", "body": "Seen on mobile too"}]},
    {"key": "sec-1", "team": "SEC", "title": "Pen test scope", "creator": "alice", "days_ago": 9,
     "description": "Keys: [keys]({{upload:keys}})",
     "documents": [{"key": "d3", "title": "Threat model", "content": "threats", "creator": "erin"}]},
    {"key": "sec-2", "team": "SEC", "title": "Rotate the signing key", "creator": "jack", "days_ago": 8,
     "attachments": [{"key": "a4", "title": "Incident", "url": "https://sentry.example/issue/9"}]},
    {"key": "secops-1", "team": "SECOPS", "title": "Rotate on-call keys", "creator": "frank", "days_ago": 7,
     "comments": [{"key": "sc1", "user": "frank", "body": "keys rotated"}]},
    {"key": "vault-1", "team": "VAULT", "title": "Vault inventory", "creator": "ivy", "days_ago": 6},
]

PROJECTS: list[dict[str, Any]] = [
    {"key": "p1", "name": "Launch", "teams": ["ENG", "OPS"], "lead_team": "ENG", "lead": "alice", "creator": "alice",
     "content": "Launch plan. File: [spec]({{upload:spec}})", "issues": ["eng-1", "ops-1"],
     "documents": [{"key": "pd1", "title": "Launch brief", "content": "brief", "creator": "alice"}],
     "links": [{"key": "l1", "label": "Roadmap", "url": "https://roadmap.example/launch"}],
     "milestones": [{"key": "m1", "name": "Beta", "target_date": "2026-11-01"}],
     "updates": [{"key": "u1", "user": "alice", "body": "On track", "health": "onTrack",
                  "comments": [{"key": "uc1", "user": "bob", "body": "Nice"}]}],
     "comments": [{"key": "pjc1", "user": "bob", "body": "Project comment"}]},
    {"key": "p2", "name": "Hardening", "teams": ["SEC"], "creator": "alice", "content": "private project",
     "documents": [{"key": "pd2", "title": "Hardening plan", "content": "plan", "creator": "erin"}]},
    {"key": "p3", "name": "Shared with security", "teams": ["ENG", "SEC"], "lead_team": "SEC", "creator": "alice",
     "content": "visible to ENG and SEC members",
     "links": [{"key": "l3", "label": "Tracker", "url": "https://tracker.example/shared"}]},
    {"key": "p4", "name": "Portal revamp", "teams": ["PORTAL"], "creator": "gail", "content": "portal",
     "documents": [{"key": "pd4", "title": "Portal brief", "content": "brief", "creator": "gail"}]},
    {"key": "p5", "name": "Old", "teams": ["OPS"], "creator": "bob", "content": "gone"},
    {"key": "p6", "name": "Vault project", "teams": ["VAULT"], "creator": "ivy", "content": "ivy only"},
    {"key": "p7", "name": "Archived launch", "teams": ["OPS"], "creator": "bob", "content": "archived",
     "links": [{"key": "l7", "label": "Old roadmap", "url": "https://roadmap.example/old"}]},
]


def workspace(*, extra_ops: list[dict[str, Any]] | None = None, issues: int = 0) -> dict[str, Any]:
    """The people workspace. ``issues`` adds that many plain ENG issues (for paging); ``extra_ops`` run after the
    load. The clock is the real time: the connector checkpoints its listings with the stack's own clock."""
    spec_issues = copy.deepcopy(ISSUES) + [
        {"key": f"bulk-{n}", "team": "ENG", "title": f"Bulk issue {n}", "creator": "bob", "days_ago": 25 + n / 100}
        for n in range(issues)]
    return {
        "seed": 31, "url_key": "acme", "org_name": "Acme", "viewer": "sync", "clock": "wall",
        "auth": {"api_keys": {API_KEY: "sync", SPARE_KEY: "sync"}},
        "users": [{"key": k, "name": n, "email": email(k), **f} for k, n, f in USERS],
        "teams": copy.deepcopy(TEAMS),
        "labels": [{"key": "bug", "name": "Bug"}],
        "uploads": copy.deepcopy(UPLOADS),
        "issues": spec_issues,
        "projects": copy.deepcopy(PROJECTS),
        "ops": [
            {"op": "trash_issue", "issue": "ops-trash"},
            {"op": "archive_issue", "issue": "ops-archived"},
            {"op": "trash_project", "project": "p5"},
            {"op": "archive_project", "project": "p7"},
            {"op": "trash_document", "document": "pd4"},
            *(extra_ops or []),
        ],
    }


def people() -> list[tuple[str, str]]:
    """``(e-mail, name)`` of everyone who gets a PipesHub account, the outsider included."""
    return [(email(k), n) for k, n, f in USERS if k not in NO_ACCOUNT] + [(OUTSIDER, "Outsider")]
