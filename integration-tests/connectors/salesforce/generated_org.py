"""A generated org for the access suite: the simulator's `perm` shape (connsim/sources/salesforce/generate.py).

Seeded, so the same spec builds the same org: a role hierarchy with a 12-deep chain, View/Modify All Data admins,
a "View All Opportunities" permission set, users with no role, inactive, frozen and re-created (same e-mail, new
id) users, Chatter Free, partner, customer and high-volume portal users, a site guest user, public groups nested
three deep, queues, OWD Private (contacts and activities controlled by parent), manual shares to users, groups,
roles and roles-and-subordinates, owner- and criteria-based sharing rules, account, opportunity and case teams,
an Active territory model and a Planning one that must grant nothing, a sharing set, files on several records.
"""

import time
from typing import Any

from connectors.salesforce.scenario import DOMAIN

# Seed 2 freezes one of the 60 people (generate.py freezes 2% at random).
SEED = 2
USERS = 60
# The person (1-based row of the people table) the suite makes inactive in Salesforce.
INACTIVE_ROW = 8
# generate.PRESET_SIZES["perm"]: half the records shared by hand, 60% with teams, 16 sharing rules.
PERM_BLOCK = {"users": USERS, "accounts": 60, "groups": 16, "territories": 12, "partner_share": 0.3,
              "customers_per_account": 1.0, "manual_share": 0.5, "team_share": 0.6, "rules": 16}


def person(row: int) -> str:
    return f"sf.person{row:02d}@{DOMAIN}"


def spec(admin_email: str) -> dict[str, Any]:
    """``admin_email`` gets row 1, the generated admin (View and Modify All Data): the connector's account."""
    people = [[f"Person {i:02d}", person(i), 0 if i == INACTIVE_ROW else 1, "UTC", f"team{i % 9}"]
              for i in range(1, USERS + 1)]
    people[0][1] = admin_email
    return {"generated": {"seed": SEED, "block": PERM_BLOCK, "now_ms": int(time.time() * 1000), "people": people,
                          "domain": DOMAIN}}


def personas(source: Any, admin_email: str) -> dict[str, str]:
    """Kind of person -> e-mail, read from the org (as the connector's account) rather than assumed: each is
    someone whose access comes a different way."""
    users = source.soql("SELECT Id, Email, UserType, IsActive, UserRoleId FROM User")
    by_email: dict[str, list[dict]] = {}
    for u in users:
        by_email.setdefault((u.get("Email") or "").lower(), []).append(u)
    roles = {r["Id"]: r.get("Name") or "" for r in source.soql("SELECT Id, Name FROM UserRole")}
    frozen = {r["UserId"] for r in source.soql("SELECT UserId FROM UserLogin WHERE IsFrozen = true")}
    territory = {r["UserId"] for r in source.soql("SELECT UserId FROM UserTerritory2Association")}

    def internal(u: dict) -> bool:
        return u.get("UserType") == "Standard" and u.get("IsActive") and u["Id"] not in frozen

    def role(u: dict) -> str:
        return roles.get(u.get("UserRoleId") or "", "")

    found: dict[str, str] = {
        "admin_view_modify_all": admin_email.lower(),
        "view_all_data": person(2),
        "view_all_opportunities_permission_set": person(4),
        "recreated_same_email": person(6),
        "inactive": person(INACTIVE_ROW),
        "deep_role_chain": person(USERS - 1),
        "no_role": person(USERS),
        "no_salesforce_account": f"sf.nobody@{DOMAIN}",
    }
    # One person per kind, each someone no other kind took.
    picks = (
        ("frozen", lambda u: u["Id"] in frozen),
        ("territory_member", lambda u: internal(u) and u["Id"] in territory),
        ("manager", lambda u: internal(u) and "Manager" in role(u)),
        ("rep", lambda u: internal(u) and " Rep " in role(u) and u["Id"] not in territory),
        ("rep_2", lambda u: internal(u) and " Rep " in role(u)),
        ("rep_3", lambda u: internal(u) and " Rep " in role(u)),
        ("partner_portal", lambda u: u.get("UserType") == "PowerPartner"),
        ("customer_portal", lambda u: u.get("UserType") == "PowerCustomerSuccess"),
        ("high_volume_customer", lambda u: u.get("UserType") == "CspLitePortal"),
        ("chatter_free", lambda u: u.get("UserType") == "CsnOnly"),
        ("site_guest", lambda u: u.get("UserType") == "Guest"),
    )
    ordered = sorted(users, key=lambda u: u.get("Email") or "")
    for kind, pred in picks:
        taken = set(found.values())
        for u in ordered:
            mail = (u.get("Email") or "").lower()
            if mail and mail not in taken and len(by_email.get(mail, ())) == 1 and pred(u):
                found[kind] = mail
                break
    return found


PERSONA_KINDS = (
    "admin_view_modify_all", "view_all_data", "view_all_opportunities_permission_set", "recreated_same_email",
    "inactive", "deep_role_chain", "no_role", "frozen", "territory_member", "manager", "rep", "rep_2", "rep_3",
    "partner_portal", "customer_portal", "high_volume_customer", "chatter_free", "site_guest",
    "no_salesforce_account",
)
