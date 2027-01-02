"""Who opens a file made in a chat, decided by the real registry on a real graph store.

A file version opens to a person who can open the records it was made from now: its maker by those that were named,
anyone it is shared with by all of them. Shared by the Neo4j/ArangoDB file and the PostgreSQL one, so every store
answers the same cases. Storage is the unit tests' fake: what is asked here is who may read, not the bytes.
"""

from __future__ import annotations

import itertools
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.models.entities import ArtifactType
from app.modules.agents.context.told_files import ToldFiles
from app.modules.authz.chat_content_access import resolve_read_access
from app.services.artifact_registry.access import (
    ARTIFACT_SHARE_GRANT,
    AccessDeniedError,
    ArtifactNotFoundError,
    reader_edge,
)
from app.services.artifact_registry.gallery import (
    ArtifactGalleryService,
    ArtifactListQuery,
)
from app.services.artifact_registry.models import Actor, ArtifactProvenance
from app.services.artifact_registry.registry import ArtifactRegistryService
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.shared_chats import SharedChats
from tests.unit.services.artifact_registry.fakes import FakeBlobStore

if TYPE_CHECKING:
    import contextlib
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

C = CollectionNames
PEOPLE = ("maker", "reader")


class SourceWorld:
    def __init__(self, graph: IGraphDBProvider, org_id: str, run: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.graph, self.org_id, self.run = graph, org_id, run
        self.blob = FakeBlobStore()
        self.registry = ArtifactRegistryService(graph, self.blob)
        self.conversation = f"conv-{run}"
        self.artifacts: list[str] = []
        self.maker, self.reader = (Actor(org_id=org_id, user_id=f"uid-{who}-{run}") for who in PEOPLE)

        async def fetch(*, org_id: str, storage_document_id: str, version: int | None = None, **_: object) -> bytes:
            return await self.blob.get_buffer(org_id, storage_document_id, version)

        monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", fetch)

    def key(self, who: str) -> str:
        return f"key-{who}-{self.run}"

    def id(self, name: str) -> str:
        return f"{name}-{self.run}"

    def seeded(self) -> dict[str, list[str]]:
        """What `seed` wrote and the cases made, by collection."""
        records = [self.id(name) for name in ("src", "other", "foreign", "closed")]
        return {
            C.RECORDS.value: [*records, *self.artifacts],
            C.FILES.value: records,
            C.ARTIFACTS.value: self.artifacts,
            C.APPS.value: [self.id("app")],
            C.USERS.value: [self.key(who) for who in (*PEOPLE, "second")],
        }

    async def edge(self, collection: str, frm: tuple[str, str], to: tuple[str, str], **extra: object) -> None:
        assert await self.graph.batch_create_edges([{
            "from_collection": frm[0], "from_id": frm[1], "to_collection": to[0], "to_id": to[1],
            "createdAtTimestamp": 1, **extra,
        }], collection)

    async def give(self, record_id: str, who: str) -> None:
        # A file is shared itself, so no chat has to open it: what is asked here is its sources.
        direct = {"grantedVia": ARTIFACT_SHARE_GRANT} if record_id in self.artifacts else {}
        await self.edge(
            C.PERMISSION.value, (C.USERS.value, self.key(who)), (C.RECORDS.value, record_id), type="USER", role="READER", **direct,
        )

    async def lose(self, record_id: str, who: str) -> None:
        assert await self.graph.delete_edge(
            self.key(who), C.USERS.value, record_id, C.RECORDS.value, C.PERMISSION.value,
        )

    async def record(self, name: str, *, org_id: str | None = None) -> None:
        """A synced record both people were given."""
        rid = self.id(name)
        assert await self.graph.batch_upsert_nodes([{
            "id": rid, "orgId": org_id or self.org_id, "recordName": rid, "externalRecordId": rid, "recordType": "FILE",
            "origin": "CONNECTOR", "connectorName": "DRIVE", "connectorId": self.id("app"), "virtualRecordId": f"v-{rid}",
            "isDeleted": False, "indexingStatus": "COMPLETED", "version": 1, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }], C.RECORDS.value)
        assert await self.graph.batch_upsert_nodes([{"id": rid, "name": rid, "isFile": True}], C.FILES.value)
        await self.edge(C.IS_OF_TYPE.value, (C.RECORDS.value, rid), (C.FILES.value, rid))
        for who in PEOPLE:
            await self.give(rid, who)

    async def seed(self, *, with_foreign: bool) -> None:
        """`with_foreign`: also a record of another organization that both people hold an edge to. A store that keeps
        each organization apart can't hold one."""
        app = self.id("app")
        for who in PEOPLE:
            assert await self.graph.batch_upsert_nodes([{
                "id": self.key(who), "userId": f"uid-{who}-{self.run}", "orgId": self.org_id,
                "email": f"{who}-{self.run}@example.com", "isActive": True,
            }], C.USERS.value)
        assert await self.graph.batch_upsert_nodes([{
            "id": app, "orgId": self.org_id, "name": app, "type": "DRIVE", "appGroup": "g", "scope": "team",
            "isActive": True, "createdAtTimestamp": 1,
        }], C.APPS.value)
        for who in PEOPLE:
            await self.edge(
                C.USER_APP_RELATION.value, (C.USERS.value, self.key(who)), (C.APPS.value, app),
                syncState="COMPLETED", lastSyncUpdate=1,
            )
        await self.record("src")
        await self.record("other")
        if with_foreign:
            await self.record("foreign", org_id=f"other-{self.org_id}")

    async def make(
        self, sources: list[str] | None, *, name: str = "report.md", named: list[str] | None = None, given: list[str] | None = None,
    ) -> str:
        """The maker's file, from the seeded records `sources` names (`None`: not known), and `named` of them. `given`:
        those of the chat's earlier answers, which the maker could open when the run started."""
        made = await self.registry.register(
            actor=self.maker, name=name, artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown",
            content=b"# findings", conversation_id=self.conversation,
        )
        self.artifacts.append(made.artifact_id)
        await self.registry.record_derivation(
            output_artifact_id=made.artifact_id, output_version=made.version,
            provenance=ArtifactProvenance(
                version=0, run_id="run-1", task_id="t",
                source_record_ids=None if sources is None else [self.id(s) for s in sources],
                named_record_ids=None if named is None else [self.id(s) for s in named],
                opened_record_ids=[self.id(s) for s in given or ()],
            ),
        )
        return made.artifact_id

    async def opens(self, artifact_id: str, actor: Actor) -> bool:
        try:
            _ = await self.registry.get_content(actor=actor, artifact_id=artifact_id)
        except (AccessDeniedError, ArtifactNotFoundError):
            return False
        return True


async def the_maker_loses_the_file_with_its_source_and_gets_it_back(w: SourceWorld) -> None:
    report, apart = await w.make(["src"]), await w.make(["other"], name="apart.md")
    assert await w.opens(report, w.maker)
    await w.lose(w.id("src"), "maker")
    assert (await w.opens(report, w.maker), await w.opens(apart, w.maker)) == (False, True)
    await w.give(w.id("src"), "maker")
    assert await w.opens(report, w.maker)


async def a_reader_is_judged_by_their_own_access(w: SourceWorld) -> None:
    report = await w.make(["src", "other"])
    assert not await w.opens(report, w.reader)                      # not shared yet
    await w.give(report, "reader")
    assert await w.opens(report, w.reader)
    await w.lose(w.id("src"), "maker")
    assert (await w.opens(report, w.maker), await w.opens(report, w.reader)) == (False, True)
    await w.lose(w.id("other"), "reader")
    assert not await w.opens(report, w.reader)
    await w.give(w.id("other"), "reader")
    assert await w.opens(report, w.reader)


async def a_file_of_unknown_sources_is_the_maker_s_while_the_named_ones_open(w: SourceWorld) -> None:
    report = await w.make(None, named=["src"])
    await w.give(report, "reader")
    assert (await w.opens(report, w.maker), await w.opens(report, w.reader)) == (True, False)
    await w.lose(w.id("src"), "maker")
    assert not await w.opens(report, w.maker)


async def a_reader_is_given_what_is_known_to_have_no_source_and_not_what_is_unknown(w: SourceWorld) -> None:
    none, unknown = await w.make([]), await w.make(None, name="unknown.md")
    gallery = ArtifactGalleryService(w.graph)
    for artifact_id in (none, unknown):
        await w.give(artifact_id, "reader")
    assert [await w.opens(a, w.maker) for a in (none, unknown)] == [True, True]
    assert [await w.opens(a, w.reader) for a in (none, unknown)] == [True, False]
    assert [item.artifact_id for item in (await gallery.list(w.reader, ArtifactListQuery())).items] == [none]
    assert await resolve_read_access(
        w.graph, user_id=w.reader.user_id, org_id=w.org_id, record=unknown, newest_readable=True,
    ) is None


async def a_record_of_another_organization_opens_nothing(w: SourceWorld) -> None:
    """The twin differs in nothing but its source's organization: it opens, so what closes the other is that."""
    report, twin = await w.make(["foreign"]), await w.make(["other"], name="twin.md")
    for artifact_id in (report, twin):
        await w.give(artifact_id, "reader")
    (entry,) = await w.registry.lineage.provenance_of(report)
    assert entry.source_record_ids == [w.id("foreign")]
    assert [await w.opens(twin, who) for who in (w.maker, w.reader)] == [True, True]
    assert [await w.opens(report, who) for who in (w.maker, w.reader)] == [False, False]


async def the_files_page_follows_the_same_rule(w: SourceWorld) -> None:
    """The page's list, details and versions, and the check its preview and download make, for the maker and for a
    reader the file is shared with."""
    report, apart = await w.make(["src"]), await w.make(["other"], name="apart.md")
    for artifact_id in (report, apart):
        await w.give(artifact_id, "reader")
    gallery = ArtifactGalleryService(w.graph)

    async def given(actor: Actor) -> dict[str, list[bool]]:
        listed = {item.artifact_id for item in (await gallery.list(actor, ArtifactListQuery())).items}
        out: dict[str, list[bool]] = {}
        for artifact_id in (report, apart):
            shown = [artifact_id in listed]
            for ask in (gallery.get, gallery.list_versions):
                try:
                    _ = await ask(actor, artifact_id)
                    shown.append(True)
                except ArtifactNotFoundError:
                    shown.append(False)
            shown += [
                await resolve_read_access(
                    w.graph, user_id=actor.user_id, org_id=actor.org_id, record=artifact_id, version=version, newest_readable=True,
                ) is not None
                for version in (None, 1)
            ]
            out[artifact_id] = shown
        return out

    async def found(actor: Actor) -> tuple[int, int, int, int]:
        """The page and its totals, searched by the file's own name."""
        page = await gallery.list(actor, ArtifactListQuery(search="report.md"))
        return len(page.items), page.total_count, page.total_pages, page.counts["all"]

    open_, closed = [True] * 5, [False] * 5
    for who, actor, other in (("maker", w.maker, w.reader), ("reader", w.reader, w.maker)):
        assert await given(actor) == {report: open_, apart: open_}
        await w.lose(w.id("src"), who)
        assert await given(actor) == {report: closed, apart: open_}
        assert (await found(actor), await found(other)) == ((0, 0, 0, 0), (1, 1, 1, 1))
        assert await given(other) == {report: open_, apart: open_}
        await w.give(w.id("src"), who)
        assert await given(actor) == {report: open_, apart: open_}


async def a_source_lost_while_the_run_works_is_named_and_a_deleted_one_is_not(w: SourceWorld) -> None:
    for name in ("src", "other"):
        await w.lose(w.id(name), "maker")
    assert await w.graph.update_node(w.id("other"), C.RECORDS.value, {"isDeleted": True})
    # `other`: found by an earlier search of the chat, and deleted before this file is made.
    report = await w.make(None, given=["src", "other", "no-record"])
    (entry,) = await w.registry.lineage.provenance_of(report)
    assert entry.named_record_ids == [w.id("src")]
    assert not await w.opens(report, w.maker)
    await w.give(w.id("src"), "maker")
    assert await w.opens(report, w.maker)


async def a_failed_owner_read_is_no_answer_and_no_copy_is_made_on_it(
    w: SourceWorld, owner_read_fails: Callable[[], contextlib.AbstractContextManager[None]],
) -> None:
    report = await w.make(None, named=["src"])

    async def copy() -> str:
        made = await w.registry.copy_to_conversation(
            actor=w.maker, artifact_id=report, up_to_version=1, conversation_id=f"{w.conversation}-2",
        )
        w.artifacts.append(made.artifact_id)
        return made.artifact_id

    with owner_read_fails():
        for read in (lambda: w.registry.get_content(actor=w.maker, artifact_id=report), copy):
            with pytest.raises(Exception) as failed:  # each store has its own error for an outage
                _ = await read()
            assert not isinstance(failed.value, (AccessDeniedError, ArtifactNotFoundError))
    assert await w.opens(await copy(), w.maker)


async def of_several_files_of_a_name_the_one_written_to_last_is_taken(w: SourceWorld) -> None:
    async def write(artifact_id: str, content: bytes) -> None:
        nonlocal now
        now += 1000     # no two are written in one millisecond
        with patch("app.services.artifact_registry.versioning.get_epoch_timestamp_in_ms", return_value=now):
            _ = await w.registry.add_version(actor=w.maker, artifact_id=artifact_id, content=content)

    async def taken() -> str:
        return (await w.registry.resolve(actor=w.maker, ref="report.md", conversation_id=w.conversation)).artifact_id

    several = [await w.make([]) for _ in range(7)]      # more than one page was once read, in no order
    now = get_epoch_timestamp_in_ms()
    for n in (4, 0, 6, 2):
        await write(several[n], f"by {n}".encode())
        assert await taken() == several[n]
    assert await w.graph.update_node(several[2], C.RECORDS.value, {"isDeleted": True})
    assert await taken() == several[6]


async def a_turn_kept_to_its_own_files_saves_onto_its_own_among_many(w: SourceWorld) -> None:
    told = ToldFiles(this_run_only=True, run_ids=frozenset({"this-run"}))
    turn = w.maker.model_copy(update={"run_id": "this-run"})

    async def save(content: bytes) -> tuple[str, int]:
        saved, _ = await w.registry.register_output(
            actor=turn, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/markdown", content=content,
            conversation_id=w.conversation, told=told,
        )
        w.artifacts.append(saved.artifact_id)
        return saved.artifact_id, saved.version

    others = [await w.make([]) for _ in range(6)]
    own, first = await save(b"one")
    others += [await w.make([]) for _ in range(6)]
    assert own not in others and first == 1
    assert await save(b"two") == (own, 2)
    # Another turn writes to it: the next save makes a separate file, which is then the turn's own.
    _ = await w.registry.add_version(actor=w.maker, artifact_id=own, content=b"theirs")
    separate, first = await save(b"three")
    assert separate not in {own, *others} and first == 1
    assert await save(b"four") == (separate, 2)


async def a_file_is_found_by_name_with_one_read_a_hundred(w: SourceWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads that look the name up: one for a single file; for 300, four pages and one of when they were written."""
    reads: list[str] = []

    def counted(name: str) -> None:
        read = getattr(w.graph, name)

        async def counting(collection: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            reads.append(name)
            return await read(collection, *args, **kwargs)

        monkeypatch.setattr(w.graph, name, counting)

    async def look_up() -> tuple[str, list[str]]:
        reads.clear()
        found = await w.registry._files_named(w.maker, "report.md", w.conversation, None, first_made=False)
        return found[0].get("_key") or found[0]["id"], list(reads)

    only = await w.make([])
    counted("get_documents_paginated")
    counted("get_nodes_by_field_in")
    assert await look_up() == (only, ["get_documents_paginated"])
    more = [w.id(f"more-{n:03}") for n in range(299)]
    for collection in (C.ARTIFACTS.value, C.RECORDS.value):
        doc = {k: v for k, v in (await w.graph.get_document(only, collection) or {}).items() if k not in ("_id", "_rev", "_key")}
        assert await w.graph.batch_upsert_nodes(
            [{**doc, "id": key, "externalRecordId": f"doc-{key}", "createdAtTimestamp": 1} if collection == C.RECORDS.value
             else {**doc, "id": key, "versions": None} for key in more], collection,
        )
    w.artifacts.extend(more)
    assert await look_up() == (only, ["get_documents_paginated"] * 4 + ["get_nodes_by_field_in"])


async def every_grant_on_a_file_is_read_with_many(w: SourceWorld) -> None:
    """One that was dropped would change who opens the file, the owner's most of all."""
    second = w.key("second")
    assert await w.graph.batch_upsert_nodes(
        [{"id": second, "userId": f"uid-second-{w.run}", "orgId": w.org_id, "email": f"second-{w.run}@example.com", "isActive": True}],
        C.USERS.value,
    )
    shared, own = await w.make(["src"]), await w.make(["src"])
    for key in (w.key("reader"), second):
        assert await w.graph.batch_create_edges([reader_edge(key, shared, direct=False, chat=True, now=1)], C.PERMISSION.value)

    def held(edges: list[dict[str, Any]]) -> list[tuple[str, str]]:
        return sorted((str(e.get("from_id") or e["_from"].partition("/")[2]), e["role"]) for e in edges)

    many = await w.graph.get_record_grants([shared, "never there", own])
    for record_id in (shared, own):
        alone = await w.graph.get_edges_to_node(f"{C.RECORDS.value}/{record_id}", C.PERMISSION.value, raise_on_error=True)
        assert held(many[record_id]) == held(alone)
    assert held(many[shared]) == sorted([(w.key("maker"), "OWNER"), (w.key("reader"), "READER"), (second, "READER")])
    assert not many.get("never there")


async def a_file_is_a_chats_only_where_no_other_edge_gives_it(
    w: SourceWorld, one_more_edge: Callable[[dict[str, Any]], Awaitable[None]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every pair of edges a person can hold onto one file, written in both orders, as each store returns another one first.
    ``one_more_edge`` writes one beside those that are there. What the check says, the route for one file, the one for many
    and the download must all say the same."""
    chats, worlds = SharedChats(monkeypatch), {}

    async def hold(artifact_id: str, who: str, *ways: str) -> None:
        for way in ways:
            edge = reader_edge(w.key(who), artifact_id, direct=way == "direct", chat=way == "chat", now=1)
            await one_more_edge({**edge, "role": "OWNER"} if way == "owner" else edge)

    for ways in itertools.product(("chat", "direct", "owner"), repeat=2):
        worlds["reader", *ways] = artifact_id = await w.make(["src"])
        await hold(artifact_id, "reader", *ways)
    for ways in ((), ("chat", "owner"), ("owner", "chat")):
        worlds["owner", *ways] = artifact_id = await w.make(["src"])
        await w.lose(artifact_id, "maker")
        await hold(artifact_id, "maker", *ways)
        await hold(artifact_id, "reader", "chat")
    another_way = {name for name in worlds if name[0] == "reader" and set(name[1:]) != {"chat"}}
    has_owner = worlds.keys() - {("owner",)}
    gallery, by_id = ArtifactGalleryService(w.graph), {artifact_id: name for name, artifact_id in worlds.items()}

    async def opened() -> dict[str, set[tuple[str, ...]]]:
        async def alone(artifact_id: str) -> bool:
            try:
                return bool(await gallery.get(w.reader, artifact_id))
            except ArtifactNotFoundError:
                return False

        found = await w.graph.check_access(w.key("reader"), w.org_id, node_ids=list(by_id))
        return {
            "the check": {by_id[i] for i in found.node_ids},
            "one": {by_id[i] for i in by_id if await alone(i)},
            "many": {by_id[detail.artifact_id] for detail in await gallery.open_among(w.reader, list(by_id))},
            "the download": {by_id[i] for i in by_id if await w.opens(i, w.reader)},
        }

    async def expect(names: set[tuple[str, ...]]) -> None:
        for place, there in (await opened()).items():
            assert there == names, (place, there ^ names)

    await expect(another_way)      # the chat was taken away
    chats.opens = {(w.org_id, w.reader.user_id, artifact_id) for artifact_id in by_id}
    chats.held_for = dict.fromkeys(by_id, w.reader.user_id)      # only the reader's own message names the files
    await expect(another_way)
    chats.held_for = dict.fromkeys(by_id, w.maker.user_id)
    await expect(another_way | has_owner)


async def opening_many_files_costs_the_statements_of_one(
    w: SourceWorld, asked: Callable[[], int], monkeypatch: pytest.MonkeyPatch, *, above_a_source: int = 3,
) -> None:
    """The reads are made for all of them together, never for each.
    ``asked``: how many statements the store was asked so far; ``above_a_source``: the most it takes to look at what is
    above a source that is there, however many there are."""
    SharedChats(monkeypatch)
    await w.record("closed")
    await w.lose(w.id("closed"), "reader")
    fates: dict[str, list[str]] = {"gone": [str(uuid.uuid4()) for _ in range(6)], "chat taken away": [], "source closed": []}
    for _ in range(6):
        fates["chat taken away"].append(await w.make(["src"]))
        fates["source closed"].append(await w.make(["closed"]))
    for fate, by_chat in (("chat taken away", True), ("source closed", False)):
        for artifact_id in fates[fate]:
            edge = reader_edge(w.key("reader"), artifact_id, direct=not by_chat, chat=by_chat, now=1)
            assert await w.graph.batch_create_edges([edge], C.PERMISSION.value)
    gallery, cost = ArtifactGalleryService(w.graph), {}
    await gallery.open_among(w.reader, fates["gone"])  # what a process reads once is read
    for fate, ids in fates.items():
        for n in (1, 6):
            before = asked()
            assert await gallery.open_among(w.reader, ids[:n]) == []
            cost[fate, n] = asked() - before
    assert cost["gone", 1] > 0
    assert len({cost[fate, n] for fate in ("gone", "chat taken away") for n in (1, 6)}) == 1, cost
    # Only the containers above a source that is there are read besides.
    assert cost["source closed", 1] == cost["source closed", 6] <= cost["gone", 1] + above_a_source, cost
