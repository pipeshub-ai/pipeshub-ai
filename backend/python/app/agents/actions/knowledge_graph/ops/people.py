"""``find_records_by_person`` operation — records a person is linked to by a
role the connectors write (the roles of ``record_fields.ROLE_EDGES``), limited to what the user can read inside the turn, newest first,
paged by cursor.

Listing and access go through the entity listing engine
(``list_accessible_person_records``). A person is shown (named, counted,
offered as a choice or a continuation) only when they link to a record the
user can read: a name that matches no one, a person with no readable linked
records and a probe that ran out of time all get the same reply. That holds
for people who are not members (Person nodes) as for members: they are
candidates only through the same readable-record probe.
"""
from __future__ import annotations

import asyncio
import json
import logging
import unicodedata
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.listing_citations import cite_listed_records
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    dates_note,
    limited_scope_note,
    load_entity_access_context,
)
from app.agents.actions.knowledge_graph.ops.entity_records import (
    LOOKUP_FAILED_MSG,
    cite_note,
    listing_facts,
    record_line,
)
from app.agents.actions.knowledge_graph.views import _read_hint, _trunc
from app.agents.agent_loop.knowledge_graph_policy import knowledge_graph_policy_in
from app.config.constants.arangodb import CollectionNames
from app.modules.agents.chat_extension import get_chat_extension
from app.modules.agents.privacy.ledger import note_unnamed
from app.modules.agents.qna.chat_state import remember_record_ids
from app.modules.retrieval.context.hit_choice import choice_note, shown_records
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    list_accessible_person_records,
    readable_person_offsets,
)
from app.modules.retrieval.listing_cursor import (
    BAD_CURSOR_MSG,
    ListingCursor,
    check_listing_cursor,
)
from app.modules.retrieval.person_identity import (
    MAX_PERSON_NODES,
    Person,
    Viewer,
    label_for,
    labels_for,
    person_from_nodes,
)
from app.modules.retrieval.provenance import graph_record_refs, note_retrieved_by
from app.modules.retrieval.record_fields import ROLE_ALIASES, ROLE_EDGES
from app.utils.chat_helpers import (
    get_record_id_shortener_if_enabled,
    resolve_frontend_url,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.modules.agents.qna.chat_state import ChatState

logger = logging.getLogger(__name__)

SELF_NAMES = frozenset({"me", "myself", "i"})
_MAX_LIMIT = 50
_DEFAULT_LIMIT = 20
_MAX_READ_HINT_IDS = 8
_USER_MATCH_LIMIT = 20
# Non-members, and people found by the words of a name, are looked at wider than they are shown: the one the user can reach
# must not be cut by namesakes they cannot.
_PERSON_MATCH_LIMIT = 200
# The directory read by one word of a name: a page of it, and how many pages one name reads.
_WORD_PAGE, _WORD_PAGES = 1000, 3
# How many people a name only comes close to are told, the closest first.
_NEAR_LIMIT = 5
# A word of a name shorter than this is matched whole, never as the start of a longer one.
_MIN_PREFIX = 3
# How close a name comes to someone: it is theirs as a whole, its words are, theirs or a word of theirs starts with it, or
# their address holds its words written together. The last names nobody: "danabell@" is Dana Bell's as much as Dan Abell's.
_WHOLE, _SAME_WORDS, _STARTS, _TOGETHER = range(4)
NO_FURTHER_RECORDS_MSG = (
    "No further readable records for this person - the previous page was the last."
)
_CAPPED_NOTE = (
    "This person has more linked records than one listing can scan; these are the newest "
    "of a sample. Narrow with roles=[...] or record_types=[...]."
)


async def execute_find_records_by_person(
    state: "ChatState",
    person: str | None,
    roles: list[str] | None = None,
    record_types: list[str] | None = None,
    limit: int = _DEFAULT_LIMIT,
    cursor: str | None = None,
) -> tuple[bool, str]:
    if not state:
        return False, "Knowledge graph tool state not initialized."
    graph = state.get("graph_provider")
    if not graph:
        return False, "Graph provider not available."
    asked = " ".join((person or "").split())
    if not asked:
        return False, "person is required: a full name, an email, or \"me\"."
    if isinstance(roles, str):
        roles = [roles]
    asked_roles = [str(r).strip().lower() for r in roles or () if str(r).strip()]
    wanted_roles = list(dict.fromkeys(ROLE_ALIASES.get(r, r) for r in asked_roles))
    unknown = [r for r in wanted_roles if r not in ROLE_EDGES]
    if unknown:
        return False, f"Unknown role(s) {', '.join(unknown)} — pass any of: {', '.join(ROLE_EDGES)}."
    edge_types = list(dict.fromkeys(e for r in wanted_roles or ROLE_EDGES for e in ROLE_EDGES[r]))
    wanted_types = [str(t).strip().upper() for t in (record_types or []) if str(t).strip()] or None
    bounded_limit = min(max(1, limit or _DEFAULT_LIMIT), _MAX_LIMIT)

    is_self = asked.casefold() in SELF_NAMES
    try:
        # Before anyone is looked up, so a bad cursor reads the same whoever is named.
        check_listing_cursor(cursor)
        # The turn's dates hold who is matched and every record listed, in the store's query.
        context = await load_entity_access_context(state, turn_dates=True)
        shown = await match_people(state, graph, context, asked, edge_types=edge_types, record_types=wanted_types)
        if cursor and len(shown) != 1:
            # A page is only ever of one matched person: whoever printed this cursor, it was not this question.
            raise ValueError(BAD_CURSOR_MSG)
        if len(shown) > 1:
            note_unnamed(state)
            return True, _ambiguous(asked, [g for g, _ in shown])
        if not shown:
            return True, _dated(_no_match(state, asked, context), context)
        group, start = shown[0]
        cursors = ListingCursor.of_person(
            state.get("config_service"), context,
            nodes=_nodes(group), edge_types=edge_types, record_types=wanted_types,
        )
        page = await list_accessible_person_records(
            graph, context, nodes=_nodes(group), edge_types=edge_types,
            record_types=wanted_types, limit=bounded_limit,
            # The probe already walked the newer candidates and found none readable.
            offset=await cursors.open(cursor) if cursor else start or 0,
        )
        next_cursor = await cursors.seal(page.next_offset)
    except ValueError as exc:
        return False, str(exc)
    except Exception:  # access, permission-service and query failures all read the same to the model
        logger.warning("find_records_by_person failed", exc_info=True)
        return False, LOOKUP_FAILED_MSG

    if not page.records:
        # Only the caller or a person with a readable record gets here, so naming them is allowed.
        if next_cursor is not None:
            note_unnamed(state)  # the person asked for, beside no record
            again = _continue_call(
                asked, wanted_roles, wanted_types, next_cursor,
                is_self=is_self, limit=bounded_limit,
            )
            return True, f"No readable records in this part of the listing yet. Continue with: {again}"
        if cursor:
            return True, " ".join(filter(None, (NO_FURTHER_RECORDS_MSG, dates_note(context))))
        return True, _dated(_no_match(state, asked, context), context)

    choice = get_chat_extension().hit_choice(state)
    page = replace(page, records=await shown_records(choice, page.records))
    record_ids = [r["_key"] for r in page.records if r.get("_key")]
    remember_record_ids(
        state, record_ids, names={r["_key"]: r.get("recordName") or "" for r in page.records if r.get("_key")},
    )
    note_retrieved_by(state, "person", graph_record_refs(page.records))
    shortener = get_record_id_shortener_if_enabled(state)
    frontend_url = await resolve_frontend_url(state.get("config_service"))
    who = _label(group)
    # A record reached only through a Person of a member's email is not the member's own.
    outside = await _reached_only_by_person(graph, context, group, page.records)
    # The roles asked for, as the header says them: a record's own role is not known here.
    roles = wanted_roles or list(ROLE_EDGES)
    role_text = f"as {'one of ' if len(roles) > 1 else ''}{' / '.join(roles)}"
    linked = f"{'possibly ' if outside is None else ''}linked to {who} {role_text}"
    not_member = f"linked to {_outsider_label(group)} {role_text}"
    outside = outside or set()
    cite_refs = await cite_listed_records(
        state, graph, context.org_id,
        {r["_key"]: listing_facts(r, not_member if r["_key"] in outside else linked) for r in page.records if r.get("_key")},
    )
    lines = [f"Records {linked}, newest first:", *cite_note(page.records, cite_refs)]
    lines.extend(
        record_line(record, context, shortener, frontend_url, cite=cite_refs.get(record["_key"]))
        + (f" (linked to {_outsider_label(group)}, not to {who})" if record.get("_key") in outside else "")
        for record in page.records
    )
    lines.append("")
    if next_cursor is not None:
        again = _continue_call(
            asked, wanted_roles, wanted_types, next_cursor, is_self=is_self,
            limit=bounded_limit,
        )
        lines.append(f"More records may exist: {again}")
    elif page.capped:
        lines.append(_CAPPED_NOTE)
    elif not cursor and choice is None:
        lines.append(f"That is all {len(page.records)} readable, indexed record(s).")
    else:
        lines.append("That was the last page of readable, indexed records for this person.")
    if note := dates_note(context):
        lines.append(note)
    if record_ids:
        lines.append(
            f"Next: {_read_hint(record_ids[:_MAX_READ_HINT_IDS], shortener)}, or "
            "knowledgegraph__navigate(node_id=...) to see where a record sits."
        )
    return True, "\n".join(lines) + choice_note(choice)


async def _caller(state: "ChatState", graph: Any, context: EntityAccessContext) -> list[dict[str, Any]]:  # noqa: ANN401
    """The caller's own user nodes: theirs and any other node of their email."""
    email = (state.get("user_email") or "").strip()
    same_email = await graph.find_users(context.org_id, email, limit=_USER_MATCH_LIMIT) if email else []
    mine = [u for u in same_email if (u.get("email") or "").casefold() == email.casefold()]
    if not any(u["id"] == context.user_key for u in mine):
        mine.insert(0, {"id": context.user_key, "fullName": "you", "email": email})
    return mine


@dataclass(frozen=True)
class Match:
    """One person a name matches: their nodes, and the candidate offset of their newest record the user can read (None for
    the caller). ``near``: the name comes close to them without naming them, so they are told, never taken."""

    group: list[dict[str, Any]]
    offset: int | None
    near: bool = False


async def match_people(
    state: "ChatState", graph: Any, context: EntityAccessContext, asked: str,  # noqa: ANN401
    *, edge_types: list[str], record_types: list[str] | None = None,
) -> list[tuple[list[dict[str, Any]], int | None]]:
    """The people ``asked`` names as a whole, as ``people_matching`` finds them."""
    found = await people_matching(state, graph, context, asked, edge_types=edge_types, record_types=record_types, by_words=False)
    return [(m.group, m.offset) for m in found]


async def people_matching(
    state: "ChatState", graph: Any, context: EntityAccessContext, asked: str,  # noqa: ANN401
    *, edge_types: list[str], record_types: list[str] | None = None, by_words: bool = True,
) -> list[Match]:
    """The people ``asked`` names (``me``, a full name or an email; members
    as ``find_users`` matches them, non-members as ``find_people`` does) that
    the user may be shown, each with the candidate offset of their newest
    record by ``edge_types`` the user can read (None for the caller, who is
    always shown). Every match is decided in one batched probe; a match with
    no readable record, or one the probe ran out of time on, is left out and
    must not be named, counted or hinted at. ``find_records`` resolves a
    person by name through this too.

    With ``by_words`` someone the directory knows by a part of their name ("Ann" with the address ann.lee@...) is found
    too, and those the name comes closest to are the ones it names; the others are ``near``. How close it comes is
    compared among the people shown alone. The lookups give the start of a name only when nobody has the name itself,
    whoever that is, so what they return does not say it."""
    if asked.casefold() in SELF_NAMES:
        return [Match(await _caller(state, graph, context), None)]
    # An address, and a name of one or two letters, is only ever matched whole: by the lookups, and by nothing else.
    by_words = by_words and "@" not in asked and len(_as_stored(asked)) >= _MIN_PREFIX
    # Every lookup always runs, so a name that matches only a non-member costs the same as one that matches no one.
    # A member's email is a match key only while the install shows emails; an email typed for a non-member stays one.
    members, outsiders, worded = await asyncio.gather(
        graph.find_users(
            context.org_id, asked, limit=_USER_MATCH_LIMIT, match_email=Viewer.of_install().shows_member_email,
        ),
        graph.find_people(context.org_id, asked, limit=_PERSON_MATCH_LIMIT),
        _by_words(graph, context.org_id, asked if by_words else ""),
    )
    nodes = [*({**u, "collection": CollectionNames.USERS.value} for u in members),
             *({**p, "collection": CollectionNames.PEOPLE.value} for p in outsiders), *worded]
    closeness = dict.fromkeys(map(_key, nodes), _WHOLE)
    if by_words:
        nodes, closeness = await _closest(graph, context.org_id, asked, nodes)
    people = _people(list({_key(node): node for node in nodes}.values()))
    if not people:
        return []

    # A group of a member and a Person is probed as its two halves in the same batch, so
    # a member with no readable record of her own is told apart from one who has.
    halves = [
        [_nodes(_members(g)), _nodes([u for u in g if u not in _members(g)])]
        if _members(g) and len(_members(g)) < len(g) else [_nodes(g)]
        for g in people
    ]
    starts = iter(await readable_person_offsets(
        graph, context, [nodes for pair in halves for nodes in pair],
        edge_types=edge_types, record_types=record_types,
    ))
    shown: list[tuple[int, Match]] = []
    for group, pair in zip(people, halves):
        offsets = [next(starts) for _ in pair]
        readable = [s for s in offsets if s is not None]
        if not readable:
            continue
        if len(pair) == 2 and offsets[0] is None:
            # Only the Person's records are readable: she is shown as the non-member she is, never as the member.
            shown_group = [u for u in group if u not in _members(group)]
        else:
            shown_group = group
        # By the nodes shown: the name of a member who is not must not speak for the Person with their address.
        if by_what := [closeness[_key(u)] for u in shown_group if _key(u) in closeness]:
            # Each half's offset counts its own candidates, which are never later than the union's.
            shown.append((min(by_what), Match(shown_group, min(readable))))
    # Whom the name means is chosen among the people shown, never before, and so is their order: someone of that very name whom
    # the user cannot be shown would otherwise turn another into a near one or take their place, and so be hinted at.
    if by_words:
        shown.sort(key=lambda one: (one[0], _as_stored(_person(one[1].group).name), min(map(_key, one[1].group))))
    best = min((how for how, _ in shown), default=_WHOLE)
    named = [match for how, match in shown if how == best != _TOGETHER]
    near = [match for how, match in shown if how != best or best == _TOGETHER]
    return [*named, *(replace(match, near=True) for match in near[:_NEAR_LIMIT])]


def _key(node: Mapping[str, Any]) -> tuple[str, str]:
    return str(node["collection"]), str(node["id"])


def _words(text: object) -> list[str]:
    """The words of a name or of the part of an address before the @: runs of letters and digits, case folded."""
    folded = unicodedata.normalize("NFC", str(text or "")).casefold()
    return "".join(c if c.isalnum() else " " for c in folded).split()


def _as_stored(text: object) -> str:
    """A name as the stores compare one: lower case, which is not the case folding of every letter, spaces collapsed."""
    return " ".join(str(text or "").lower().split())


async def _by_words(graph: Any, org_id: str, asked: str) -> list[dict[str, Any]]:  # noqa: ANN401
    """The nodes whose name or address holds the longest word of ``asked``: everybody its words or its start can name."""
    if not asked:
        return []
    longest = max("".join(c if c.isalnum() else " " for c in asked.lower()).split(), key=len, default="")
    # Of a name of short words alone the whole of it, else half the directory holds it.
    fragment = longest if len(longest) >= _MIN_PREFIX else _as_stored(asked)
    out: list[dict[str, Any]] = []
    after: tuple[str, str] | None = None
    for _ in range(_WORD_PAGES):
        page = await graph.find_named_nodes(org_id, fragment, limit=_WORD_PAGE, after=after)
        out += ({**node, "collection": node.get("collection") or CollectionNames.USERS.value} for node in page)
        if len(page) < _WORD_PAGE:
            break
        after = (str(page[-1]["collection"]), str(page[-1]["id"]))
    return out


async def _closest(
    graph: Any, org_id: str, asked: str, nodes: list[dict[str, Any]],  # noqa: ANN401
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], int]]:
    """The nodes ``asked`` comes close to, with every other node of those people, and how close it comes to each it comes
    close to."""
    emails = Viewer.of_install().shows_member_email
    closeness: dict[tuple[str, str], int] = {}

    def look(node: dict[str, Any]) -> None:
        how = _closeness(asked, node, emails=emails)
        if how is not None:
            closeness[_key(node)] = min(how, closeness.get(_key(node), how))

    for node in nodes:
        look(node)
    kept = sorted({_key(n): n for n in nodes if _key(n) in closeness}.values(), key=lambda n: closeness[_key(n)])[:_PERSON_MATCH_LIMIT]
    # A record may name the person by another account of the same address, whatever that one is called.
    accounts = [{"id": n["id"], "collection": n["collection"], "fullName": n.get("name"), "email": n.get("email")}
                for n in (await graph.get_person_nodes(org_id, [str(n["id"]) for n in kept], limit=MAX_PERSON_NODES) if kept else [])]
    for node in accounts:
        look(node)
    return [*kept, *(n for n in accounts if _key(n) not in {_key(k) for k in kept})], closeness


