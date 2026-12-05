# pyright: ignore-file

"""The Zoom account the zoom_sim tests start from (the document is the connectors-simulator's
``PUT /_sim/zoom/scenario``, ``connsim.sources.zoom.model.Account.load_scenario``; it grows the simulator harness's
``account()``, harness/zoom/scenarios.py).

One job: a Zoom account with every way to reach a meeting in known places, and one person per way. Ages are days
before the run; the connector reads the last 180 days (ZOOM_REPORT_MAX_HISTORY_DAYS), so no meeting sits near that
edge except one far past it.

  ann    the account owner the connector signs in as (the sync account). The PipesHub admin who creates the
         connector is linked to her, so the admin opens what ann may read. She has no PipesHub account herself.
  bob    a Zoom admin: an account admin reads nothing more than a member (PipesHub grants by meeting, not by role);
         a participant of standup s1 and of the webinar; hosts "many" (seven participants, for paging)
  cara   hosts review and planning; a participant of standup s3
  dan    deactivated: hosts oneoff (not synced: Zoom lists active users only), a participant of planning
  eve    invited (pending), never signed in: an invitee of planning
  fay    only an alternative host (standup, and the webinar, whose settings Zoom does not serve)
  gus    only an invitee (standup, and the webinar)
  hal    only a participant (standup s2, whose UUID needs double encoding; planning p2), and an alternative host
         of the deleted retro series
  ivy    an active member nobody invites: reads nothing
  jon    hosts a webinar; a participant of retro
  kim    a participant of review, of oneoff (whose host is deactivated) and an invitee of the deleted retro series
  lea    an alternative host of planning; her role changes in a test
  max    hosts retro, a series deleted after it was held (its settings are gone: only host and participants read)
  nia    only a participant of a standup held 200 days ago, past the connector's window: reads nothing
  oli    hosts a meeting he was alone in (the report lists only meetings with two or more participants)
  guest  not a Zoom user (an external participant of standup s1, by address)

Every person but ann has a PipesHub account with the same email (sim_world.py). PipesHub opens a team connector's
records only to people linked to it, and the connector links the account's active users, so dan (deactivated),
eve (pending) and guest (external) open nothing although the meetings list them.
"""

from __future__ import annotations

import copy
from typing import Any

DOMAIN = "simcorp.example.com"
SYNC_ACCOUNT = "ann"
KEYS = ("ann", "bob", "cara", "dan", "eve", "fay", "gus", "hal", "ivy", "jon", "kim", "lea", "max", "nia", "oli")
STATUS = {"dan": "inactive", "eve": "pending"}
ROLE = {"ann": "owner", "bob": "admin"}
GUEST = f"zoomit-guest@{DOMAIN}"
# A participant with no address (a phone caller) and one outside the organisation, without a PipesHub account.
PHONE_CALLER = {"name": "Phone caller"}
OUTSIDER = {"email": "visitor@partner.example", "name": "Visitor"}


def email(key: str) -> str:
    return GUEST if key == "guest" else f"zoomit-{key}@{DOMAIN}"


USERS = [{"key": k, "email": email(k), "first_name": f"Zoom IT {k.title()}", "last_name": "",
          "status": STATUS.get(k, "active"), "role": ROLE.get(k, "member"), "created_days_ago": 400,
          "webinar": k == "jon"} for k in KEYS]
# People with a PipesHub account: everyone but the sync account, plus the external guest.
PEOPLE = [k for k in KEYS if k != SYNC_ACCOUNT] + ["guest"]


def _p(*keys: str) -> list[dict[str, Any]]:
    return [{"user": k} for k in keys]


MEETINGS = [
    {"key": "standup", "host": "ann", "topic": "Zoom IT standup", "type": 8, "alt_hosts": ["fay"],
     "invitees": ["gus", "visitor@partner.example"],
     "instances": [
         {"key": "s1", "days_ago": 3, "transcript": "ready", "recording": {"kinds": "VAC"},
          "participants": _p("bob") + [{"email": GUEST, "name": "Guest"}, PHONE_CALLER, OUTSIDER]},
         # A UUID beginning with '/': Zoom wants it encoded twice in a path.
         {"key": "s2", "days_ago": 10, "uuid": "/zoomItSlashyUuid0001==", "transcript": "ready",
          "participants": _p("hal")},
         {"key": "s3", "days_ago": 40, "recording": {"state": "trash"}, "participants": _p("cara")},
         # The host alone: not in the report.
         {"key": "s4", "days_ago": 2, "participants": []},
         # Past the connector's 180 days.
         {"key": "s5", "days_ago": 200, "participants": _p("nia")}]},
    {"key": "review", "host": "cara", "topic": "Zoom IT design review", "type": 2,
     "instances": [{"key": "r1", "days_ago": 5, "recording": True, "transcript": "deleted",
                    "participants": _p("ann", "kim")}]},
    {"key": "planning", "host": "cara", "topic": "Zoom IT planning", "type": 8, "alt_hosts": ["lea"],
     "invitees": ["eve"],
     "instances": [{"key": "p1", "days_ago": 20, "participants": _p("dan")},
                   {"key": "p2", "days_ago": 60, "participants": _p("hal", "dan")}]},
    {"key": "oneoff", "host": "dan", "topic": "Zoom IT deactivated host", "type": 2,
     "instances": [{"key": "g1", "days_ago": 4, "participants": _p("ann", "kim")}]},
    {"key": "webinar", "host": "jon", "topic": "Zoom IT webinar", "kind": "webinar", "alt_hosts": ["fay"],
     "invitees": ["gus"],
     "instances": [{"key": "w1", "days_ago": 7, "participants": _p("bob", "max")}]},
    {"key": "retro", "host": "max", "topic": "Zoom IT retro", "type": 2, "alt_hosts": ["hal"], "invitees": ["kim"],
     "deleted": True,
     "instances": [{"key": "x1", "days_ago": 15, "participants": _p("jon")}]},
    {"key": "solo", "host": "oli", "topic": "Zoom IT alone", "type": 2,
     "instances": [{"key": "o1", "days_ago": 6, "participants": []}]},
    {"key": "many", "host": "bob", "topic": "Zoom IT all hands ünïcødé 🚀", "type": 2,
     "instances": [{"key": "m1", "days_ago": 12, "transcript": "ready",
                    "participants": _p("cara", "fay", "gus", "hal", "jon", "kim", "lea")}]},
]


def base_account(now_iso: str) -> dict[str, Any]:
    """The account, its clock at ``now_iso`` (the connector reads the wall clock's last 180 days)."""
    return copy.deepcopy({"seed": 31, "domain": DOMAIN, "now": now_iso, "account": {"name": "SimCorp"},
                          "oauth": {"user": SYNC_ACCOUNT}, "users": USERS, "meetings": MEETINGS})
