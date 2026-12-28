"""The unreadable-records property for result provenance: what a search hit shows about its source (source dates, folder trail, Author, Last
modified by) is the same as in the world without the records the reader cannot open, in their org or another.

The worlds and the search are ``restricted_page_support``'s, with every person given a display name and the search
run as the search API runs it (``knowledge_search``), which is where provenance is attached. A virtual record id
shared by a readable record and a restricted twin must show the readable record's people, never the twin's.
"""
from __future__ import annotations

import copy
import json
import random
from typing import TYPE_CHECKING, Any

from app.modules.retrieval import search_trace
from tests.integration.graph_db import restricted_page_support as rp
from tests.unit.modules.retrieval.people_oracle import token
from tests.unit.modules.retrieval.people_world import Edge, World

if TYPE_CHECKING:
    from tests.integration.graph_db.records_matching_support import Store

_FIELDS = ("sourceCreatedAtTimestamp", "sourceLastModifiedTimestamp", "location", "author", "lastModifiedBy")


def named(w: World) -> World:
    """The world with every user and person given a display name (``Name of <id>``)."""
    out = copy.deepcopy(w)
    for node in (*out.users.values(), *out.person_nodes.values()):
        node["name"] = f"Name of {node['id']}"
    return out


def _person(p: object) -> dict[str, Any] | None:
    # Ids are the store's own; the test compares names (and whether it is the reader), which are the world's.
    return None if not isinstance(p, dict) else {"name": p.get("name"), "isCurrentUser": p.get("isCurrentUser")}


