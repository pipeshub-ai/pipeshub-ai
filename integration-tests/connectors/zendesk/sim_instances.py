# pyright: ignore-file

"""Accounts the zendesk_sim tests start from (the document is the connectors-simulator's
``PUT /_sim/zendesk/scenario``, read by ``connsim.sources.zendesk.model``; it grows the simulator harness's
``desk()`` account, harness/zendesk/).

One job: a Zendesk account with every way to reach a ticket or an article in known places, and one person per way:

  admin            the admin the connector's token acts as: reads every ticket
  lead             an agent whose custom role reads all tickets
  sam              an agent restricted to his groups (Support)
  bill             an agent restricted to his groups (Billing); follows a ticket in the private Secret group
  sue              an agent restricted to her groups (the private group Secret)
  ada              an agent whose custom role adds public groups and unassigned tickets (member of Billing)
  asa              an agent whose custom role reads only tickets assigned to her (in Support)
  ora              an agent restricted to the tickets of her organization (Private Org)
  lia              a light agent (the system "Light agent" role: tickets in her groups, Support)
  gil              an agent restricted to his groups who requested a ticket in Billing, as an end user would
  ned              an agent in Support, suspended: reads nothing
  ina              an agent in Support who was deleted (inactive): reads nothing
  carl, cleo       end users of Shared Org, which shares its tickets with its members
  pia, pete        end users of Private Org, which does not
  nora             an end user in no organization
  cc               an end user CC'd on a ticket she did not request
  sid              a suspended end user who requested a ticket: reads nothing
  out              a PipesHub user with no Zendesk account: reads the public Help Center only
  lia.renamed      the address lia moves to in one test: until then a PipesHub user with no Zendesk account

Tickets: one per access rule (group, private group, no group, assignee, organization, follower, CC, a requester who
is an agent, a ticket whose only comment is internal, solved and closed tickets), with public and internal comments
and their attachments (an inline image, which the connector embeds instead of filing it). The Help Center has a
category, a section and a subsection, a public article with attachments, a draft, and one article per kind of user
segment (staff, signed-in users, a group, an organization, a named user).

Every person but ``noemail`` has a PipesHub account with the same e-mail (sim_world.py). No address here is real.
"""

from __future__ import annotations

import copy
from typing import Any

DOMAIN = "simcorp.example.com"
SUBDOMAIN = "acme"
# The simulator pre-registers this client and this token pair for the admin: the connector starts signed in with the
# access token (helper/oauth_token_helper.py writes it where the app keeps credentials). Fixed test values.
OAUTH = {"client_id": "pipeshub-client", "client_secret": "pipeshub-secret", "access_token": "zd-sim-it-access",
         "refresh_token": "zd-sim-it-refresh", "redirect_uri": "http://localhost:3001/connectors/oauth/callback/Zendesk",
         "user": "admin", "scope": "read"}
# A person with a PipesHub account and no Zendesk account.
OUTSIDER = f"out@{DOMAIN}"
# The address the light agent moves to in TC-ZDSIM-ACL-006: a PipesHub account with no Zendesk account until then.
RENAMED = f"lia.renamed@{DOMAIN}"


def email(key: str) -> str:
    return f"{key}@{DOMAIN}"


def _agent(key: str, name: str, groups: list[str], **extra: Any) -> dict[str, Any]:
    return {"key": key, "name": name, "email": email(key), "role": "agent", "groups": groups, **extra}


def _end_user(key: str, name: str, **extra: Any) -> dict[str, Any]:
    return {"key": key, "name": name, "email": email(key), **extra}


CUSTOM_ROLES = [
    {"key": "r_admin", "name": "Admin", "ticket_access": "all", "role_type": 4},
    {"key": "r_light", "name": "Light agent", "ticket_access": "within-groups", "role_type": 1},
    {"key": "r_lead", "name": "Team lead", "ticket_access": "all"},
    {"key": "r_advisor", "name": "Advisor", "ticket_access": "within-groups-and-public-groups"},
    {"key": "r_assigned", "name": "Assigned only", "ticket_access": "assigned-only"},
]

