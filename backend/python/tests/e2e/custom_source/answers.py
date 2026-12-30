"""Puts the same questions to PipesHub as every person, and compares each answer with the CRM's own.

Three rules keep a wrong answer from passing:
- what somebody may not read is looked for in the whole answer, not only in the list of hits, and by words the question
  did not contain;
- "not found" counts only when somebody who may read it does find it, in the same way;
- access that was taken away is checked at once, without waiting.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from client import GaveUp, Refused
from people import Person, Reply
from source_app.crm import Crm, Entry, Folder
from source_app.export import file_of, url

INDEX_SECONDS = 600
CHAT_TRIES = 3


@dataclass
class Seen:
    """What one way of looking gave: the raw answer, and the words the question itself contained."""

    reply: Reply
    asked: tuple[str, ...]


Way = Callable[[Person, Entry, str], Seen]


def _search(by: str, api: bool) -> Way:
    def look(person: Person, entry: Entry, _record: str) -> Seen:
        query = entry.title if by == "title" else entry.code
        return Seen(person.search(query, api=api), (entry.word,) if by == "title" else (entry.code,))
    return look


def _tool_search(person: Person, entry: Entry, _record: str) -> Seen:
    return Seen(person.tool("pipeshub_search", query=entry.title, limit=20), (entry.word,))


def _chat(person: Person, entry: Entry, _record: str) -> Seen:
    return Seen(Reply(200, person.ask(f"What is the shipping code of {entry.word}?").raw), (entry.word,))


def _download(person: Person, entry: Entry, record: str) -> Seen:
    reply = person.download(record)
    if entry.kind == "file" and reply.status == 200 and reply.data != file_of(entry):
        raise AssertionError(f"{person.name} downloaded something else than the file of {entry.title}")
    return Seen(reply, ())


def _tool_download(person: Person, _entry: Entry, record: str) -> Seen:
    reply = person.tool("pipeshub_download_record", recordId=record)
    return Seen(Reply(reply.status, reply.text + reply.data.decode("latin-1")), ())


QUICK: dict[str, Way] = {
    "search by title": _search("title", api=False),
    "search by content": _search("content", api=False),
    "find by link": lambda p, e, _r: Seen(p.lookup(url(e)), (e.id,)),
    "open": lambda p, _e, r: Seen(p.record(r), ()),
    "read": lambda p, _e, r: Seen(p.content(r), ()),
    "download": _download,
}
DEEP: dict[str, Way] = {
    "public API by title": _search("title", api=True),
    "public API by content": _search("content", api=True),
    "MCP search": _tool_search,
    "MCP read": lambda p, _e, r: Seen(p.tool("pipeshub_get_record_content", recordId=r), ()),
    "MCP download": _tool_download,
    "chat": _chat,
}
BY_RECORD = ("open", "read", "download", "MCP read", "MCP download")
#: These give the text itself.
BY_CONTENT = ("read", "download", "MCP read", "MCP download", "chat")
#: A search takes the nearest passages, whatever is asked: these count only when the entry's own passages hold the words asked for.
BY_PASSAGE = ("search by content", "public API by content")
BY_TEXT = ("search by content", "public API by content", "read", "download", "MCP read", "MCP download", "chat")


class Answers:
    def __init__(self, crm: Crm, people: dict[str, Person], *, index_seconds: float = INDEX_SECONDS, step: float = 2) -> None:
        self.crm, self.people = crm, people
        self.index_seconds, self.step = index_seconds, step
        self.records: dict[str, str] = {}  # PipesHub's id of an entry, learned from somebody who may read it
        self.pushed: dict[str, str] = {}  # the same id, as the push answered it: so also of what nobody may read
        self.asked = 0
        self.seen: set[str] = set()  # the codes that a search did show in an entry's text
        self.stored: Callable[[list[str]], list[dict[str, Any]]] | None = None  # what the push API says of items

    # Everybody, everything

    def compare(self, *entries: Entry, deep: bool = False, people: tuple[str, ...] = ()) -> None:
        """Every answer of every person equals the CRM's. Those who may not read are asked first, at once, and again at the end."""
        entries = entries or tuple(self.crm.entries.values())
        names = people or tuple(self.people)
        ways = {**QUICK, **DEEP} if deep else QUICK
        outside = [(n, e) for e in entries for n in names if n not in self.crm.readers(e.id)]
        for name, entry in outside:
            self.finds_nothing(name, entry, QUICK)
        for entry in entries:
            for name in sorted(self.crm.readers(entry.id) & set(names)):
                self.finds(name, entry, ways)
        for name, entry in outside:
            self.finds_nothing(name, entry, ways)
        for name in names:
            self.no_hidden_names(name)

    def finds(self, name: str, entry: Entry, ways: dict[str, Way] | None = None) -> None:
        self.learn(name, entry)
        for how, look in (ways or QUICK).items():
            if entry.kind == "company" and how in BY_TEXT:  # it has no text
                continue
            tries = CHAT_TRIES if how == "chat" else 1  # a model sometimes leaves the answer out
            for _ in range(tries):
                seen = self._look(look, name, entry)
                self._leaks_nothing(name, how, seen)  # every try: one that is asked again is not forgotten
                if seen.reply.status == 200 and self._shows(how, seen, entry):
                    break
            else:
                raise AssertionError(f"{name} should find {entry.title} by {how}: {seen.reply.status} {seen.reply.text[:600]}")

    def finds_nothing(self, name: str, entry: Entry, ways: dict[str, Way] | None = None) -> None:
        """Nor any hint that there is something: a direct link answers exactly as one that never existed."""
        for how, look in (ways or QUICK).items():
            if how in BY_RECORD:
                if not self._record(entry):  # never stored, so there is no link to try
                    continue
                seen = self._look(look, name, entry)
                never = look(self.people[name], entry, str(uuid.uuid4()))
                if not seen.reply.refused or _shape(seen.reply, self._record(entry)) != _shape(never.reply):
                    raise AssertionError(f"{name} may not read {entry.title}, and {how} answered {seen.reply.status} "
                                         f"{seen.reply.text[:400]}; for a link that never existed: {never.reply.status} {never.reply.text[:400]}")
            else:
                seen = self._look(look, name, entry)
                # "Nothing found" is an answer. Any other refusal means that nothing was looked for, so it shows nothing
                if seen.reply.status not in (200, 404) and "HTTP 404" not in seen.reply.text:
                    raise AssertionError(f"{name} could not ask by {how}: {seen.reply.status} {seen.reply.text[:600]}")
            self._leaks_nothing(name, how, seen, entry)

    def _look(self, look: Way, name: str, entry: Entry) -> Seen:
        self.asked += 1
        return look(self.people[name], entry, self._record(entry))

    def _record(self, entry: Entry) -> str:
        return self.pushed.get(entry.id) or self.records.get(entry.id, "")

    # One answer

    def _shows(self, how: str, seen: Seen, entry: Entry) -> bool:
        text = seen.reply.text.lower()
        if how in BY_PASSAGE:
            return entry.code.lower() in passages(seen.reply, self._record(entry))
        if how in BY_CONTENT:  # the title or the id alone does not show that the text was given
            if entry.kind == "file" and how == "download":  # its bytes were compared, and may not spell the codes
                return True
            if how == "MCP download" and entry.kind == "file" and file_of(entry).decode("latin-1").lower() in text:
                return True
            return any(code and code.lower() in text for code in (entry.code, entry.second_code))
        marks = (entry.word, entry.id, entry.code, entry.second_code, self._record(entry))
        return any(mark and mark not in seen.asked and mark.lower() in text for mark in marks)

    def _leaks_nothing(self, name: str, how: str, seen: Seen, *also: Folder | Entry) -> None:
        """No word of anything this person may not read, wherever in the answer it stands."""
        text = seen.reply.text.lower()
        for thing in {t.id: t for t in (*also, *self.crm.entries.values(), *self.crm.folders.values())}.values():
            # What was asked for by name counts also when the source lists this person: an account that came back waits
            if name in self.crm.readers(thing.id) and not any(thing.id == asked.id for asked in also):
                continue
            marks = [thing.word, thing.id] if isinstance(thing, Folder) else [
                thing.word, thing.id, thing.code, thing.second_code, self._record(thing)]
            for mark in marks:
                if mark and mark not in seen.asked and mark.lower() in text:
                    raise AssertionError(f"LEAK: {name} may not read {thing.title}, and {how} showed '{mark}': {seen.reply.text[:1500]}")

    def no_hidden_names(self, name: str, *also: Folder | Entry) -> None:
        """Walking through folders, and asking for them by name, names no folder or entry this person may not read.
        `also` is what this person may not read although the source lists them."""
        person = self.people[name]
        walked = person.browse()
        if walked.status != 200:  # a refusal names nothing, so it shows nothing about what a person may walk through
            raise AssertionError(f"{name} could not browse: {walked.status} {walked.text[:600]}")
        self._leaks_nothing(name, "browse", Seen(walked, ()), *also)
        for thing in (*also, *(f for f in self.crm.folders.values() if name not in self.crm.readers(f.id))):
            self._leaks_nothing(name, "search by name", Seen(person.names(thing.title), ()), *also)

    # Waiting for what must appear

    def learn(self, name: str, entry: Entry) -> str:
        """Waits until this person finds the entry by its title and its text as it is now, and keeps its record id for the direct links."""
        end = time.monotonic() + self.index_seconds
        while True:
            reply = self.people[name].search(entry.title)
            record = record_of(reply, entry)
            if record and (not entry.text or entry.code.lower() in passages(self.people[name].search(entry.code), record)):
                self.seen |= {entry.code} if entry.text else set()
                if self.pushed.get(entry.id, record) != record:
                    raise AssertionError(f"{entry.title}: the push answered record {self.pushed[entry.id]}, and search shows {record}")
                self.records[entry.id] = record
                return record
            stored = self._stored(entry)
            state = stored.get("indexing")
            # For good, so waiting longer changes nothing. Finished with a reason means: without its text.
            if state in ("FAILED", "FILE_TYPE_NOT_SUPPORTED") or (state == "COMPLETED" and stored.get("indexingReason")):
                raise AssertionError(f"{entry.title} was not indexed, type {stored.get('type')}: {stored.get('indexingReason')}")
            if time.monotonic() > end:
                raise AssertionError(f"{name} should find {entry.title} by now ({self.index_seconds:.0f} s): {reply.status} {reply.text[:600]}")
            time.sleep(self.step)

    def _stored(self, entry: Entry) -> dict[str, Any]:
        try:
            return self.stored([entry.id])[0] if entry.text and self.stored else {}
        except (Refused, GaveUp, IndexError):  # a paused source answers nothing: search alone decides then
            return {}

    def old_words_are_gone(self, words: tuple[str, ...], entry: Entry, *, chat: bool = True) -> None:
        """After a change, no reader is shown the text as it was. Asked once the new text is found: before that it says nothing.
        Nor does it if nobody was ever shown the old text."""
        for name in sorted(self.crm.readers(entry.id)):
            if entry.text and words[1] not in self.seen:
                raise AssertionError(f"the text of {entry.title} was never found as it was before the change, so that it is gone says nothing")
            self.learn(name, entry)
            for word in words:
                others = [w for w in words if w != word]
                replies = {"search": self.people[name].search(word), "read": self.people[name].content(self.records[entry.id])}
                if chat:
                    replies["chat"] = Reply(200, self.people[name].ask(f"What do you know about {word}?").raw)
                for where, reply in replies.items():
                    if reply.status != 200:
                        raise AssertionError(f"{name} could not {where} {entry.title}: {reply.status} {reply.text[:600]}")
                    shown = [w for w in others if w in reply.text.lower()]
                    # Only an answer that may repeat the question is excused the word that was asked for
                    own = passages(reply, self.records[entry.id]) if where == "search" else reply.text.lower() if where == "read" else ""
                    shown += [word] if word in own else []
                    if shown:
                        raise AssertionError(f"{where} still shows the old text {shown} of {entry.title} to {name}: {reply.text[:800]}")


