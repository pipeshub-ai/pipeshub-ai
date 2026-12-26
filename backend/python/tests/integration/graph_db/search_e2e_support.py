"""Search, keyword grep and title matches end to end through ``ops.search.execute_search`` on a real graph.

The real ``RetrievalService`` (its scope, people filter and hit checks), the real title lookup and read gate, and the
real grep (scans of real record files, the merge) run against the store. Stand-ins, at their interfaces: the vector
index (``VectorIndex``), the entity vector store the title lookup asks, the publications store, the blob store the
content builder reads, and storage config.

Under the turn's people or dates, grep and title matches stay off and the content search answers alone; the
cases here hold that, the call's shared scope computations, the delegated caller's bound and the reader's own access.

Record files live under a temporary home, as the indexer writes them:
``<home>/.local/PipesHub/<org>/PipesHub/records/<connector>/<group>/<record>/record_<vrid>.json``.
"""
from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import os
import re
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.agents.actions.knowledge_graph.ops import search as search_ops
from app.modules.retrieval.allowed_scope import ScopeFlights
from app.modules.retrieval.entity_permissions import get_entity_access_context
from app.modules.retrieval.title_hits import TitleScope, find_title_matches
from app.utils.citations import _ANY_REF_TARGET
from harness_core.knowledge.publications import ReadGrant
from tests.integration.graph_db.search_under_filters_support import (
    Publications,
    VectorIndex,
    _people_k,
    _scan_cap,
    retrieval_for,
)
from tests.support.ai_mode_config import resolver_ready
from tests.unit.modules.retrieval.people_oracle import app_of, token
from tests.unit.modules.retrieval.people_world import (
    ARJUN,
    MEI,
    ORG_A,
    ORG_B,
    PRIYA,
    SAM,
    Edge,
    World,
    build_spec_world,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

    from tests.integration.graph_db.title_store_support import Store

QUERY = "falcon"
AUTHOR_PRIYA = [{"roles": ["author"], "ids": [PRIYA]}]
_PDF = "application/pdf"

# By Priya (pass the people filter) / by Arjun (fail it): found by meaning only, by keyword only, by name only.
VEC, GREP, TITLE = "E-VEC", "E-GREP", "E-TITLE"
VEC_X, GREP_X, TITLE_X = "E-VEC-X", "E-GREP-X", "E-TITLE-X"
# Priya's, matching the keyword, that only Arjun may open; and other orgs' records with the keyword.
HIDDEN = "E-HIDDEN"
# Priya's keyword record that Mei reads and Arjun does not: the caller bound, for grep.
MEI_ONLY = "E-MEI-ONLY"
# Priya's unindexed record, named for the query, that Mei reads and Arjun does not: the caller bound, for titles.
MEI_TITLE = "E-MEI-TITLE"
# Priya's keyword record in the org's second connector (source fan-out).
GREP2 = "E-GREP2"
APP2 = "app2-{org}"


def _vrid(rid: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, rid))


def _rec(rid: str, org: str, *, text: str | None, name: str, status: str = "COMPLETED", created: int = 3000) -> dict:
    return {"id": rid, "org": org, "recordType": "FILE", "created": created, "updated": created, "extension": "pdf",
            "mimeType": _PDF, "name": name, "status": status, "vrid": _vrid(rid), "text": text}


def e2e_world() -> World:
    world = build_spec_world()
    for rec in world.records.values():  # the spec world's records are not part of these cases: never found
        rec.update(status="FAILED", mimeType="text/html")
    world.records.update({
        VEC: _rec(VEC, ORG_A, text="quarterly numbers", name="board deck"),
        GREP: _rec(GREP, ORG_A, text="the falcon contract", name="supplier terms"),
        TITLE: _rec(TITLE, ORG_A, text=None, name="falcon plan", status="QUEUED"),
        VEC_X: _rec(VEC_X, ORG_A, text="quarterly numbers too", name="other deck"),
        GREP_X: _rec(GREP_X, ORG_A, text="falcon falcon", name="other terms"),
        TITLE_X: _rec(TITLE_X, ORG_A, text=None, name="falcon roadmap", status="QUEUED"),
        HIDDEN: _rec(HIDDEN, ORG_A, text="falcon secret", name="hidden memo"),
        MEI_ONLY: _rec(MEI_ONLY, ORG_A, text="falcon notes", name="mei notes"),
        MEI_TITLE: _rec(MEI_TITLE, ORG_A, text=None, name="falcon mei draft", status="QUEUED"),
        GREP2: {**_rec(GREP2, ORG_A, text="falcon in the second connector", name="second terms"), "app": APP2},
    })
    world.edges += [
        *(Edge("records", r, "users", PRIYA, "AUTHORED_BY") for r in (VEC, GREP, TITLE, HIDDEN, MEI_ONLY, MEI_TITLE, GREP2)),
        *(Edge("records", r, "users", ARJUN, "AUTHORED_BY") for r in (VEC_X, GREP_X, TITLE_X)),
    ]
    world.grants += [
        *({"kind": "org", "org": ORG_A, "record": r} for r in (VEC, GREP, TITLE, VEC_X, GREP_X, TITLE_X, GREP2)),
        {"kind": "user", "user": ARJUN, "record": HIDDEN},
        {"kind": "user", "user": MEI, "record": MEI_ONLY},
        {"kind": "user", "user": MEI, "record": MEI_TITLE},
    ]
    return world