USERS: list[dict[str, Any]] = [
    {"key": "admin", "name": "Ada Admin", "email": email("admin"), "role": "admin", "custom_role": "r_admin",
     "groups": ["support"]},
    _agent("lead", "Lee Lead", ["support"], custom_role="r_lead"),
    _agent("sam", "Sam Support", ["support"], ticket_restriction="groups"),
    _agent("bill", "Bill Billing", ["billing"], ticket_restriction="groups"),
    _agent("sue", "Sue Secret", ["secret"], ticket_restriction="groups"),
    _agent("ada", "Ada Advisor", ["billing"], custom_role="r_advisor"),
    _agent("asa", "Asa Assigned", ["support"], custom_role="r_assigned"),
    _agent("ora", "Ora Org", ["support"], ticket_restriction="organization", organization="org_private"),
    _agent("lia", "Lia Light", ["support"], custom_role="r_light"),
    _agent("gil", "Gil Groups", ["support"], ticket_restriction="groups"),
    _agent("ned", "Ned Suspended", ["support"], ticket_restriction="groups", suspended=True),
    _agent("ina", "Ina Inactive", ["support"], ticket_restriction="groups", active=False),
    _end_user("carl", "Carl Shared", organization="org_shared"),
    _end_user("cleo", "Cleo Shared", organization="org_shared"),
    _end_user("pia", "Pia Private", organization="org_private"),
    _end_user("pete", "Pete Private", organization="org_private"),
    _end_user("nora", "Nora None"),
    _end_user("cc", "Cece Copied"),
    _end_user("sid", "Sid Suspended", suspended=True),
    {"key": "noemail", "name": "No Email", "email": None},
]

ATTACHMENTS = [
    {"key": "att_public", "name": "invoice.pdf", "type": "application/pdf", "content": "%PDF-1.4 public attachment"},
    {"key": "att_private", "name": "internal.txt", "content": "internal attachment"},
    {"key": "att_inline", "name": "screenshot.png", "type": "image/png", "inline": True, "size": 64},
    {"key": "att_log", "name": "boot.log", "content": "boot log: firmware handover failed"},
]

TICKETS: list[dict[str, Any]] = [
    {"key": "t_support", "subject": "Support ticket", "requester": "carl", "group": "support", "comments": [
        {"author": "carl", "body": "Support ticket - description", "public": True},
        {"key": "c_public", "author": "lead", "body": "Public reply with invoice", "public": True,
         "attachments": ["att_public", "att_inline"]},
        {"key": "c_private", "author": "lead", "body": "SECRET-INTERNAL-NOTE do not share", "public": False,
         "attachments": ["att_private"]}]},
    {"key": "t_billing", "subject": "Billing ticket", "requester": "pia", "group": "billing"},
    {"key": "t_secret", "subject": "Secret ticket", "requester": "nora", "group": "secret", "followers": ["bill"]},
    {"key": "t_unassigned", "subject": "Unassigned ticket", "requester": "nora", "group": None},
    {"key": "t_assigned", "subject": "Assigned ticket", "requester": "pete", "group": "support", "assignee": "asa"},
    {"key": "t_agent_req", "subject": "Agent as requester", "requester": "gil", "group": "billing"},
    {"key": "t_private_first", "subject": "Internal first comment", "requester": "cleo", "group": "support",
     "first_comment_public": False, "description": "internal-only opening note"},
    {"key": "t_cc", "subject": "Ticket with CCs", "requester": "pia", "group": "billing", "email_ccs": ["cc"]},
    {"key": "t_solved", "subject": "Solved ticket", "requester": "cleo", "group": "support", "status": "solved",
     "comments": [{"author": "cleo", "body": "Printer fixed?", "public": True,
                   "attachments": ["att_log"]}]},
    {"key": "t_closed", "subject": "Closed ticket", "requester": "nora", "group": "billing", "status": "closed"},
    {"key": "t_sid", "subject": "From a suspended customer", "requester": "sid", "group": "support"},
]