def passages(reply: Reply, record: str) -> str:
    """The text of the passages of one record in a search's answer: not its title, its link or its id, nor the question."""
    if reply.status != 200:
        return ""
    body = reply.json()
    hits = (body.get("searchResponse") or body).get("searchResults") or []
    return "\n".join(str(h.get("content") or "") for h in hits if (h.get("metadata") or {}).get("recordId") == record).lower()


def record_of(reply: Reply, entry: Entry) -> str | None:
    """The record id of the hit that is this entry, recognised by its link or title and not by the id the push answered."""
    if reply.status != 200:
        return None
    body = reply.json()
    found = body.get("searchResponse") or body
    hits = [h.get("metadata") or {} for h in found.get("searchResults") or []]
    for hit in (*hits, *(found.get("records") or []), *(found.get("unindexedMatches") or [])):
        if url(entry) in (hit.get("webUrl"), hit.get("url")) or entry.word.lower() in str(hit.get("recordName", "")).lower():
            record = hit.get("recordId") or hit.get("id") or hit.get("_key")
            if record:
                return str(record)
    return None


def _shape(reply: Reply, record: str = "") -> tuple[int, str]:
    """An answer without what differs in every request: the id asked for, and the request's own id and time."""
    try:
        body = reply.json()
    except ValueError:
        return reply.status, reply.text
    return reply.status, str(_plain(body, record))


def _plain(value: object, record: str) -> object:
    if isinstance(value, dict):
        return {k: _plain(v, record) for k, v in sorted(value.items()) if k not in ("requestId", "timestamp", "traceId")}
    if isinstance(value, list):
        return [_plain(v, record) for v in value]
    if isinstance(value, str):
        value = re.sub(r"Request id: [\w-]+", "Request id: <id>", value)  # some tools say it in the text
        return re.sub(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", "<id>", value.replace(record, "<id>") if record else value)
    return value