def add_unreadable(world: World) -> None:
    """Records with the keyword and Priya as author that Mei cannot open: one in her org, one in another org."""
    world.records["E-LEAK-A"] = _rec("E-LEAK-A", ORG_A, text="falcon falcon falcon", name="falcon leak a")
    world.records["E-LEAK-B"] = _rec("E-LEAK-B", ORG_B, text="falcon falcon falcon", name="falcon leak b")
    world.edges += [Edge("records", "E-LEAK-A", "users", PRIYA, "AUTHORED_BY"),
                    Edge("records", "E-LEAK-B", "users", SAM, "AUTHORED_BY")]
    world.grants += [{"kind": "user", "user": ARJUN, "record": "E-LEAK-A"}, {"kind": "org", "org": ORG_B, "record": "E-LEAK-B"}]


def title_vectors(world: World, hits: list[str]) -> MagicMock:
    """The entity vector store at its interface: the title search finds ``hits`` (by record name), in that order."""
    store = MagicMock()
    found = [{"entityId": h, "entityType": "record", "name": world.records[h]["name"], "score": 1.0 - n / 1000}
             for n, h in enumerate(hits)]

    async def passes(query: str, org_id: str, scopes: list, **kwargs: object) -> list[list[dict]]:
        top_k = int(kwargs.get("top_k") or 10)
        return [found[:top_k] if i == 0 else [] for i in range(len(scopes))]

    store.search_entities_passes = AsyncMock(side_effect=passes)
    store.dense_similarities = AsyncMock(side_effect=lambda query, texts: [1.0] * len(texts))
    return store


class GatePublications:
    """The publications store at the read gate's interface (``PublicationReads``): on, nothing published to anyone."""

    def __init__(self, *, on: bool = True) -> None:
        self.on = on

    async def enabled(self) -> bool:
        return self.on

    async def read_grants(self, user_id: str | None, org_id: str, record_ids: list[str], *, own: Any) -> dict[str, ReadGrant]:  # noqa: ANN401
        return {rid: ReadGrant("own" if rid in own else "denied") for rid in record_ids}


