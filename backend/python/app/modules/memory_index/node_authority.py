"""``MemoryAuthority`` over Node's worker-only memory-index routes (``/internal/memory-index/...``, worker credential).

The parts registry and the conversation store are Node's (both document stores), so the projector reads them through
Node, never a store client of its own. Every answer is read fresh by Node; anything but a 200 raises
``MemoryAuthorityUnavailable`` (an outage is never "no part"). A part's text is split into passages here, and the
splitter's version is part of each item's version, so a new splitter writes every part again.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote

from app.harness.journal_node.client import INTERNAL_PREFIX
from app.harness.journal_node.http import NodeServiceClient
from app.modules.memory_index.authority import ChangeFeed, PartitionPage
from app.modules.memory_index.items import MemoryItem, PartitionKey
from app.modules.memory_index.passages import PASSAGE_VERSION, passages

if TYPE_CHECKING:
    from collections.abc import Sequence

    import httpx

OK = 200
_ITEMS_PAGE = 500
# A person's own partition: the serve gate reads the conversation's live scope; the index keeps one for filtering.
_PERSON_SCOPE = "personal"


class MemoryAuthorityUnavailable(RuntimeError):
    """Node did not answer, or answered something other than the parts it was asked for."""


class WorkerCredentialSource(Protocol):
    async def worker_credential(self) -> str: ...


def _version(node_version: str) -> str:
    return f"{node_version}.{PASSAGE_VERSION}"


def _code_point(text: str, utf16_offset: object) -> object:
    """Node measures an origin in UTF-16 code units (``text.length``), Python in code points: a character past U+FFFF
    is two of the one and one of the other. An offset inside such a pair moves to the end of the pair."""
    if not isinstance(utf16_offset, int) or isinstance(utf16_offset, bool):
        return utf16_offset  # left for MemoryItem to refuse
    units = 0
    for index, char in enumerate(text):
        if units >= utf16_offset:
            return index
        units += 2 if ord(char) > 0xFFFF else 1
    return len(text) if units >= utf16_offset else utf16_offset


def _item(partition: PartitionKey, raw: object) -> MemoryItem | None:
    if not isinstance(raw, dict):
        raise MemoryAuthorityUnavailable("Node answered a part that is not an object")
    text, said_at = raw.get("text"), raw.get("saidAt")
    if not isinstance(text, str) or not isinstance(raw.get("itemId"), str) or not isinstance(raw.get("version"), str):
        raise MemoryAuthorityUnavailable("Node answered a part without its id, version or text")
    if not text:
        return None
    origins = tuple(
        (_code_point(text, o["start"]), _code_point(text, o["end"]), o["origin"])
        for o in raw.get("origins") or () if isinstance(o, dict)
    )
    try:
        return MemoryItem(
            raw["itemId"], partition, "part", _version(raw["version"]), text, _PERSON_SCOPE, "active",
            said_at_ms=said_at, spans=passages(text), speaker=raw.get("speaker"), origins=origins,  # type: ignore[arg-type]
        )
    except (ValueError, TypeError, KeyError) as e:
        raise MemoryAuthorityUnavailable(f"Node answered a malformed part: {type(e).__name__}") from None


class NodeMemoryAuthority:
    def __init__(
        self,
        *,
        base_url: str,
        credentials: WorkerCredentialSource,
        http_client: httpx.AsyncClient | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self._credentials = credentials
        self._node = NodeServiceClient(
            base_url=base_url, timeout_s=timeout_s, http_client=http_client, service_name="node.memory_index"
        )

    async def aclose(self) -> None:
        await self._node.aclose()

    async def _call(self, method: str, path: str, *, params: dict | None = None, body: object = None) -> dict:
        try:
            bearer = await self._credentials.worker_credential()
        except Exception as exc:
            raise MemoryAuthorityUnavailable(f"no worker credential: {type(exc).__name__}") from None
        response = await self._node.send(
            method,
            f"{INTERNAL_PREFIX}/memory-index{path}",
            bearer=bearer,
            params=params,
            json=body,
            unreachable=lambda exc: MemoryAuthorityUnavailable(f"Node unreachable: {type(exc).__name__}"),
        )
        if response.status_code != OK:
            raise MemoryAuthorityUnavailable(f"Node answered {response.status_code}")
        try:
            document = json.loads(response.content)
        except ValueError:
            raise MemoryAuthorityUnavailable("Node answered something other than JSON") from None
        if not isinstance(document, dict):
            raise MemoryAuthorityUnavailable("Node answered something other than an object")
        return document

    @staticmethod
    def _org(org_id: str) -> str:
        return f"/orgs/{quote(org_id, safe='')}"

    async def read(self, org_id: str, partition: PartitionKey, item_ids: Sequence[str]) -> dict[str, MemoryItem]:
        ids = sorted(set(item_ids))
        out: dict[str, MemoryItem] = {}
        for start in range(0, len(ids), _ITEMS_PAGE):
            page = ids[start:start + _ITEMS_PAGE]
            body = await self._call("POST", f"{self._org(org_id)}/items",
                                    body={"partitionKey": str(partition), "itemIds": page})
            asked = set(page)
            for raw in body.get("items") or ():
                item = _item(partition, raw)
                if item is not None and item.item_id in asked:
                    out[item.item_id] = item
        return out

    async def changes_since(self, org_id: str, partition: PartitionKey, after_seq: int) -> ChangeFeed | None:
        body = await self._call("GET", f"{self._org(org_id)}/changes",
                                params={"partitionKey": str(partition), "after": after_seq})
        feed = body.get("feed")
        if feed is None:
            return None
        if not isinstance(feed, dict) or type(feed.get("seq")) is not int or not isinstance(feed.get("itemIds"), list):
            raise MemoryAuthorityUnavailable("Node answered a malformed feed")
        return ChangeFeed(feed["seq"], tuple(str(i) for i in feed["itemIds"]))

    async def list_partition(self, org_id: str, partition: PartitionKey, cursor: str | None, limit: int) -> PartitionPage:
        params: dict[str, str | int] = {"partitionKey": str(partition), "limit": max(1, min(limit, _ITEMS_PAGE))}
        if cursor:
            params["cursor"] = cursor
        body = await self._call("GET", f"{self._org(org_id)}/listing", params=params)
        versions, seq = body.get("versions"), body.get("seq")
        if type(seq) is not int or not isinstance(versions, dict):
            raise MemoryAuthorityUnavailable("Node answered a malformed listing")
        return PartitionPage(seq, {str(k): _version(str(v)) for k, v in versions.items()}, body.get("nextCursor") or None)

    async def partitions(self, org_id: str) -> list[PartitionKey]:
        body = await self._call("GET", f"{self._org(org_id)}/partitions")
        return [PartitionKey.parse(k) for k in body.get("partitionKeys") or ()]

    async def existing(self, org_id: str, partitions: Sequence[PartitionKey]) -> set[PartitionKey]:
        keys = [str(p) for p in partitions]
        alive: set[PartitionKey] = set()
        for start in range(0, len(keys), _ITEMS_PAGE):
            body = await self._call("POST", f"{self._org(org_id)}/owners",
                                    body={"partitionKeys": keys[start:start + _ITEMS_PAGE]})
            alive |= {PartitionKey.parse(k) for k in body.get("partitionKeys") or ()}
        return alive

    async def orgs(self) -> list[str]:
        body = await self._call("GET", "/orgs")
        return [str(o) for o in body.get("orgIds") or ()]

    async def deleted_orgs(self) -> list[str]:
        """The orgs whose own record says deleted. Their entries are deleted by this list, so an answer that is not whole raises."""
        ids = (await self._call("GET", "/deleted-orgs")).get("orgIds")
        if not isinstance(ids, list) or not all(isinstance(o, str) and o for o in ids):
            raise MemoryAuthorityUnavailable("Node answered a malformed list of deleted orgs")
        return ids
