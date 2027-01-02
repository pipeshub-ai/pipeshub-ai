"""`LineageTracker` — auto-captures `DERIVED_FROM` edges over the existing
`nodeRelations` edge collection. There is deliberately NO public method
that takes lineage asserted by a caller-supplied arbitrary pair without
version numbers pinned by the harness itself — see module docstring in the
plan: lineage is an observable fact of "this code run produced these
files", captured by `sandbox_bridge.py`'s POST_TOOL_USE hook, never an LLM
tool.

Backend-agnostic by construction: only `batch_create_edges`/
`get_edges_from_node`/`get_edges_to_node` (generic `IGraphDBProvider`
methods) are used, so this works unchanged against ArangoDB and Neo4j — see
`config/constants/neo4j.py`'s `EDGE_COLLECTION_TO_RELATIONSHIP` mapping for
`nodeRelations` -> `NODE_RELATION`, with `DERIVED_FROM` carried as the
`relationshipType` property exactly like every other `RecordRelations`
value already is.

Provenance (P3.5) is per output version: run, task, workspace version,
command, inputs and the source records the content came from. It lives on
the artifact document as a JSON string (`artifacts.provenance`, Neo4j-safe
like `versions`) because a version may have no source at all and still be
known, which an edge cannot say.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any, cast

from pydantic import ValidationError

from app.config.constants.arangodb import CollectionNames, RecordRelations
from app.core.org_context import org_of
from app.services.graph_db.common.record_visibility import is_live_record
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from harness_core.artifacts.types import MAX_PROVENANCE_SOURCES, union_sources

from .access import looking_up
from .models import ArtifactLineage, ArtifactProvenance

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence

    from .models import Actor

logger = logging.getLogger(__name__)

__all__ = ["LineageTracker", "copied", "every_source", "owner_sources", "parse_provenance", "stored_provenance"]

_RECORDS = CollectionNames.RECORDS.value
_ARTIFACTS = CollectionNames.ARTIFACTS.value
_RELATIONS = CollectionNames.NODE_RELATIONS.value
# Bounds the document reads one `sources_of` call keeps in flight.
_SOURCES_CONCURRENCY = 8
_READ_AGAIN_S = 0.2


def _endpoint(edge: dict, side: str) -> str:
    """The key at one end of an edge: Neo4j returns `from_id`/`to_id`, while
    ArangoDB returns raw `_from`/`_to` handles (`records/<key>`)."""
    key = edge.get(f"{side}_id")
    if key:
        return str(key)
    return str(edge.get(f"_{side}") or "").split("/", 1)[-1]


async def _read[T](read: Callable[[], Awaitable[T]]) -> T:
    """`read`, once more after a failure: what a file was made from is stored once, so a lost read would stay lost."""
    try:
        return await read()
    except Exception:
        logger.info("artifacts.provenance_read_again", exc_info=True)
        await asyncio.sleep(_READ_AGAIN_S)
        return await read()


class LineageTracker:
    def __init__(self, graph_provider: Any) -> None:
        self._graph_provider = graph_provider

    async def record_derivation(
        self, *, output_artifact_id: str, output_version: int,
        code_artifact_id: str | None = None, code_version: int | None = None,
        provenance: ArtifactProvenance | None = None,
    ) -> None:
        """Record how `output_version` of `output_artifact_id` was made: the
        code artifact that produced it (an edge, below) and/or its
        provenance (`_record_provenance`)."""
        if provenance is not None:
            await self._record_provenance(output_artifact_id, output_version, provenance)
        if code_artifact_id is not None:
            await self._record_code_edge(
                output_artifact_id=output_artifact_id, code_artifact_id=code_artifact_id,
                code_version=code_version or 1, output_version=output_version,
            )

    async def _record_code_edge(
        self, *, output_artifact_id: str, code_artifact_id: str, code_version: int, output_version: int,
    ) -> None:
        """Write ``output --DERIVED_FROM(sourceVersion, derivedVersion)--> code``.

        Idempotent per (output, code) pair is NOT enforced here — every
        run_code execution against the same code artifact creates a new
        edge carrying that run's specific versions, so the full history of
        "which code version produced which output version" is preserved
        rather than collapsed to a single edge. `get_lineage_for_output`
        returns the MOST RECENT one.
        """
        now = get_epoch_timestamp_in_ms()
        edge = {
            "from_id": output_artifact_id,
            "from_collection": _RECORDS,
            "to_id": code_artifact_id,
            "to_collection": _RECORDS,
            "relationshipType": RecordRelations.DERIVED_FROM.value,
            "sourceVersion": code_version,
            "derivedVersion": output_version,
            "createdAtTimestamp": now,
            "updatedAtTimestamp": now,
        }
        ok = await self._graph_provider.batch_create_edges([edge], _RELATIONS)
        if not ok:
            logger.warning(
                "Failed to record DERIVED_FROM edge: output=%s code=%s (code_v=%d, output_v=%d)",
                output_artifact_id, code_artifact_id, code_version, output_version,
            )
            return
        logger.info(
            "Recorded lineage: output=%s (v%d) DERIVED_FROM code=%s (v%d)",
            output_artifact_id, output_version, code_artifact_id, code_version,
        )

    async def _record_provenance(self, artifact_id: str, version: int, provenance: ArtifactProvenance) -> None:
        """Store `provenance` for `version`, merged with what is already there:
        the union of sources, and unknown wins; what is named stays named.
        Read-modify-write: a lost concurrent update leaves that version without
        an entry, which reads as unknown (hidden from everyone but its owner)."""
        # A failed read raises: taken for an empty field, it would write over what every other version was made from.
        with looking_up():
            doc: dict[str, object] = await _read(
                lambda: self._graph_provider.get_document(artifact_id, _ARTIFACTS, raise_on_error=True),
            ) or {}
        entries = {entry.version: entry for entry in parse_provenance(artifact_id, doc.get("provenance"))}
        sources = _bounded(provenance.source_record_ids)
        earlier = entries.get(version)
        if earlier is not None:
            merged = union_sources(_frozen(earlier.source_record_ids), _frozen(sources))
            sources = sorted(merged) if merged is not None else None
        agent_made = doc.get("serviceAgentRun") is True
        named: set[str] = set(owner_sources(earlier, agent_made=agent_made)) if earlier is not None else set()
        if not provenance.read_as_agent:
            named |= owner_sources(provenance, agent_made=False)
        given, all_read = await self._given_sources(artifact_id, org_of(doc) or "", provenance)
        named |= given
        if not all_read:
            # What a file it took in was made from is not known: not known here, and its owner needs all that is named.
            named |= set(sources or ())
            sources = None
        entry = provenance.model_copy(update={
            "version": version,
            "source_record_ids": sources,
            "named_record_ids": None,
            "made_for_another": provenance.made_for_another or (earlier is not None and earlier.made_for_another),
            "recorded_at": provenance.recorded_at or get_epoch_timestamp_in_ms(),
        })
        if len(named) > MAX_PROVENANCE_SOURCES:
            logger.warning(
                "artifacts.provenance_named_cut artifactId=%s version=%d named=%d kept=%d",
                artifact_id, version, len(named), MAX_PROVENANCE_SOURCES,
            )
        if named != owner_sources(entry, agent_made=agent_made):
            # What was named before and what the run read itself first, then what the chat's earlier answers used.
            # shortcut: past the bound losing one of the rest is not noticed; keep the list outside the document if
            # runs that read this much become common.
            first = dict.fromkeys([
                *(sorted(owner_sources(earlier, agent_made=agent_made)) if earlier is not None else ()),
                *(provenance.named_record_ids or ()), *provenance.opened_record_ids, *sorted(named),
            ])
            kept = [rid for rid in first if rid in named][:MAX_PROVENANCE_SOURCES]
            entry = entry.model_copy(update={"named_record_ids": sorted(kept)})
        entries[version] = entry
        payload = stored_provenance(e for _, e in sorted(entries.items()))
        await self._graph_provider.update_node(artifact_id, _ARTIFACTS, {"provenance": payload})
        logger.info(
            "artifacts.provenance_recorded artifactId=%s version=%d sources=%s",
            artifact_id, version, "unknown" if sources is None else len(sources),
        )

    async def _given_sources(
        self, artifact_id: str, org_id: str, provenance: ArtifactProvenance,
    ) -> tuple[frozenset[str], bool]:
        """What reached the run without it reading a record: the sources of the artifact versions it took in, over
        every step they were made in, and those of the chat's earlier answers. Of these only the ones the artifact's
        owner can open now, or that are published to them: any other is no access they had to lose, unless they could
        open it when the run started (`opened_record_ids`) and the record is still there. Of what a service agent's run
        took in, only those, which the owner brought to the chat, and what the owner of each artifact had to be able to
        open. With it, whether every version it took in was found and says what it was made from."""
        as_agent = provenance.read_as_agent
        could_open = frozenset(provenance.opened_record_ids)
        given = {*could_open, *(() if as_agent else provenance.given_record_ids)}
        pins = {(pin.artifact_id, pin.version) for pin in provenance.input_artifacts}
        all_read = not pins
        try:
            entries = await _read(lambda: self._entries_of(org_id, pins))
            for entry, agent_made in entries.values():
                given |= owner_sources(entry, agent_made=agent_made) if as_agent else every_source(entry)
            all_read = all(pin in entries and entries[pin][0].source_record_ids is not None for pin in pins)
            if not given:
                return frozenset(), all_read
            edges = await _read(lambda: self._graph_provider.get_edges_to_node(
                f"{_RECORDS}/{artifact_id}", CollectionNames.PERMISSION.value, raise_on_error=True,
            ))
            owner = next((_endpoint(e, "from") for e in edges if e.get("role") == "OWNER"), None)
            if owner is None:
                return frozenset(given), all_read
            check = await _read(lambda: self._graph_provider.check_access(owner, org_id, node_ids=sorted(given)))
            opened = frozenset(check.node_ids) & given
            closed = given - opened
            opened |= await _read(lambda: self._published_to(owner, org_id, closed))
            unread = could_open - opened
            return opened | await _read(lambda: self._live_records(org_id, unread)), all_read
        except Exception:
            # The rest of the entry is still written: without it the version would say nothing of what it read.
            logger.warning("artifacts.provenance_given_unchecked artifactId=%s", artifact_id, exc_info=True)
            return frozenset(given), all_read

    async def _published_to(self, owner: str, org_id: str, ids: frozenset[str] | set[str]) -> frozenset[str]:
        """Those of `ids` published to the user whose graph key is `owner`. I/O errors propagate."""
        if not ids:
            return frozenset()
        user: dict[str, object] = await self._graph_provider.get_document(
            owner, CollectionNames.USERS.value, raise_on_error=True,
        ) or {}
        user_id = user.get("userId")
        if not isinstance(user_id, str) or not user_id:
            return frozenset()
        from app.services.record_content.authorizer import TieredRecordAuthorizer

        from .models import Actor

        actor = Actor(org_id=org_id, user_id=user_id)
        return frozenset(await TieredRecordAuthorizer(self._graph_provider).published_sources(actor, ids))

    async def _live_records(self, org_id: str, ids: frozenset[str]) -> frozenset[str]:
        """Those of `ids` that are records of the org and not deleted. I/O errors propagate."""
        if not ids:
            return ids
        docs = await self._graph_provider.get_nodes_by_field_in(_RECORDS, "id", sorted(ids), raise_on_error=True)
        return ids & {
            str(doc.get("_key") or doc.get("id") or "") for doc in docs if org_of(doc) == org_id and is_live_record(doc)
        }

    async def _entries_of(
        self, org_id: str, pins: set[tuple[str, int]],
    ) -> dict[tuple[str, int], tuple[ArtifactProvenance, bool]]:
        """The entries of the artifact versions `pins` names in this org, each with whether a service agent made it. A
        version without one is left out."""
        if not pins:
            return {}
        docs = await self._graph_provider.get_nodes_by_field_in(
            _ARTIFACTS, "id", sorted({aid for aid, _ in pins}), raise_on_error=True,
        )
        found: dict[tuple[str, int], tuple[ArtifactProvenance, bool]] = {}
        for doc in docs:
            aid = str(doc.get("_key") or doc.get("id") or "")
            if org_of(doc) == org_id:
                found |= {
                    (aid, entry.version): (entry, doc.get("serviceAgentRun") is True)
                    for entry in parse_provenance(aid, doc.get("provenance")) if (aid, entry.version) in pins
                }
        return found

    async def opened_sources(self, actor: Actor, pins: Iterable[tuple[str, int]]) -> frozenset[str]:
        """The records the artifact versions `pins` names were made from that `actor` can open now, or that are
        published to them: what is made from the file closes with either. I/O errors propagate."""
        entries = await self._entries_of(actor.org_id, set(pins))
        sources = sorted({rid for entry, _ in entries.values() for rid in every_source(entry)})
        if not sources:
            return frozenset()
        from app.services.record_content.authorizer import TieredRecordAuthorizer

        authorizer = TieredRecordAuthorizer(self._graph_provider)
        opened = await authorizer.openable_sources(actor, sources)
        return frozenset(opened | await authorizer.published_sources(actor, set(sources) - opened))

    async def provenance_of(self, artifact_id: str) -> list[ArtifactProvenance]:
        # A failed read raises: an empty provenance would let a copy lose what a record redaction finds it by.
        doc: dict[str, object] = await self._graph_provider.get_document(
            artifact_id, _ARTIFACTS, raise_on_error=True,
        ) or {}
        return parse_provenance(artifact_id, doc.get("provenance"))

    async def sources_of(
        self, org_id: str, artifact_ids: Sequence[str],
    ) -> dict[str, frozenset[str] | None]:
        """Source records over every version of each artifact; `None` when the
        artifact is missing, deleted, of another org, or any version 1..current
        lacks a known entry. I/O errors propagate so callers fail closed."""
        gate = asyncio.Semaphore(_SOURCES_CONCURRENCY)

        async def one(artifact_id: str) -> frozenset[str] | None:
            async with gate:
                record = await self._graph_provider.get_document(artifact_id, _RECORDS, raise_on_error=True)
                if not record or org_of(record) != org_id or record.get("isDeleted"):
                    return None
                doc: dict[str, object] = await self._graph_provider.get_document(
                    artifact_id, _ARTIFACTS, raise_on_error=True,
                ) or {}
            entries = {e.version: e for e in parse_provenance(artifact_id, doc.get("provenance"))}
            current = int(record.get("version") or 1)
            per_version = [entries.get(v) for v in range(1, current + 1)]
            if any(entry is None for entry in per_version):
                return None
            return union_sources(*(_frozen(e.source_record_ids) for e in per_version if e is not None))

        wanted = list(dict.fromkeys(artifact_ids))
        with looking_up():
            answers = await asyncio.gather(*(one(aid) for aid in wanted))
        return dict(zip(wanted, answers, strict=True))

    async def get_lineage_for_output(self, output_artifact_id: str) -> ArtifactLineage | None:
        """The code artifact (+ versions) that produced `output_artifact_id`,
        most-recently-recorded edge wins when a code artifact was re-run
        more than once against the same output."""
        edges = await self._graph_provider.get_edges_from_node(f"{_RECORDS}/{output_artifact_id}", _RELATIONS)
        derived = [e for e in edges if e.get("relationshipType") == RecordRelations.DERIVED_FROM.value]
        if not derived:
            return None
        latest = max(derived, key=lambda e: e.get("createdAtTimestamp") or 0)
        return ArtifactLineage(
            output_artifact_id=output_artifact_id,
            code_artifact_id=_endpoint(latest, "to"),
            code_version=int(latest.get("sourceVersion") or 1),
            output_version=int(latest.get("derivedVersion") or 1),
        )

    async def get_outputs_for_code(self, code_artifact_id: str) -> list[ArtifactLineage]:
        """Every output ever derived from any version of `code_artifact_id`
        — lets a follow-up turn answer "what did this code produce?"."""
        edges = await self._graph_provider.get_edges_to_node(f"{_RECORDS}/{code_artifact_id}", _RELATIONS)
        derived = [e for e in edges if e.get("relationshipType") == RecordRelations.DERIVED_FROM.value]
        return [
            ArtifactLineage(
                output_artifact_id=_endpoint(e, "from"),
                code_artifact_id=code_artifact_id,
                code_version=int(e.get("sourceVersion") or 1),
                output_version=int(e.get("derivedVersion") or 1),
            )
            for e in derived
        ]


def every_source(entry: ArtifactProvenance) -> frozenset[str]:
    """Every record the version is known to have been made from."""
    return frozenset(entry.source_record_ids or ()) | frozenset(entry.named_record_ids or ())


def owner_sources(entry: ArtifactProvenance, *, agent_made: bool) -> frozenset[str]:
    """The records the version's owner must be able to open to be given it. `agent_made`: the artifact's own mark that
    a service agent wrote it, which stands for an entry from before what the owner needs was kept apart."""
    if entry.named_record_ids is not None:
        return frozenset(entry.named_record_ids)
    return frozenset() if agent_made else frozenset(entry.source_record_ids or ())


def copied(entry: ArtifactProvenance, *, version: int, owned: bool, agent_made: bool) -> ArtifactProvenance:
    """The entry for `version` of a copy. A copy made by someone who doesn't own the original (`owned` False) asks of
    them, now its owner, what the original did: they were given it for being able to open every source."""
    named = owner_sources(entry, agent_made=agent_made) if owned else every_source(entry)
    return entry.model_copy(update={
        "version": version, "named_record_ids": sorted(named),
        "made_for_another": entry.made_for_another or not owned,
    })


def stored_provenance(entries: Iterable[ArtifactProvenance]) -> str:
    """The `provenance` field of an artifact; `parse_provenance` reads it."""
    return json.dumps([_stored(entry) for entry in entries], separators=(",", ":"))


def _stored(entry: ArtifactProvenance) -> dict[str, Any]:
    wire = entry.model_dump(mode="json", by_alias=True)
    if entry.named_record_ids is None:
        _ = wire.pop("namedRecordIds", None)
    if not entry.made_for_another:
        _ = wire.pop("madeForAnother", None)
    return wire


def parse_provenance(artifact_id: str, raw: object) -> list[ArtifactProvenance]:
    """The stored entries; a malformed field reads as no entries (unknown, so hidden)."""
    if not raw:
        return []
    try:
        items: object = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(items, list):
            raise TypeError("provenance is not a list")
        return [ArtifactProvenance.model_validate(item) for item in cast("list[object]", items)]
    except (TypeError, ValueError, ValidationError):
        logger.warning("artifacts.provenance_unreadable artifactId=%s", artifact_id)
        return []


def _frozen(ids: list[str] | None) -> frozenset[str] | None:
    return frozenset(ids) if ids is not None else None


def _bounded(ids: list[str] | None) -> list[str] | None:
    if ids is None or len(set(ids)) > MAX_PROVENANCE_SOURCES:
        return None
    return sorted(set(ids))