def _closeness(asked: str, node: Mapping[str, Any], *, emails: bool) -> int | None:
    """How close ``asked`` comes to the person of ``node``, None when it does not. A member's words are those of their name and,
    while the install shows emails, of their address; a non-member's those of their name alone. With emails hidden a name
    that holds an address, as connectors store for a person without one, is none."""
    full, first, last = (str(node.get(k) or "") for k in ("fullName", "firstName", "lastName"))
    names = [n for n in (full, first, last, f"{first} {last}") if n.strip() and (emails or "@" not in n)]
    member = node.get("collection") != CollectionNames.PEOPLE.value
    before_at = str(node.get("email") or "").partition("@")[0] if member and emails else ""
    text, words, address = _as_stored(asked), _words(asked), _words(before_at)
    if text in (_as_stored(n) for n in names if n in (full, f"{first} {last}")):
        return _WHOLE
    held = {*address, *(w for n in names for w in _words(n))}
    if words and all(w in held for w in words):
        return _SAME_WORDS
    if words and all(w in held or (len(w) >= _MIN_PREFIX and any(h.startswith(w) for h in held)) for w in words) or (
            len(text) >= _MIN_PREFIX and any(_as_stored(n).startswith(text) for n in (*names, before_at))):
        return _STARTS
    together = "".join(words)
    return _TOGETHER if len(words) > 1 and any(a.startswith(together) for a in address) else None


