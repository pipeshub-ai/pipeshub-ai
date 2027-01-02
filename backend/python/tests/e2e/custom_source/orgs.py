"""An org of our own on a running PipesHub: made here, over the public API, and never any other.

`python orgs.py --address http://localhost:3000 --mail http://localhost:8025 --smtp-host mailpit --out ~/first-org.json`
signs up a new org, invites its people and sets their passwords from the invitation mails. The file it writes is the only
way to run the scenarios on that install: `open_org` refuses an org that this script did not make.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import evidence
import requests
from client import PushClient
from people import Person, ServerTrouble

if TYPE_CHECKING:
    from collections.abc import Callable

MARK = "custom-source-e2e-"
PEOPLE = ("dana", "omar", "bob")
CONNECTOR_TYPE = "Custom Source"
_LINK = re.compile(r"/reset-password#token=([A-Za-z0-9._-]+)")


class NotOurOrg(Exception):
    """The org at this address was not made by this script. Nothing was changed."""


@dataclass
class Mail:
    """The mailbox of the test install (Mailpit's API)."""

    address: str
    used: set[str] = field(default_factory=set)  # links of earlier invitations of the same address

    def password_token(self, email: str, seconds: float = 120) -> str:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            found = requests.get(f"{self.address}/api/v1/search", params={"query": f'to:"{email}"'}, timeout=10)
            found.raise_for_status()
            for message in found.json().get("messages") or []:
                body = requests.get(f"{self.address}/api/v1/message/{message['ID']}", timeout=10).json()
                if (link := _LINK.search(body.get("HTML") or "") or _LINK.search(body.get("Text") or "")) and link.group(1) not in self.used:
                    self.used.add(link.group(1))
                    return link.group(1)
            time.sleep(1)
        raise ServerTrouble(f"no invitation reached {email} in {seconds:.0f} s")


@dataclass
class Source:
    org: Org
    id: str
    client_id: str
    client: PushClient


@dataclass
class Org:
    address: str
    org_id: str
    mark: str
    mail: Mail
    admin: Person
    people: dict[str, Person]
    # Questions about other connectors and Collections of this org, prepared by whoever set the install up (scenario 11)
    baseline: list[dict[str, str]] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    watch: Callable[[str, str, int, Any], None] | None = None  # is shown every answer to a push

    def pinned(self) -> None:
        """Before every write: still signed in to the org we made."""
        if self.admin.org_id != self.org_id:
            raise NotOurOrg(f"signed in to org {self.admin.org_id}, not {self.org_id}")

    def change(self, method: str, path: str, body: object = None, ok: tuple[int, ...] = (200, 201, 202, 204)) -> Any:  # noqa: ANN401
        self.pinned()
        reply = self.admin.call(method, path, json=body)
        if reply.status not in ok:
            raise ServerTrouble(f"{method} {path} as admin: {reply.status} {reply.text[:500]}")
        return reply.json() if reply.text else {}

    # People

    def email(self, name: str) -> str:
        return f"{name}@{self.mark}.example.com"

    def invite(self, name: str) -> Person:
        email, password = self.email(name), new_password()
        self.change("POST", "/api/v1/users/bulk/invite", {"emails": [email], "role": "member"})
        token = self.mail.password_token(email)
        done = requests.post(f"{self.address}/api/v1/userAccount/password/reset/token", json={"password": password},
                             headers={"Authorization": f"Bearer {token}"}, timeout=60)
        if not done.ok:
            raise ServerTrouble(f"password of {email}: {done.status_code} {done.text[:300]}")
        person = Person(self.address, email, password, name)
        person.sign_in()
        if person.org_id != self.org_id:
            raise NotOurOrg(f"{email} is in org {person.org_id}, not {self.org_id}")
        self.people[name] = person
        return person

    # Sources

    def new_source(self, name: str) -> Source:
        made = self.change("POST", "/api/v1/connectors", {
            "connectorType": CONNECTOR_TYPE, "instanceName": f"{name} {secrets.token_hex(3)}", "scope": "team"})
        source_id = made["connector"]["connectorId"]
        self.sources.append(Source(self, source_id, "", None))  # so that clean_up removes it also without a credential
        self.sources[-1] = source = self.credential(source_id)
        return source

    def credential(self, source_id: str) -> Source:
        made = self.change("POST", f"/api/v1/connectors/{source_id}/ingest-admin/credentials", {}, ok=(201,))
        client = PushClient(self.address, source_id, made["clientId"], made["clientSecret"])
        client.watch = self.watch
        return Source(self, source_id, made["clientId"], client)

    def pause(self, source: Source, *, paused: bool = True) -> None:
        self.change("POST", f"/api/v1/connectors/{source.id}/toggle", {"type": "sync", "enabled": not paused})

    def remove(self, source: Source, seconds: float = 600) -> None:
        """Returns when PipesHub says the source is gone."""
        self.change("DELETE", f"/api/v1/connectors/{source.id}")
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            left = self.admin.call("GET", f"/api/v1/connectors/{source.id}/deletion")
            if left.status == 404:
                self.sources = [s for s in self.sources if s.id != source.id]
                return
            if left.json().get("status") != "DELETING":
                raise AssertionError(f"the source came back after its removal failed: {left.text[:500]}")
            time.sleep(1)
        raise AssertionError(f"the source is not gone after {seconds:.0f} s")

    def clean_up(self) -> None:
        for source in list(self.sources):
            self.remove(source)


def new_password() -> str:
    return f"Aa1!{secrets.token_urlsafe(18)}"


def make_org(address: str, mail: str, smtp_host: str, smtp_port: int = 1025,
             keep: Callable[[Org], None] = lambda _: None) -> Org:
    """Signs up. An install that already has its one org refuses this, so nothing that exists can be taken over."""
    address, mark = address.rstrip("/"), MARK + secrets.token_hex(4)
    admin = Person(address, f"admin@{mark}.example.com", new_password(), "admin")
    made = requests.post(f"{address}/api/v1/org", timeout=60, json={
        "accountType": "business", "registeredName": mark, "shortName": mark, "contactEmail": admin.email,
        "adminFullName": "Admin", "password": admin._password, "sendEmail": False,
        # An install asks for the token its operator set; one that does not know the field is not told.
        **({"setupToken": os.environ["PIPESHUB_SETUP_TOKEN"]} if os.environ.get("PIPESHUB_SETUP_TOKEN") else {})})
    evidence.note("admin", "POST", "/api/v1/org", mark, made.status_code, made.text)
    if not made.ok:
        raise NotOurOrg(f"no new org can be made at {address}: {made.status_code} {made.text[:300]}")
    org = Org(address, made.json()["_id"], mark, Mail(mail.rstrip("/")), admin, {})
    keep(org)  # before anything that can fail: its password must not get lost
    # The test mail server offers no encryption, which an install may ask to have said; one that does not know the field drops it.
    org.change("POST", "/api/v1/configurationManager/smtpConfig",
               {"host": smtp_host, "port": smtp_port, "fromEmail": admin.email, "allowUnencrypted": True})
    return org


def outside_git(path: Path) -> Path:
    """Looks for `.git` itself: the git command may be missing, or refuse the folder, and that must not count as "outside"."""
    path = path.expanduser().resolve()
    if any((folder / ".git").exists() for folder in path.parents):
        raise SystemExit(f"{path} is inside a git repository; it would hold passwords")
    return path


def save(org: Org, path: Path) -> None:
    """Holds passwords: outside any git repository, and for this user only. Never written over another org's file."""
    path = outside_git(path)
    if path.exists() and json.loads(path.read_text())["orgId"] != org.org_id:
        raise SystemExit(f"{path} belongs to another org")
    with os.fdopen(os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w") as out:
        json.dump({"address": org.address, "orgId": org.org_id, "mark": org.mark, "mail": org.mail.address,
                   "people": {p.name: {"email": p.email, "password": p._password} for p in (org.admin, *org.people.values())},
                   "baseline": org.baseline}, out, indent=2)


def open_org(path: Path, address: str) -> Org:
    kept = json.loads(path.expanduser().read_text())
    if kept["address"] != address.rstrip("/"):
        raise NotOurOrg(f"{path} belongs to {kept['address']}, not to {address}")
    people = {n: Person(address, p["email"], p["password"], n) for n, p in kept["people"].items()}
    org = Org(kept["address"], kept["orgId"], kept["mark"], Mail(kept["mail"]), people.pop("admin"), people, kept.get("baseline", []))
    check_ours(org)
    return org


def check_ours(org: Org) -> None:
    """The session, the org's own answer and its name must all be the org this script made."""
    about = org.admin.call("GET", "/api/v1/org")
    body = about.json() if about.status == 200 else {}
    if not org.mark.startswith(MARK) or org.admin.org_id != org.org_id or body.get("_id") != org.org_id or body.get("registeredName") != org.mark:
        raise NotOurOrg(f"the org at {org.address} is {body.get('registeredName')!r} ({body.get('_id')}), not one made by orgs.py")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--address", required=True, help="where people open PipesHub")
    parser.add_argument("--mail", required=True, help="Mailpit's address, as seen from here")
    parser.add_argument("--smtp-host", required=True, help="Mailpit's name, as seen from PipesHub")
    parser.add_argument("--smtp-port", type=int, default=1025)
    parser.add_argument("--out", required=True, type=Path)
    given = parser.parse_args()
    if outside_git(given.out).exists():  # before the sign-up, which an install allows once
        raise SystemExit(f"{given.out} exists already")
    ours = make_org(given.address, given.mail, given.smtp_host, given.smtp_port,
                    keep=lambda org: save(org, given.out))  # an install takes one sign-up only
    for who in PEOPLE:
        ours.invite(who)
        save(ours, given.out)
