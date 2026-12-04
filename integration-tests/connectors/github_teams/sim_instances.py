# pyright: ignore-file

"""The organisation the github_teams_sim tests start from (the scenario shape of the connectors-simulator's
GitHub simulator, `PUT /_sim/github/scenario`, docs/GITHUB-SIMULATOR.md).

One job: describe a realistic GitHub organisation with every way of reaching a repository in a known place:
owners, a team and its child team, a secret team, a direct grant, a security manager, the organisation's base
permission, an outside collaborator with a public e-mail and one without, a pending invitation, two accounts behind
one e-mail, an account outside the organisation, and private, internal, public and archived repositories.

Each person who signs in to PipesHub does so with the address the connector can learn for their account: the
organisation's verified-domain address for a member (the sync account owns the organisation), the public profile
e-mail for anyone else. Their addresses are under ``EMAIL_DOMAIN``, so nothing here reaches a real mailbox.
"""

from __future__ import annotations

import copy
from typing import Any

EMAIL_DOMAIN = "simcorp.example.com"
ORG = "ghit-simco"
SYNC = "ghit-sync"
TOKEN = f"ghp_sim_{SYNC}"
# GitHub never gives an id twice, and PipesHub remembers what it learned about an id (a cached e-mail, a fetched
# profile) across connectors. A scenario that reused another one's ids would inherit those memories, so each
# scenario of this suite has ids of its own (the simulator counts from `id_base`).
ID_BASE = 7_100_000


def email(name: str) -> str:
    return f"ghit-{name}@{EMAIL_DOMAIN}"


def _member(name: str, **extra: Any) -> dict[str, Any]:
    """An organisation member whose verified-domain address is their PipesHub address; no public e-mail."""
    return {"login": f"ghit-{name}", "key": name, "corporate_email": email(name), **extra}


def _outsider(name: str, public: bool = True) -> dict[str, Any]:
    return {"login": f"ghit-{name}", "key": name, "email": email(name) if public else None}


USERS = [
    _member("sync"), _member("owen"), _member("alice"), _member("bob"), _member("carol"), _member("dave"),
    _member("erin"), _member("frank", email=f"frank.personal@{EMAIL_DOMAIN}"), _member("gina"), _member("sam"),
    # Two accounts, one person: a work account in the organisation and a personal one with a direct grant.
    {"login": "ghit-dup-work", "key": "dup_work", "corporate_email": email("dup")},
    {"login": "ghit-dup-home", "key": "dup_home", "email": email("dup")},
    _outsider("olga"), _outsider("oscar", public=False), _outsider("pam"), _outsider("nina"),
]

TEAMS = [
    {"key": "core", "slug": "core", "members": ["alice", "gina"]},
    {"key": "mobile", "slug": "mobile", "members": ["bob"], "parent": "core"},
    {"key": "ops_team", "slug": "ops", "members": ["dave", "gina"]},
]

FILES = {"README.md": "# {name}\n", "src/app.py": "print('{name}')\n", "docs/guide.md": "How to use {name}.\n"}


def _repo(key: str, *, visibility: str = "private", teams: dict[str, str] | None = None,
          collaborators: dict[str, str] | None = None, issues: int = 1, pulls: int = 0, **extra: Any) -> dict[str, Any]:
    return {
        "key": key, "owner": ORG, "name": key, "visibility": visibility,
        "files": {path: text.format(name=key) for path, text in FILES.items()},
        "teams": teams or {}, "collaborators": collaborators or {},
        "issues": [{"key": f"{key}_i{n}", "title": f"{key} issue {n}", "body": f"Body of {key} issue {n}.",
                    "user": "alice", "comments": [{"user": "owen", "body": "Seen."}]} for n in range(1, issues + 1)],
        "pulls": [{"key": f"{key}_p{n}", "title": f"{key} change {n}", "changes": {f"src/change{n}.py": "x = 1\n"}}
                  for n in range(1, pulls + 1)],
        **extra,
    }


REPOS = [
    _repo("widgets", teams={"core": "write"}, collaborators={"olga": "read"}, issues=2, pulls=1,
          branches={"release": {"src/release.py": "RELEASE = True\n"}}),
    _repo("ops", teams={"ops_team": "maintain"}),
    _repo("vault", collaborators={"erin": "read", "oscar": "read"}),
    _repo("handbook", visibility="internal"),
    _repo("site", visibility="public"),
    _repo("old", teams={"core": "read"}, archived=True),
]
REPO_KEYS = [r["key"] for r in REPOS]


# The personal half of the two-account pair gets its grant only where a test asks: PipesHub ties one GitHub id to
# an address per connector, so which account's grants reach the person alternates between syncs (a known bug,
# TC-GHSIM-ACL-009), and every other test would fail on every second sync.
DUP_GRANT = {"op": "set_collaborator", "repo": "vault", "user": "dup_home", "role": "read"}


def base_instance(**overrides: Any) -> dict[str, Any]:
    """The organisation; ``overrides`` replace top-level keys (``id_base`` among them)."""
    doc = {
        "id_base": ID_BASE,
        "users": copy.deepcopy(USERS),
        "orgs": [{"key": "org", "login": ORG, "owners": [SYNC, "ghit-owen"],
                  "members": ["alice", "bob", "carol", "dave", "erin", "frank", "gina", "sam", "dup_work"],
                  "base_permission": None, "verified_domain": True, "teams": copy.deepcopy(TEAMS)}],
        "repos": copy.deepcopy(REPOS),
        "sync_account": SYNC,
        "ops": [{"op": "set_org_role", "org": "org", "user": "sam", "role": "security_manager"},
                {"op": "invite_member", "org": "org", "user": "pam", "role": "direct_member"}],
    }
    doc.update(overrides)
    return doc


# PipesHub accounts the suite probes, each signing in as ``email(name)``: every account above but the personal half of
# the two-account pair (dup), plus zed, who has no GitHub account, and alice2, the address Alice's account moves to
# in the e-mail change test. The connector's creator (the suite's admin) is probed too: it reads what the sync
# account reads.
PEOPLE = ["sync", "owen", "alice", "bob", "carol", "dave", "erin", "frank", "gina", "sam", "dup", "olga", "oscar",
          "pam", "nina", "zed", "alice2"]