def _people(users: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Nodes (User or Person) grouped into people: nodes sharing an email are one person."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for user in users:
        if not user.get("id"):
            continue
        email = (user.get("email") or "").strip().casefold()
        groups.setdefault(email or f"{user.get('collection')}:{user['id']}", []).append(user)
    return list(groups.values())


def _nodes(group: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(u.get("collection") or CollectionNames.USERS.value, u["id"]) for u in group]


def _members(group: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [u for u in group if u.get("collection") != CollectionNames.PEOPLE.value]


def _person(group: list[dict[str, Any]]) -> Person:
    """A ``_people`` group as one person: a node without a collection is a member, as ``_nodes`` reads it. The email
    is spelled as the lookup's first member node has it (the nodes share it, case aside)."""
    person = person_from_nodes(
        {"id": u["id"], "collection": u.get("collection") or CollectionNames.USERS.value,
         "name": u.get("fullName"), "email": u.get("email")}
        for u in group
    )
    spelled = next((u["email"].strip() for u in _members(group) if (u.get("email") or "").strip()), "")
    return replace(person, email=spelled) if spelled else person


def _outsider_label(group: list[dict[str, Any]]) -> str:
    """The non-member half of a group of a member and a Person."""
    return label_for(_person([u for u in group if u not in _members(group)]), Viewer.of_install())


async def _reached_only_by_person(
    graph: Any, context: EntityAccessContext, group: list[dict[str, Any]],  # noqa: ANN401
    records: list[dict[str, Any]],
) -> set[str] | None:
    """Ids of the listed records that link to none of the group's members, or None
    when the links could not be read. Only a group of a member and a Person needs the question."""
    members = {u["id"] for u in _members(group)}
    if not members or len(members) == len(group):
        return set()
    # shortcut: one read per listed record (at most 50), only for a member who shares an email with a Person.
    keyed = [r for r in records if r.get("_key")]
    try:
        linked = await asyncio.gather(*(graph.get_record_people(r["_key"], context.org_id) for r in keyed))
    except Exception:  # unknown: naming the Person here could name one with no readable record
        logger.warning("find_records_by_person could not attribute records", exc_info=True)
        return None
    return {r["_key"] for r, people in zip(keyed, linked) if not members & {p["id"] for p in people}}


def _label(group: list[dict[str, Any]]) -> str:
    """The group as ``person_identity.label_for`` names a person: a member's name is taken before a Person's."""
    return label_for(_person(group), Viewer.of_install())


_AGAIN = "Call knowledgegraph__find_records_by_person again with the person's email."
NO_EMAIL_TO_GIVE = "People marked (not a member) have no email to give: ask the user for more of the name."
EMAILS_NOT_SHOWN = "Emails are not shown here: ask the user for more of the name."


def _ambiguous(
    asked: str, groups: list[list[dict[str, Any]]], *, again: str = _AGAIN, ids_hint: str = "",
) -> str:
    """The people a name matches, to pick from. With ``ids_hint`` (a tool that takes a person's id back), people
    whose labels are equal also show their id, and the hint says how to pass it."""
    viewer = Viewer.of_install()
    people = [_person(group) for group in groups[:_USER_MATCH_LIMIT]]
    labels = labels_for(people, viewer, handles=False)
    with_ids = labels_for(people, viewer, handles=True) if ids_hint else labels
    lines = [f'Several people match "{_trunc(asked)}":', *(f"- {label}" for label in with_ids)]
    if any(_members(group) for group in groups):
        lines.append(again if viewer.shows_member_email else EMAILS_NOT_SHOWN)
    if any(not _members(group) for group in groups):
        lines.append(NO_EMAIL_TO_GIVE)
    if with_ids != labels:
        lines.append(ids_hint)
    return "\n".join(lines)


def _dated(text: str, context: EntityAccessContext) -> str:
    return " ".join(filter(None, (text, dates_note(context))))


def _no_match(state: "ChatState", asked: str, context: EntityAccessContext) -> str:
    text_tool = (
        "knowledgegraph__search_by_entities"
        if knowledge_graph_policy_in(state).search_by_entities
        else "knowledgegraph__search"
    )
    return " ".join(filter(None, (
        f'No readable records are linked to a person matching "{_trunc(asked)}". '
        f"To find records whose text mentions the name, use {text_tool}.",
        limited_scope_note(context),
    )))


def _continue_call(
    asked: str, roles: list[str], record_types: list[str] | None,
    cursor: str, *, is_self: bool, limit: int,
) -> str:
    # The cursor is bound to the nodes found, so the next call asks as this one did: another way to say the same person
    # (her email for her name) can find another set of nodes.
    args = [f"person={json.dumps('me' if is_self else asked, ensure_ascii=False)}"]
    if roles:
        args.append(f"roles={json.dumps(roles, ensure_ascii=False)}")
    if record_types:
        args.append(f"record_types={json.dumps(record_types, ensure_ascii=False)}")
    if limit != _DEFAULT_LIMIT:
        args.append(f"limit={limit}")
    args.append(f'cursor="{cursor}"')
    return f"knowledgegraph__find_records_by_person({', '.join(args)})"


__all__ = ["ROLE_EDGES", "SELF_NAMES", "Match", "execute_find_records_by_person", "match_people", "people_matching"]