class Harness:
    """One store, one world, a record tree under ``home``."""

    def __init__(self, store: Store, world: World, home: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.store, self.world, self.home, self.monkeypatch = store, world, home, monkeypatch
        self.publications = Publications(store, world)
        self.retrieval = retrieval_for(store, world, self.publications)
        self.index: VectorIndex = self.retrieval.vector_db_service  # type: ignore[assignment]
        self.index.only = {VEC, VEC_X, HIDDEN, "E-LEAK-A", "E-LEAK-B"}
        self.loads = 0
        self.mappings: dict[str, list[dict]] = {}

    def write_files(self) -> None:
        """Each indexed record's file under the org's records folder, and its vrid -> document mapping."""
        self.mappings = {}
        for rid, rec in self.world.records.items():
            if not rec.get("text") or rec.get("status") != "COMPLETED":
                continue
            org = self.store.org(rec["org"])
            app = app_of({**rec, "org": org})
            folder_rel = f"records/{app}/rg"
            doc_id = f"doc-{rid}-{self.loads}"
            name = f"record_{rec['vrid']}"
            body = {"recordName": rec["name"], "block_containers": {"blocks": [{"index": 0, "data": rec["text"]}]}}
            folder = os.path.join(self.home, ".local", "PipesHub", org, "PipesHub", folder_rel, doc_id)
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, f"{name}.json"), "w", encoding="utf-8") as fh:
                json.dump(body, fh)
            self.mappings.setdefault(rec["org"], []).append({"_key": rec["vrid"], "documentId": doc_id, "orgId": org})

    async def load(self) -> None:
        self.loads += 1
        # A fresh vrid per load: on PostgreSQL each load writes new orgs, and a mapping node is keyed by its vrid.
        for rid, rec in self.world.records.items():
            if rec.get("vrid"):
                rec["vrid"] = _vrid(f"{rid}#{self.loads}")
        await self.store.load(self.world)
        self.write_files()
        for org, nodes in self.mappings.items():
            with self.store.scope(org):
                await self.store.provider.batch_upsert_nodes(nodes, "virtualRecordToDocIdMapping")

    def state(self, *, reader: str = MEI, filters: dict | None = None, caller: str | None = None, **extra: Any) -> dict:  # noqa: ANN401
        org = self.store.org(ORG_A)
        config = self.config()
        user_info: dict[str, Any] = {"userId": token(reader), "orgId": org}
        if caller:
            user_info["callerUserId"] = token(caller)
        return {
            "logger": search_ops.logger, "retrieval_service": self.retrieval, "graph_provider": self.store.provider,
            "config_service": config, "org_id": org, "user_id": token(reader), "user_info": user_info,
            "filters": {"apps": [f"app-{org}"], "kb": [], **(filters or {})}, "final_results": [], "llm": None, **extra,
        }

    @staticmethod
    def config() -> MagicMock:
        config = MagicMock()
        # One answer for every key: blob storage reads the first two; the Knowledge listing (navigate) signs its cursors with the secret.
        config.get_config = AsyncMock(return_value={"storageType": "local", "mountName": "PipesHub", "scopedJwtSecret": "e2e-cursor-secret"})
        # The search tool asks the AI-mode resolver which mode the org is in; with no AI models document saved it is a cloud turn.
        return resolver_ready(config)

    @contextlib.contextmanager
    def running(self) -> Iterator[None]:
        self.monkeypatch.setenv("HOME", self.home)
        self.monkeypatch.setenv("STORAGE_SEARCH_ALLOW_UNCONFINED", "true")
        self.monkeypatch.setenv("PATTERN_MATCH_INDEX", "false")
        self.monkeypatch.setenv("TIMELINE_SUMMARIES", "false")
        with self.store.scope(ORG_A), patch.object(search_ops, "BlobStorage", return_value=self.blob()):
            yield

    def blob(self) -> MagicMock:
        world = self.world
        by_vrid = {rec["vrid"]: rec for rec in world.records.values() if rec.get("vrid")}

        async def read(virtual_record_id: str, org_id: str, **_kw: Any) -> dict | None:  # noqa: ANN401
            rec = by_vrid.get(virtual_record_id)
            if rec is None or not rec.get("text"):
                return None
            return {"virtual_record_id": virtual_record_id, "record_name": rec["name"], "org_id": org_id,
                    "block_containers": {"blocks": [{"index": 0, "type": "text", "format": "txt", "data": rec["text"]}],
                                         "block_groups": []}}

        blob = MagicMock()
        blob.get_record_from_storage = AsyncMock(side_effect=read)
        blob.get_document_ids_by_virtual_record_ids = AsyncMock(return_value={})
        return blob

    async def search(self, **kwargs: Any) -> str:  # noqa: ANN401
        state_kwargs = {k: kwargs.pop(k) for k in ("reader", "filters", "caller") if k in kwargs}
        extra = kwargs.pop("extra", {})
        with self.running():
            out = await search_ops.execute_search(self.state(**state_kwargs, **extra), QUERY, **kwargs)
        return out if isinstance(out, str) else json.dumps(out, default=str)


def listed(world: World, text: str) -> set[str]:
    """The case records an answer names (by record name or record id)."""
    found = set()
    for rid, rec in world.records.items():
        if not rid.startswith("E-"):
            continue
        if re.search(re.escape(rec["name"]), text) or re.search(re.escape(rid) + r"(?![\w-])", text):
            found.add(rid)
    return found


# The ref the product matches in an answer (``app.utils.citations``): ``ref`` then hex and dashes, at least one digit, so
# a dashed id is one token. The leading word boundary leaves ``pref1`` and ``refund-policy`` alone.
_CITATION_REF = re.compile(rf"\b{_ANY_REF_TARGET}")


