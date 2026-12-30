"""What a code edge build reads of its repository, on every graph store: a world with a much larger neighbour, and the reads."""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, OriginTypes, ProgressStatus
from app.modules.code_graph import edge_build_trigger
from app.modules.code_graph import edge_builder as eb

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RECORDS, BLOCKS = CollectionNames.RECORDS.value, CollectionNames.BLOCKS.value
CHANGED_AT = 10**12  # when the changed files were; every other record is older than the watermark
SINCE = CHANGED_AT - 60_000
logger = logging.getLogger("repository-reads")


@dataclass
class World:
    """One organisation: the repository asked about, with an issue and a file in the trash, and a much larger neighbour; the same group id in
    another organisation."""

    org: str = field(default_factory=lambda: uuid.uuid4().hex)
    other_org: str = field(default_factory=lambda: uuid.uuid4().hex)
    files: int = 40
    neighbour: int = 2000

    def __post_init__(self) -> None:
        self.repo, self.next_repo = f"{self.org}-g1", f"{self.org}-g2"

    def _record(self, key: str, group: str, **fields: object) -> dict:
        return {
            "id": f"{self.org}-{key}", "orgId": self.org, "recordGroupId": group, "recordType": "CODE_FILE",
            "indexingStatus": ProgressStatus.COMPLETED.value, "connectorId": f"{self.org}-c", "externalRecordId": f"x-{key}",
            "recordName": f"{key}.py", "origin": OriginTypes.CONNECTOR.value, "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **fields,
        }

    def _block(self, key: str, group: str, **fields: object) -> dict:
        return {
            "id": f"{self.org}-{key}", "orgId": self.org, "recordGroupId": group, "recordId": f"{self.org}-f00000", "connectorId": f"{self.org}-c",
            "name": key, "kind": "function", "qualifiedName": f"function:{key}", "language": "python", "parserVersion": "1", **fields,
        }

    def ids(self, *keys: str) -> set[str]:
        return {f"{self.org}-{key}" for key in keys}

    @property
    def code_files(self) -> set[str]:
        return self.ids(*(f"f{i:05d}" for i in range(self.files)), "trashed", "waiting", "reindexed")

    @property
    def changed(self) -> set[str]:
        return self.ids("waiting", "reindexed", "issue")

    @property
    def blocks(self) -> set[str]:
        return self.ids(*(f"b{i:05d}" for i in range(self.files)))

    def records(self) -> list[dict]:
        return [
            *(self._record(f"f{i:05d}", self.repo) for i in range(self.files)),
            self._record("trashed", self.repo, isDeleted=True),
            self._record("waiting", self.repo, indexingStatus=ProgressStatus.NOT_STARTED.value, updatedAtTimestamp=CHANGED_AT),
            self._record("reindexed", self.repo, lastIndexTimestamp=CHANGED_AT),
            self._record("issue", self.repo, recordType="TICKET", updatedAtTimestamp=CHANGED_AT),
            *(self._record(f"n{i:05d}", self.next_repo, updatedAtTimestamp=CHANGED_AT) for i in range(self.neighbour)),
        ]

    def symbols(self) -> list[dict]:
        return [
            *(self._block(f"b{i:05d}", self.repo) for i in range(self.files)),
            *(self._block(f"m{i:05d}", self.next_repo) for i in range(self.neighbour)),
        ]

    def foreign(self) -> tuple[dict, dict]:
        """A record and a symbol of the same group id in the other organisation."""
        org = {"orgId": self.other_org}
        return self._record("foreign", self.repo, updatedAtTimestamp=CHANGED_AT, **org), self._block("foreign", self.repo, **org)


async def write(graph: IGraphDBProvider, rows: list[dict], collection: str) -> None:
    for start in range(0, len(rows), 500):
        await graph.batch_upsert_nodes(rows[start:start + 500], collection)


async def code_files(graph: IGraphDBProvider, world: World) -> None:
    listed = await graph.get_code_file_ids(world.org, world.repo)
    assert len(listed) == len(set(listed)) and set(listed) == world.code_files


async def file_paths(graph: IGraphDBProvider, world: World) -> None:
    found = await graph.get_file_paths_for_records(world.org, sorted(world.code_files), raise_on_error=True)
    assert {key: info.file_path for key, info in found.items()} == {key: f"{key.removeprefix(world.org + '-')}.py" for key in world.code_files}


async def symbol_count(graph: IGraphDBProvider, world: World) -> None:
    scope = {"orgId": world.org, "recordGroupId": world.repo}
    assert await graph.count_nodes_by_filters(BLOCKS, scope) == len(world.blocks)
    assert await graph.count_nodes_by_filters(BLOCKS, {**scope, "parserVersion": "2"}) == 0


async def symbols(graph: IGraphDBProvider, world: World) -> None:
    index = await eb._index_blocks(graph, world.org, world.repo, eb._RepoFiles(graph, world.org))
    assert set(index.rows) == world.blocks


async def changed_records(graph: IGraphDBProvider, world: World) -> None:
    found = await edge_build_trigger.records_updated_since(graph, world.org, world.repo, SINCE + edge_build_trigger.WATERMARK_MARGIN_MS)
    assert found == world.changed


async def drained(graph: IGraphDBProvider, world: World) -> None:
    waiting = {"indexingStatus": [ProgressStatus.NOT_STARTED.value]}
    assert await graph.count_nodes_by_filters(RECORDS, {"orgId": world.org, "recordGroupId": world.repo}, waiting) == 1


async def still_indexing(graph: IGraphDBProvider, world: World) -> None:
    """The drain check every code-graph answer makes: the repository has a file waiting, its neighbour (every record finished) none."""
    assert await edge_build_trigger.group_has_unfinished_records(graph, world.org, world.repo) is True
    assert await edge_build_trigger.group_has_unfinished_records(graph, world.org, world.next_repo) is False


READS: dict[str, Callable[[IGraphDBProvider, World], Awaitable[None]]] = {
    "code files": code_files, "file paths": file_paths, "symbol count": symbol_count, "symbols": symbols, "changed records": changed_records,
    "records waiting": drained, "still indexing": still_indexing,
}


async def nothing_of_a_repository_that_has_none(graph: IGraphDBProvider, world: World) -> None:
    none = f"{world.org}-none"
    assert await graph.get_code_file_ids(world.org, none) == []
    assert await graph.count_nodes_by_filters(BLOCKS, {"orgId": world.org, "recordGroupId": none}) == 0
    assert await edge_build_trigger.records_updated_since(graph, world.org, none, SINCE) == set()
    assert await edge_build_trigger.group_has_unfinished_records(graph, world.org, none) is False