def provenance(response: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for hit in response.get("searchResults") or []:
        meta = (hit or {}).get("metadata") or {}
        row = {f: meta.get(f) for f in _FIELDS}
        row["author"], row["lastModifiedBy"] = _person(row["author"]), _person(row["lastModifiedBy"])
        out.append({"vrid": meta.get("virtualRecordId"), **row})
    return out


async def search(store: Store, w: World, flt: dict[str, Any], *, limit: int = 4) -> dict[str, Any]:
    retrieval, _ = rp.retrieval_for(store, w)
    with store.scope(rp.ORG), search_trace.recording():
        response = await retrieval.search_with_filters(
            queries=["falcon acquisition terms"], user_id=token(rp.MEI), org_id=store.org(rp.ORG),
            filter_groups=json.loads(json.dumps(flt)), limit=limit, people_self_user_id=token(rp.MEI),
            knowledge_search=True,
        )
    return {"summary": rp.summary(response), "provenance": provenance(response)}


def _found(answer: dict[str, Any]) -> bool:
    """The search answered 200 with a hit."""
    return answer["summary"]["status_code"] == 200 and answer["summary"]["count"] > 0


async def check_generated_worlds_show_the_same_provenance(store: Store, seeds: range) -> None:
    shown = 0
    for seed in seeds:
        w, without = (named(x) for x in rp.generated_world(seed))
        answers = []
        for one in (w, without):
            await store.clear(w)
            await store.load(one)
            answers.append({f: await search(store, one, flt) for f, flt in enumerate(rp.GENERATED_FILTERS)})
            await store.clear(one)
        for key, got in answers[0].items():
            assert got == answers[1][key], f"seed {seed} filter {rp.GENERATED_FILTERS[key]}: {got} != {answers[1][key]}"
        shown += sum(1 for got in answers[0].values() for row in got["provenance"] if row["author"])
    # The control: the property is not met by showing no people at all.
    assert shown > 0, "no hit showed an Author"


async def check_shared_vrid_shows_the_readable_copys_people(store: Store) -> None:
    """Both copies pass the record-level search (``people: []``): the hit is the shared content, reached through the copy Mei may open,
    so its Author is that copy's (Sam of her org), its dates that copy's, never Priya's restricted pdf."""
    flt: dict = {"people": []}
    answers = []
    for restricted_copy in (True, False):
        w = named(rp.shared_world(restricted_copy=restricted_copy))
        await store.clear(rp.shared_world())
        await store.load(w)
        answers.append(await search(store, w, flt))
    assert _found(answers[0]) and answers[0]["summary"]["hits"] == [rp.SHARED], answers[0]["summary"]
    [hit] = answers[0]["provenance"]
    assert hit["vrid"] == rp.SHARED
    assert hit["author"] == {"name": f"Name of {rp.SAM_HERE}", "isCurrentUser": False}, hit
    assert hit["sourceCreatedAtTimestamp"] == 1500, hit
    assert answers[0] == answers[1]


# ---- folder trails: the trail is the one the record has in the world where no node the
# reader cannot read ever existed (its children hang from its parents). A hidden folder neither shortens it nor changes it.

VAULT = "vault"
_PEOPLE = (rp.MEI, rp.ARJUN)


def hierarchy_world(seed: int) -> tuple[World, dict[str, set[str]]]:
    """Two spaces: ``falcon`` (Mei and Arjun hold it) and ``vault`` (Arjun alone). In them 2-6 folders and 2-5 pdf
    files, each in one space, OPEN (read by whoever holds its space) or RESTRICTED, with user grants on top; each file
    and folder hangs under 0-2 earlier folders, and now and then under a folder of another org. A record with a
    folder parent is now and then Drive-style: no space and no BELONGS_TO edge of its own, read only by a grant. Some
    folders are named ``root``. Returns the world and, per reader, the records they cannot read (another org's are
    nobody's). ``HIDDEN_SPACES`` gives the spaces each reader cannot read."""
    rng = random.Random(seed)
    w = rp.world(restricted=False, readable=False)
    w.grants += [{"kind": "space", "user": rp.ARJUN, "space": VAULT}, {"kind": "space", "user": rp.SAM, "space": rp.OTHER_SPACE}]
    holds = {rp.MEI: {rp.SPACE}, rp.ARJUN: {rp.SPACE, VAULT}}
    hidden: dict[str, set[str]] = {u: set() for u in _PEOPLE}
    outsider = f"PH-g{seed}-x"
    w.records[outsider] = {"id": outsider, "org": rp.OTHER_ORG, "recordType": "FILE", "name": f"Globex folder {seed}",
                           "space": rp.OTHER_SPACE, "rule": "OPEN", "created": 1000, "updated": 1000}
    for u in _PEOPLE:
        hidden[u].add(outsider)
    folders: list[str] = []
    files: list[str] = []
    for kind, count in (("f", rng.randint(2, 6)), ("d", rng.randint(2, 5))):
        for n in range(count):
            rid = f"PH-g{seed}-{kind}{n}"
            space, rule = rng.choice([rp.SPACE, rp.SPACE, VAULT]), rng.choice(["OPEN", "OPEN", "RESTRICTED"])
            if kind == "f":
                rec = {"id": rid, "org": rp.ORG, "recordType": "FILE", "space": space, "rule": rule,
                       "name": "root" if rng.random() < 0.2 else f"Folder {seed}-{n}", "created": 1000, "updated": 1000}
            else:
                rec = {**rp._pdf(rid, rp.ORG, space, rule=rule, created=1000 + rng.randint(0, 5000)), "name": f"File {seed}-{n}"}
                if rng.random() < 0.7:
                    w.edges.append(Edge("records", rid, "users", rp.PRIYA, "AUTHORED_BY"))
            parents = rng.sample(folders, k=min(len(folders), rng.randint(0, 2)))
            drive_style = bool(parents) and rng.random() < 0.35
            if rng.random() < 0.25:
                parents.append(outsider)
            rec["parents"] = parents
            if drive_style:
                del rec["space"]
                rec["noGroup"] = True
            granted = {u for u in _PEOPLE if rng.random() < (0.6 if drive_style else 0.3)}
            w.records[rid] = rec
            w.grants += [{"kind": "user", "user": u, "record": rid} for u in sorted(granted)]
            for u in _PEOPLE:
                if not (u in granted or (rule == "OPEN" and not drive_style and space in holds[u])):
                    hidden[u].add(rid)
            (folders if kind == "f" else files).append(rid)
    order = list(files)
    rng.shuffle(order)
    w.rank = tuple(order)  # type: ignore[attr-defined]
    return w, hidden


HIDDEN_SPACES = {rp.MEI: frozenset({VAULT}), rp.ARJUN: frozenset()}


def _ungrouped(rec: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in rec.items() if k != "space"}
    out["noGroup"] = True
    return out


def _spliced(w: World, rid: str, rec: dict[str, Any], gone: set[str], spaces: frozenset[str]) -> dict[str, Any]:
    """``rec`` as if the records ``gone`` had never existed: each of its folders that is gone is replaced by that
    folder's own parents, and a record of no group takes the group of a gone folder it now hangs from (kept read by its
    grants alone, as before). A folder of another org is dropped, as before: this org's graph never holds it."""
    parents: list[str] = []
    space = rec.get("space")
    todo, seen = list(rec.get("parents") or ()), {rid}
    while todo:
        p = todo.pop(0)
        if p in seen or p not in w.records:
            continue
        seen.add(p)
        if w.records[p].get("org") != rec.get("org"):
            continue        # another org's folder is not in this org's graph: nothing hangs from it
        if p not in gone:
            parents.append(p)
            continue
        todo[:0] = list(w.records[p].get("parents") or ())
        inherited = w.records[p].get("space")
        if space is None and inherited and inherited not in spaces:
            space = inherited
    out = {**rec, "parents": list(dict.fromkeys(parents))}
    if space is not None and rec.get("space") is None:
        out.pop("noGroup", None)
        out.update(space=space, rule="RESTRICTED")
    return out


def without(w: World, gone: set[str], spaces: frozenset[str] = frozenset()) -> World:
    """``w`` as if the records ``gone`` and the record groups of ``spaces`` had never existed: a record that hung from
    a gone folder hangs from that folder's parents instead (``_spliced``), their grants and edges go, and a record that
    was in a gone group belongs to none."""
    out = World(
        orgs=list(w.orgs), users=dict(w.users), person_nodes=dict(w.person_nodes),
        records={r: (_ungrouped(kept) if kept.get("space") in spaces else kept)
                 for r, rec in w.records.items() if r not in gone
                 for kept in [_spliced(w, r, rec, gone, spaces)]},
        edges=[e for e in w.edges if e.src not in gone and e.dst not in gone],
        grants=[g for g in w.grants if g.get("record") not in gone and g.get("space") not in spaces],
    )
    out.rank = tuple(r for r in w.rank if r not in gone)  # type: ignore[attr-defined]
    return out


def _hidden_names(w: World, gone: set[str], reader: str) -> set[str]:
    names = {w.records[r].get("name") or r for r in gone} - {"root"}
    return names | ({VAULT} if reader == rp.MEI else set())


def _trails(provenance_rows: list[dict[str, Any]]) -> list[list[str]]:
    return [row["location"] for row in provenance_rows if row.get("location")]


async def check_hierarchy_worlds_show_the_same_trails(store: Store, seeds: range) -> None:
    """Mei's search: every hit's provenance, the folder trail above all, is the one of the world without the nodes she
    cannot read, and no trail names one of them."""
    folders_shown = found = 0
    for seed in seeds:
        w, hidden = hierarchy_world(seed)
        gone = hidden[rp.MEI]
        answers = []
        for one in (w, without(w, gone, HIDDEN_SPACES[rp.MEI])):
            await store.clear(w)
            await store.load(named(one))
            answers.append(await search(store, one, {"people": []}))
            await store.clear(one)
        assert answers[0] == answers[1], f"seed {seed}: {answers[0]} != {answers[1]}"
        found += _found(answers[0])
        leaked = _hidden_names(w, gone, rp.MEI) & {n for t in _trails(answers[0]["provenance"]) for n in t}
        assert not leaked, f"seed {seed}: {leaked} in {answers[0]['provenance']}"
        folders_shown += sum(1 for t in _trails(answers[0]["provenance"]) if any(n.startswith("Folder") for n in t))
    # The control: the property is not met by showing no folders at all.
    assert found > 0, "no search found anything"
    assert folders_shown > 0, "no trail showed a folder"


def _under_falcon(w: World) -> set[str]:
    """The records a ``falcon`` limit may cover: those in the space and, below them, Drive-style records."""
    inside = {r for r, rec in w.records.items() if rec.get("space") == rp.SPACE}
    grew = True
    while grew:
        more = {r for r, rec in w.records.items() if rec.get("noGroup") and set(rec.get("parents") or ()) & inside}
        grew = bool(more - inside)
        inside |= more
    return inside


def _service_claims(store: Store, reader: str) -> dict[str, str]:
    return {"orgId": store.org(rp.ORG), "userId": token(reader)}


async def records_access(store: Store, w: World, reader: str, limit: str) -> dict[str, Any]:
    """``POST /chat/records/access`` with provenance, as Node asks it for a shared chat's viewer: the real route
    function, store and access check. ``limit`` names one of ``LIMITS``."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.api.routes import chatbot

    body: dict[str, Any] = {"recordIds": sorted(w.records), "include": ["provenance"]}
    if limit != "none":
        body["connectionLimit"] = _limit(store, limit)
    request = MagicMock()
    request.json = AsyncMock(return_value=json.loads(json.dumps(body)))
    # Past half a second the route answers without provenance. These worlds check what it says, not how fast, so a busy host must not empty one answer.
    unhurried = patch.multiple(chatbot, PROVENANCE_DEFAULT_SECONDS=60.0, RECORD_ACCESS_BUDGET_SECONDS=60.0)
    with store.scope(rp.ORG), unhurried:
        out = await chatbot.check_viewer_record_access(request, store.provider, _service_claims(store, reader))
    people = {rid: {**p, "author": _person(p.get("author")), "lastModifiedBy": _person(p.get("lastModifiedBy"))}
              for rid, p in (out.get("provenance") or {}).items()}
    return {"accessible": sorted(out.get("accessible") or []), "provenance": people}


LIMITS = ("none", "app", "falcon")


def _limit(store: Store, label: str) -> dict[str, list[str]]:
    """A connected app's limit: the whole app, or the ``falcon`` space's group. Ids are the loaded world's."""
    from tests.unit.modules.retrieval.people_oracle import space_group
    org = store.org(rp.ORG)
    if label == "app":
        return {"apps": [f"app-{org}"], "recordGroups": [], "records": []}
    return {"apps": [], "recordGroups": [space_group(org, rp.SPACE)], "records": []}


async def check_two_viewers_see_their_own_trails(store: Store, seeds: range) -> None:
    """Mei and Arjun ask for the same chat's sources, with no limit, a whole-app limit and a folder-group limit: each
    gets the provenance of the world without the nodes they cannot read, none names such a node, and a record outside
    the limit gets none at all."""
    differ = 0
    for seed in seeds:
        w, hidden = hierarchy_world(seed)
        for reader in _PEOPLE:
            for label in LIMITS:
                answers = []
                for one in (w, without(w, hidden[reader], HIDDEN_SPACES[reader])):
                    await store.clear(w)
                    await store.load(named(one))
                    answers.append(await records_access(store, one, reader, label))
                    await store.clear(one)
                assert answers[0] == answers[1], f"seed {seed} {reader} limit {label}: {answers[0]} != {answers[1]}"
                shown = answers[0]["provenance"]
                leaked = _hidden_names(w, hidden[reader], reader) & {n for p in shown.values() for n in p.get("location") or ()}
                assert not leaked, f"seed {seed} {reader} limit {label}: {leaked}"
                if label == "falcon":
                    outside = [r for r in shown if r not in _under_falcon(w)]
                    assert not outside, f"seed {seed} {reader}: provenance crossed the limit for {outside}"
        differ += len(hidden[rp.MEI] - hidden[rp.ARJUN])
    assert differ > 0, "no seed hid a node from Mei that Arjun reads"


# ---- named: a trail cut off from its app by hidden nodes still starts at the hit's own app

def _cut_off_world(case: str) -> World:
    """``B``: the shared folder Q and the file S are Drive-style (no group of their own) under P, a folder of the
    vault Mei cannot read. ``owner-drive``: Q and S sit in the vault (another person's drive), shared with Mei by
    grants; their only way to the app is through the vault."""
    w = rp.world(restricted=False, readable=False)
    w.grants.append({"kind": "space", "user": rp.ARJUN, "space": VAULT})
    q, s = f"PH-{case}-q", f"PH-{case}-s"
    if case == "B":
        p = f"PH-{case}-p"
        w.records[p] = {"id": p, "org": rp.ORG, "recordType": "FILE", "space": VAULT, "rule": "OPEN", "name": "My stuff",
                        "created": 1000, "updated": 1000}
        w.records[q] = {"id": q, "org": rp.ORG, "recordType": "FILE", "noGroup": True, "parents": [p],
                        "name": "Shared folder", "created": 1000, "updated": 1000}
        w.records[s] = {**rp._pdf(s, rp.ORG, VAULT, rule="OPEN", created=2000), "name": "s.pdf", "parents": [q]}
        w.records[s] = _ungrouped(w.records[s])
    else:
        w.records[q] = {"id": q, "org": rp.ORG, "recordType": "FILE", "space": VAULT, "rule": "OPEN",
                        "name": "Shared folder", "created": 1000, "updated": 1000}
        w.records[s] = {**rp._pdf(s, rp.ORG, VAULT, rule="OPEN", created=2000), "name": "s.pdf", "parents": [q]}
    w.grants += [{"kind": "user", "user": rp.MEI, "record": r} for r in (q, s)]
    w.edges.append(Edge("records", s, "users", rp.PRIYA, "AUTHORED_BY"))
    w.rank = (s,)  # type: ignore[attr-defined]
    return w


CUT_OFF_CASES = ("B", "owner-drive")


async def check_cut_off_trail_starts_at_the_app(store: Store, case: str) -> None:
    """Mei's search and Mei's chat sources show ``Drive > Shared folder`` for the file, in the world and in the world
    without what she cannot read (the folder P and the vault group)."""
    w = _cut_off_world(case)
    gone = {r for r in w.records if r.endswith("-p")}
    s = f"PH-{case}-s"
    got = []
    for one in (w, without(w, gone, HIDDEN_SPACES[rp.MEI])):
        await store.clear(w)
        await store.load(named(one))
        found = await search(store, one, {"people": []})
        assert _found(found), (case, found["summary"])
        chat = await records_access(store, one, rp.MEI, "none")
        await store.clear(one)
        got.append((found["provenance"], chat["provenance"].get(s, {}).get("location")))
    for searched, chat_location in got:
        assert [row["location"] for row in searched] == [["Drive", "Shared folder"]], (case, got)
        assert chat_location == ["Drive", "Shared folder"], (case, got)