HELP_CENTER: dict[str, Any] = {
    "categories": [{"key": "cat", "name": "General"}],
    "sections": [{"key": "sec", "name": "How-to", "category": "cat"},
                 {"key": "subsec", "name": "Advanced", "category": "cat", "parent": "sec"}],
    "user_segments": [
        {"key": "seg_staff", "name": "Agents and admins", "user_type": "staff", "built_in": True},
        {"key": "seg_signed_in", "name": "Signed-in users", "user_type": "signed_in_users", "built_in": True},
        {"key": "seg_billing", "name": "Billing team", "user_type": "staff", "groups": ["billing"]},
        {"key": "seg_shared", "name": "Shared Org customers", "user_type": "signed_in_users",
         "organizations": ["org_shared"]},
        {"key": "seg_named", "name": "Nora only", "user_type": "signed_in_users", "added_users": ["nora"],
         "organizations": ["org_private"]}],
    "articles": [
        {"key": "a_public", "title": "Public article", "section": "sec",
         "body": "<h1>Welcome</h1><p>PUBLIC-ARTICLE-BODY</p>",
         "attachments": [{"key": "hc_pdf", "name": "guide.pdf", "content": "%PDF article attachment"},
                         {"key": "hc_img", "name": "diagram.png", "type": "image/png", "inline": True, "size": 32}]},
        {"key": "a_sub", "title": "Subsection article", "section": "subsec", "body": "<p>nested</p>"},
        {"key": "a_draft", "title": "Draft article", "section": "sec", "draft": True},
        {"key": "a_staff", "title": "Staff article", "section": "sec", "segment": "seg_staff",
         "body": "<p>STAFF-ONLY</p>"},
        {"key": "a_signed", "title": "Signed-in article", "section": "sec", "segment": "seg_signed_in"},
        {"key": "a_billing", "title": "Billing team article", "section": "sec", "segment": "seg_billing"},
        {"key": "a_shared", "title": "Shared Org article", "section": "subsec", "segment": "seg_shared"},
        {"key": "a_named", "title": "Article for Nora", "section": "sec", "segment": "seg_named"}],
}


def desk(**overrides: Any) -> dict[str, Any]:
    """The account every access test starts from. On the real clock: the connector's incremental exports ask for
    changes since a wall-clock instant, so the account's changes must carry the wall clock's time too."""
    doc: dict[str, Any] = {
        "subdomain": SUBDOMAIN, "seed": 17, "clock": "real", "oauth": dict(OAUTH),
        "custom_roles": CUSTOM_ROLES,
        "groups": [{"key": "support", "name": "Support", "default": True}, {"key": "billing", "name": "Billing"},
                   {"key": "secret", "name": "Secret", "is_public": False}],
        "organizations": [{"key": "org_shared", "name": "Shared Org", "shared_tickets": True},
                          {"key": "org_private", "name": "Private Org"}],
        "users": USERS, "attachments": ATTACHMENTS, "tickets": TICKETS, **HELP_CENTER,
    }
    doc.update(overrides)
    return copy.deepcopy(doc)


def small(**overrides: Any) -> dict[str, Any]:
    """An admin, two groups, an agent per group, two customers and five tickets, one with an attachment: for the
    sync mechanics (paging, faults, filters), so a failure there comes from the mechanism, not an access rule."""
    doc: dict[str, Any] = {
        "subdomain": SUBDOMAIN, "seed": 3, "clock": "real", "oauth": dict(OAUTH),
        "groups": [{"key": "support", "name": "Support", "default": True}, {"key": "billing", "name": "Billing"}],
        "organizations": [{"key": "org_shared", "name": "Shared Org", "shared_tickets": True}],
        "users": [{"key": "admin", "name": "Ada Admin", "email": email("admin"), "role": "admin",
                   "groups": ["support"]},
                  _agent("sam", "Sam Support", ["support"], ticket_restriction="groups"),
                  _agent("bill", "Bill Billing", ["billing"], ticket_restriction="groups"),
                  _end_user("carl", "Carl Shared", organization="org_shared"),
                  _end_user("nora", "Nora None")],
        "attachments": [{"key": "att_log", "name": "boot.log", "content": "boot log: firmware handover failed"}],
        "tickets": [{"key": f"t{n}", "subject": f"Ticket {n}", "requester": "carl" if n % 2 else "nora",
                     "group": "support" if n % 2 else "billing"} for n in range(1, 5)]
        + [{"key": "t_files", "subject": "Ticket with a file", "requester": "carl", "group": "support",
            "comments": [{"author": "carl", "body": "Log attached", "public": True, "attachments": ["att_log"]}]}],
        "categories": [{"key": "cat", "name": "General"}],
        "sections": [{"key": "sec", "name": "How-to", "category": "cat"}],
        "articles": [{"key": "a1", "title": "Article 1", "section": "sec", "body": "<p>one</p>"},
                     {"key": "a2", "title": "Article 2", "section": "sec", "body": "<p>two</p>"}],
    }
    doc.update(overrides)
    return copy.deepcopy(doc)


# PipesHub accounts, made once per session before any connector: every person with an address, the outsider and the
# light agent's next address.
PEOPLE = [email(u["key"]) for u in USERS if u.get("email")] + [OUTSIDER, RENAMED]
