# pyright: ignore-file

"""Who may open what, for the ``gmail_sim`` suites: at least 15 PipesHub people against the Gmail simulator.

The oracle is ``GET /_sim/gmail/expected``. A person may open, of each message copy in a mailbox they can sign in
to and outside trash and spam:

  * the message (a MAIL record);
  * each of its attachments (a FILE record, ``<message id>~<part>``);
  * each Drive file linked in it (a FILE record per mailbox, ``gdrive:<user id>:<file id>``). The personal
    connector makes none when its sign-in covers Gmail only, as here: it could never download the file.

So PipesHub lists more items for a person than Gmail has messages: the extra ones are exactly these FILE records,
which inherit their message's grant.

A world reuses the Drive simulator suite's machinery (syncs, listing, opening records, accounts).
"""

from __future__ import annotations

import asyncio
import os
from collections import Counter, defaultdict
from collections.abc import Iterable
from typing import Any

import requests
from connectors.gmail.gmail_users import ensure_active_user
from connectors.google_drive_workspace.drive_sim_world import (
    REFUSE_SAMPLE,
    SETTLE_POLL_SEC,
    SETTLE_TIMEOUT_SEC,
    DriveWorld,
)
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, log_in_existing_user

NOT_SYNCED = {"TRASH", "SPAM"}


class SourceWorld(DriveWorld):
    """A connector over a simulated source, compared with "person -> external record ids they may open"."""

    async def differences_from(self, expected: dict[str, set[str]], *, exact_records: bool) -> list[str]:
        records = await self.records()
        by_ext: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in records:
            by_ext[r["externalRecordId"]].append(r)
        ext_of = {r["id"]: r["externalRecordId"] for r in records}
        everything = set().union(*expected.values()) if expected else set()
        problems = [f"DUPLICATE {ext} x{len(rs)}" for ext, rs in by_ext.items() if len(rs) > 1]
        problems += [f"MISSING {ext}" for ext in sorted(everything - set(by_ext))]
        if exact_records:
            problems += [f"STALE-RECORD {ext}" for ext in sorted(set(by_ext) - everything)]
        to_open: list[tuple[str, str]] = []
        for email, user in self.people.items():
            may = expected.get(email, set())
            listed = {ext_of[i] for i in await asyncio.to_thread(self.kh_listing, user) if i in ext_of}
            problems += [f"LEAK {email} lists {ext}" for ext in sorted(listed - may)]
            problems += [f"DENIED {email} does not list {ext}" for ext in sorted((may - listed) & set(by_ext))]
            outside = sorted(set(by_ext) - may)
            sample = outside[:: max(1, len(outside) // REFUSE_SAMPLE)][:REFUSE_SAMPLE]
            to_open += [(email, by_ext[ext][0]["id"]) for ext in sorted(may & set(by_ext)) + sample]
        for (email, rid), status in (await self._opens(to_open)).items():
            ext = ext_of[rid]
            if ext in expected.get(email, set()):
                if status != 200:
                    problems.append(f"DENIED {email} cannot open {ext}: HTTP {status}")
            elif status == 200:
                problems.append(f"LEAK {email} opens {ext}")
            elif status not in NO_ACCESS_STATUSES:
                problems.append(f"UNSETTLED {email} {ext}: HTTP {status}")
        return problems

    async def assert_people_see(self, label: str, expected: dict[str, set[str]], *, exact_records: bool = True) -> None:
        deadline = asyncio.get_running_loop().time() + SETTLE_TIMEOUT_SEC
        while True:
            problems = await self.differences_from(expected, exact_records=exact_records)
            if not problems or asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        kinds = dict(Counter(p.split()[0] for p in problems))
        assert not problems, f"{label}: PipesHub differs from the source ({kinds}):\n  " + "\n  ".join(problems[:40])

    def index_as(self, email: str, record_id: str) -> None:
        """Manual indexing, asked by a person who may open the record."""
        user = self.people[email]
        resp = requests.post(f"{user.base_url}{self.client._reindex_record_path(record_id)}", headers=user.headers,
                             json={}, timeout=user.timeout)
        assert resp.ok, f"index on demand as {email}: HTTP {resp.status_code} {resp.text[:200]}"

    async def external_ids(self) -> set[str]:
        return {r["externalRecordId"] for r in await self.records()}

    async def record_ids(self) -> dict[str, str]:
        return {r["externalRecordId"]: r["id"] for r in await self.records()}


def message_items(msg: dict[str, Any], *, drive_links: bool = True) -> set[str]:
    """The records one message copy of the oracle makes."""
    links = {f"gdrive:{msg['owner_id']}:{d['id']}" for d in msg["drive_links"]} if drive_links else set()
    return {msg["id"], *(f"{msg['id']}~{a['part']}" for a in msg["attachments"]), *links}


def gmail_access(
    oracle: dict[str, Any], emails: Iterable[str], *, keep: Any = None, drive_links: bool = True
) -> dict[str, set[str]]:
    """Per person, the records the simulator's oracle lets them open (``keep(message)``: a sync filter)."""
    out: dict[str, set[str]] = {e: set() for e in emails}
    for msg in oracle["messages"]:
        if set(msg["labels"]) & NOT_SYNCED or (keep and not keep(msg)):
            continue
        for reader in msg["readers"]:
            if reader.lower() in out:
                out[reader.lower()] |= message_items(msg, drive_links=drive_links)
    return out


async def sim_accounts(client: Any, users_client: Any, graph: Any, emails: Iterable[str]) -> dict[str, SecondUser]:
    """A logged-in PipesHub account per address, active in the graph; reserved example domains only (no mail is
    sent), kept after the run as the Gmail suites keep theirs."""
    client._ensure_access_token()
    out = {}
    for email in emails:
        assert email.endswith((".example.com", ".example")), f"not a test address: {email}"
        out[email] = log_in_existing_user(client, await ensure_active_user(users_client, graph, email), email)
    return out


def admin_login(client: Any) -> SecondUser:
    """The org admin who creates the connectors, as a probed person."""
    client._ensure_access_token()
    return SecondUser(user_id="", graph_id="", email=os.environ["PIPESHUB_TEST_USER_EMAIL"].lower(),
                      token=client._headers()["Authorization"].split()[-1], base_url=client.base_url,
                      timeout=client.timeout_seconds)