def refs_by_position(text: str) -> str:
    """``text`` with each citation ref replaced by its first-seen position (``ref#1``, ``ref#2``, ...), so answers are
    compared independently of how citation refs are numbered; which sources share a ref still has to match."""
    seen: dict[str, str] = {}
    return _CITATION_REF.sub(lambda m: seen.setdefault(m.group(0), f"ref#{len(seen) + 1}"), text)


# ---- the cases --------------------------------------------------------------------------------------------------------


async def check_union_of_three_paths(h: Harness) -> None:
    """Unfiltered, a record found by meaning only, one by keyword only and one by name only are all listed. Under the
    turn's people filter only the content search answers: grep and titles stay off rather than list records outside
    it, so the keyword-only and name-only records, though by Priya, are not listed."""
    await h.load()
    titles = {"entity_vector_store": title_vectors(h.world, [TITLE, TITLE_X])}
    text = await h.search(extra=titles)
    assert {VEC, VEC_X, GREP, GREP_X, MEI_ONLY, TITLE, TITLE_X} <= listed(h.world, text), text
    text = await h.search(filters={"people": AUTHOR_PRIYA}, extra=titles)
    assert listed(h.world, text) == {VEC}, text


async def check_too_broad_renders_no_titles_or_grep(h: Harness) -> None:
    """A people filter too broad to resolve answers that it is too broad, and nothing else comes in beside it."""
    await h.load()
    with _scan_cap(h.store, 1), _people_k(1):
        text = await h.search(filters={"people": AUTHOR_PRIYA},
                              extra={"entity_vector_store": title_vectors(h.world, [TITLE, TITLE_X])})
    assert listed(h.world, text) == set(), text
    assert "too many" in text.lower(), text


class _Recorder(ScopeFlights):
    made: list[_Recorder] = []

    def __init__(self) -> None:
        super().__init__()
        _Recorder.made.append(self)


