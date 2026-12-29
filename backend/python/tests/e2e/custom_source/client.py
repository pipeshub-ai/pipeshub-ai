"""Pushes into one PipesHub source over plain HTTP, as a client would write it from the public description of the API.

Sending anything again is always safe, so every doubt ends in sending it again.
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from typing import TYPE_CHECKING, Any

import evidence
import requests

if TYPE_CHECKING:
    from collections.abc import Callable

ENTRIES_PER_REQUEST = 100
GRANTS_PER_REQUEST = 10_000
ROOM = 64 * 1024  # for the braces around the entries
BYTES_PER_REQUEST = 8 * 1024 * 1024 - ROOM
URGENT = {"/access/changes", "/items/access", "/delete"}  # at most 1 MB, so that access is taken away quickly
BYTES_PER_URGENT_REQUEST = 1024 * 1024 - ROOM
BUSY = (429, 503)
TRY_AGAIN = (408, *BUSY, 500, 502, 504)

Entry = dict[str, Any]


class Refused(Exception):
    """PipesHub answered the whole request with an error that sending it again will not change."""

    def __init__(self, path: str, response: requests.Response) -> None:
        self.status = response.status_code
        self.headers = response.headers
        try:
            error = response.json().get("error") or {}
        except (ValueError, AttributeError):
            error = {}
        error = error if isinstance(error, dict) else {}
        self.reason, self.details = error.get("reasonCode"), error.get("details") or {}
        self.request_id = error.get("requestId")
        self.results: list[Entry | None] = []  # entries saved by earlier rounds of the same call
        super().__init__(f"{path}: {self.status} {self.reason} {response.text[:500]}")


class GaveUp(Exception):
    """PipesHub or its storage did not take it in time. Run it again later."""

    results: list[Entry | None] = []


def no_content(reason: str) -> Entry:
    """An item that has only a title."""
    return {"none": reason}


class PushClient:
    def __init__(self, address: str, source_id: str, client_id: str, client_secret: str, *, give_up_after: float = 1800,
                 sleep: Any = time.sleep) -> None:  # noqa: ANN401
        self.address = address.rstrip("/")
        self.root = f"{self.address}/api/v1/connectors/{source_id}/ingest"
        self.source_id, self.client_id, self._secret = source_id, client_id, client_secret
        self.give_up_after, self._sleep = give_up_after, sleep
        self._auth: dict[str, str] = {}
        self.watch: Callable[[str, str, int, Any], None] | None = None  # is shown every answer

    # One request

    def sign_in(self) -> None:
        response = requests.post(f"{self.address}/api/v1/oauth2/token", timeout=60, data={
            "grant_type": "client_credentials", "scope": "connector:ingest",
            "client_id": self.client_id, "client_secret": self._secret})
        evidence.note("client", "POST", "/oauth2/token", "", response.status_code, "")
        if not response.ok:
            raise Refused("/oauth2/token", response)
        self._auth = {"Authorization": "Bearer " + response.json()["access_token"]}

    def _pause(self, seconds: float) -> None:
        self._sleep(seconds * random.uniform(1, 1.3))  # so that many clients do not return together

    def call(self, method: str, path: str, body: object = None) -> Entry:
        if not self._auth:
            self.sign_in()
        renewed, asked, tries, end = False, False, 0, time.monotonic() + self.give_up_after
        while not asked or (tries < 8 and time.monotonic() < end):  # once, however short the time
            wait = min(2**tries, 60)
            asked, tries = True, tries + 1
            try:
                response = requests.request(method, self.root + path, json=body, headers=self._auth, timeout=60)
            except (requests.ConnectionError, requests.Timeout) as e:
                evidence.note("client", method, path, body, type(e).__name__, "")
                self._pause(wait)
                continue
            evidence.note("client", method, path, body, response.status_code, response.text)
            if self.watch and response.status_code not in TRY_AGAIN:
                self.watch(method, path, response.status_code, response.json())
            if response.status_code == 401 and not renewed:  # a token lasts one hour
                self.sign_in()
                renewed = True
            elif response.status_code in TRY_AGAIN:
                if response.status_code in BUSY:  # "later", not "failed": does not use up a try
                    tries -= 1
                after = response.headers.get("Retry-After", "")
                self._pause(int(after) if after.isdigit() else wait)
            elif response.ok:
                return response.json()
            else:
                raise Refused(path, response)
        raise GaveUp(f"{path}: PipesHub did not take it in time")

    # Many entries

    def push(self, path: str, name: str, entries: list[Any]) -> list[Entry]:
        """Send any number of entries. One result each, in order: look at every result that has an "error"."""
        results: list[Entry] = []
        for part in _parts(entries, BYTES_PER_URGENT_REQUEST if path in URGENT else BYTES_PER_REQUEST):
            try:
                results += self._push_part(path, name, part)
            except (Refused, GaveUp) as e:
                e.results = [*results, *e.results]
                raise
        return results

    def _push_part(self, path: str, name: str, entries: list[Any]) -> list[Entry]:
        results: list[Entry | None] = [None] * len(entries)
        todo, wait = list(range(len(entries))), 1
        end, fewest = time.monotonic() + self.give_up_after, float("inf")
        while todo:
            try:
                answer = self.call("POST", path, {name: [entries[i] for i in todo]})
            except (Refused, GaveUp) as e:
                e.results = results
                raise
            later: list[tuple[int, float]] = []
            left = fewest
            for result in answer["results"]:
                place = todo[result["index"]]
                results[place] = result
                error = result.get("error") or {}
                left = min(left, (error.get("details") or {}).get("removalsLeft", left))
                if error.get("retryable"):  # send only those again
                    later.append((place, error.get("retryAfterSeconds", wait)))
            if len(later) < len(todo) or left < fewest:  # it moves forward, however slowly
                end, fewest = time.monotonic() + self.give_up_after, left
            todo = [place for place, _ in later]
            if not todo or time.monotonic() > end:
                break
            self._pause(max(seconds for _, seconds in later))
            wait = min(wait * 2, 60)
        return [r if r is not None else {} for r in results]

    def delete(self, deletes: list[Entry], still_gone: Callable[[Entry], bool]) -> list[Entry]:
        """A delete older than what is stored was not carried out, and the entry is still readable. So the source is asked
        once more, and if the entry is still gone there, the delete goes again with a version that is high enough."""
        results = self.push("/delete", "deletes", deletes)
        again = [i for i, r in enumerate(results) if (r.get("error") or {}).get("code") in ("stale_version", "version_conflict")
                 and still_gone(deletes[i])]
        if again:
            higher = []
            for i in again:
                stored = results[i]["error"].get("details") or {}
                higher.append({**deletes[i], "version": max(deletes[i]["version"], stored.get("currentVersion", 0), stored.get("deleteVersion", -1) + 1)})
            for i, result in zip(again, self.push("/delete", "deletes", higher), strict=True):
                results[i] = {**result, "index": i}
        return results

    # Files

    def upload(self, item_id: str, file_name: str, data: bytes, *, sha256: str | None = None, size: int | None = None) -> Entry:
        """Ask for a link, send the file, finish. The last result: a `contentRef` to push with, or an error."""
        asked = self.push("/uploads", "uploads", [{
            "entity": "item", "id": item_id, "fileName": file_name, "size": len(data) if size is None else size,
            "sha256": sha256 or hashlib.sha256(data).hexdigest()}])[0]
        if asked.get("result") != "waiting":
            return asked
        self._put(asked, data)
        return self.push("/uploads/complete", "uploads", [asked["uploadId"]])[0]

    def _put(self, link: Entry, data: bytes) -> None:
        for wait in (1, 2, 4, 8, 16):
            try:  # the link is the permission: no PipesHub token goes to the storage
                response = requests.request(link.get("method", "PUT"), link["url"], data=data, headers=link["headers"], timeout=300)
                evidence.note("client", "PUT", link["url"], f"{len(data)} bytes", response.status_code, "")
                if response.ok:
                    return
            except (requests.ConnectionError, requests.Timeout) as e:
                evidence.note("client", "PUT", link["url"], f"{len(data)} bytes", type(e).__name__, "")
            self._pause(wait)
        raise GaveUp("storage did not take the file; upload it again for a fresh link")

    # Reading back

    def about(self) -> Entry:
        return self.call("GET", "")

    def status(self, ids: list[str], name: str = "items") -> list[Entry]:
        return self.push("/status", name, ids)

    def problems(self) -> list[Entry]:
        """Every page of `GET /problems`."""
        found, cursor = [], None
        while True:
            page = self.call("GET", "/problems" + (f"?cursor={cursor}" if cursor else ""))
            found += page["problems"]
            cursor = page.get("nextCursor")
            if not cursor:
                return found


def _parts(entries: list[Any], most_bytes: int = BYTES_PER_REQUEST) -> list[list[Any]]:
    """100 entries, 10,000 grants or the most bytes, whichever comes first."""
    parts: list[list[Any]] = []
    count = grants = size = 0
    for entry in entries:
        given = entry if isinstance(entry, dict) else {}
        own_grants = len((given.get("access") or {}).get("grants", ())) + len(given.get("add", ())) + len(given.get("remove", ()))
        own_size = len(json.dumps(entry).encode()) + 2
        if not parts or count == ENTRIES_PER_REQUEST or grants + own_grants > GRANTS_PER_REQUEST or size + own_size > most_bytes:
            parts.append([])
            count = grants = size = 0
        parts[-1].append(entry)
        count, grants, size = count + 1, grants + own_grants, size + own_size
    return parts