async def check_early_return_cancels_unfinished_flights(h: Harness) -> None:
    """The content search under people starts its scope on the real store, stops waiting for it and fails: the call
    returns, and the scope computation left without a waiter is cancelled, not left running."""
    await h.load()
    gate = asyncio.Event()
    real_scope = h.retrieval.allowed_scope
    real_search = h.retrieval.search_with_filters

    async def slow_scope(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        await gate.wait()
        return await real_scope(*args, **kwargs)

    async def gives_up(*args: Any, **kwargs: Any) -> dict:  # noqa: ANN401
        waiting = asyncio.ensure_future(real_search(*args, **kwargs))
        await asyncio.sleep(0.5)  # the scope computation is running by now
        waiting.cancel()  # a waiter that stops waiting leaves the shared computation running
        with contextlib.suppress(asyncio.CancelledError):
            await waiting
        return {"status_code": 500, "status": "error", "message": "down"}

    h.retrieval.allowed_scope = slow_scope  # type: ignore[method-assign]
    h.retrieval.search_with_filters = gives_up  # type: ignore[method-assign]
    _Recorder.made.clear()
    try:
        with patch.object(search_ops, "ScopeFlights", _Recorder):
            text = await h.search(filters={"people": AUTHOR_PRIYA})
        assert "down" in text
        flights = _Recorder.made[0]._flights
        assert len(flights) == 1, flights
        assert all(t.cancelled() for t in flights.values())
    finally:
        gate.set()


async def check_scope_not_reused_across_execute_search_calls(h: Harness) -> None:
    """One scope computation per call under people; a second call computes its own."""
    await h.load()
    calls = 0
    real = h.retrieval.allowed_scope

    async def counted(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        nonlocal calls
        calls += 1
        return await real(*args, **kwargs)

    h.retrieval.allowed_scope = counted  # type: ignore[method-assign]
    first = await h.search(filters={"people": AUTHOR_PRIYA})
    assert calls == 1 and VEC in listed(h.world, first), first
    await h.search(filters={"people": AUTHOR_PRIYA})
    assert calls == 2


async def check_titles_and_grep_honour_caller_bound(h: Harness) -> None:
    """An agent reads as Mei on Arjun's behalf (publications on, nothing published): Mei's records that Arjun cannot
    open are listed by neither grep nor titles; the records both read are."""
    await h.load()
    h.publications.on = True
    titles = {"entity_vector_store": title_vectors(h.world, [TITLE, MEI_TITLE])}
    with patch("app.harness.knowledge.read_gate.KnowledgePublications", return_value=GatePublications()):
        text = await h.search(caller=ARJUN, extra=titles)
        assert not {MEI_ONLY, MEI_TITLE} & listed(h.world, text), text
        assert {GREP, TITLE} <= listed(h.world, text), text
        # control: Mei for herself sees both
        text = await h.search(extra=titles)
        assert {MEI_ONLY, MEI_TITLE, GREP, TITLE} <= listed(h.world, text), text


async def check_records_the_reader_cannot_open_never_change_grep(h: Harness) -> None:
    """Records with the keyword that Mei cannot open, in her org and in another, change nothing in the answer."""
    await h.load()
    before = refs_by_position((await h.search()).replace(h.store.org(ORG_A), "ORG"))
    add_unreadable(h.world)
    await h.load()
    after = refs_by_position((await h.search()).replace(h.store.org(ORG_A), "ORG"))
    assert listed(h.world, before) == listed(h.world, after), (before, after)
    assert {VEC, VEC_X, GREP, GREP_X, MEI_ONLY} <= listed(h.world, after), after
    assert not {HIDDEN, "E-LEAK-A", "E-LEAK-B"} & listed(h.world, after), after
    strip = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|rec-\w+|doc-[\w-]+|\b\d{6,}\b")
    # Each load writes its files under fresh names, and hits that tie keep the order the scan found them in, so
    # the answer is compared as its text outside the record blocks and the sorted blocks.
    a, b = (_blocks(strip.sub("", t)) for t in (before, after))
    assert a == b, "\n".join(difflib.unified_diff(a.splitlines(), b.splitlines(), "before", "after", lineterm=""))


def _blocks(text: str) -> str:
    blocks = re.findall(r"<record>.*?</record>", text, flags=re.S)
    return "\n".join([re.sub(r"<record>.*?</record>", "<record/>", text, flags=re.S), *sorted(blocks)])


def delegated_world() -> World:
    """Two unindexed records Mei authored: R-PUB only Priya reads, R-BOTH both read; and R-CREATOR, authored by Arjun,
    that only Priya reads."""
    world = build_spec_world()
    for rid, author in (("R-PUB", MEI), ("R-BOTH", MEI), ("R-CREATOR", ARJUN)):
        world.records[rid] = {"id": rid, "org": ORG_A, "recordType": "FILE", "created": 7000, "updated": 7000, "extension": None,
                              "mimeType": _PDF, "status": "QUEUED", "name": f"report {rid}"}
        world.edges.append(Edge("records", rid, "users", author, "AUTHORED_BY"))
        world.grants.append({"kind": "user", "user": PRIYA, "record": rid})
    world.grants.append({"kind": "user", "user": MEI, "record": "R-BOTH"})
    return world


async def _titles(store: Store, reader: str, *, caller: str | None, vectors: MagicMock, publications: GatePublications) -> set[str]:
    with store.scope(ORG_A):
        context = await get_entity_access_context(None, store.provider, org_id=store.org(ORG_A), user_id=token(reader))
        found = await find_title_matches(vectors, store.provider, context, "report",
                                         TitleScope(token(reader), caller_user_id=token(caller) if caller else None),
                                         publications=publications)
    return {m.record_id for m in found}


async def check_titles_honour_caller_bound(store: Store) -> None:
    """``find_title_matches`` on the real access reads and read gate: Priya's search on Mei's behalf lists only what
    Mei reads too; Priya for herself, or with publications off, lists all three."""
    world = delegated_world()
    await store.load(world)
    hits = ["R-PUB", "R-BOTH", "R-CREATOR"]
    world_vectors = title_vectors(world, hits)
    assert await _titles(store, PRIYA, caller=MEI, vectors=world_vectors, publications=GatePublications()) == {"R-BOTH"}
    assert await _titles(store, PRIYA, caller=None, vectors=world_vectors, publications=GatePublications()) == set(hits)
    # with publications off the content search is the reader's alone (``_publication_scope``), and so are titles
    assert await _titles(store, PRIYA, caller=MEI, vectors=world_vectors, publications=GatePublications(on=False)) == set(hits)


CASES = [
    "union_of_three_paths", "too_broad_renders_no_titles_or_grep", "early_return_cancels_unfinished_flights",
    "scope_not_reused_across_execute_search_calls", "titles_and_grep_honour_caller_bound",
    "records_the_reader_cannot_open_never_change_grep",
]
