"""Which versions of an artifact a reader may be given now, by the records they were made from. The one decision:
every route, list, search, link, share and tool that shows an artifact, or its name, asks it.

A version is given only while its reader can open every record its run is known to have read. Its
owner is no exception: a file repeats what its sources said, so it opens and closes with them, as the
answer it came with does. A record published to its owner counts for it while the publication holds, since
the owner's own run read it; for anyone else, and for a copy of another person's file, only a record they
can open counts. A deleted source is one nobody can open; access given back opens the
version again. Each version is judged by its own sources (`ArtifactProvenance`).

What a version was made from may not be known: it was written before sources were recorded, or its run
saw something no record names. Such a version is its owner's alone. One known to be made from no record
is open to everyone who holds the artifact.

One batch per call: the artifacts' documents (when the caller has none), one access check for
every source of every version, and whose each artifact is. I/O errors propagate, so a caller that gets no
answer fails closed.
"""

from __future__ import annotations

from collections.abc import Container, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.models.entities import ArtifactType, LifecycleStatus
from app.utils.image_utils import get_extension_from_mimetype

from .access import AccessPolicy
from .lineage import every_source, owner_sources, parse_provenance

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from .models import Actor, ArtifactProvenance

__all__ = ["AllBut", "neutral_name", "newest_open", "shown_names", "withheld_versions"]


@dataclass(frozen=True)
class AllBut(Container[int]):
    """Every version but the `opened` ones, those included that nothing is recorded of: a version written since the
    artifact was read is closed too. `known`: the versions all of whose sources are."""

    opened: frozenset[int]
    known: frozenset[int]

    def __contains__(self, version: object) -> bool:
        return version not in self.opened


def newest_open(versions: Iterable[int], withheld: Container[int]) -> int | None:
    """The newest of `versions` that is not withheld; None when every one is."""
    return max((v for v in versions if v not in withheld), default=None)


def neutral_name(mime_type: str | None = None) -> str:
    """What a file is called for someone who may not be given its first version: the name was written with that one and
    no later version keeps its own. `mime_type`, that of the version they are given, keeps the file's ending."""
    extension = get_extension_from_mimetype(mime_type)
    return f"Untitled file.{extension}" if extension else "Untitled file"


async def shown_names(
    graph_provider: Any, actor: Actor, names: Mapping[str, str],  # noqa: ANN401 - IGraphDBProvider
) -> dict[str, str]:
    """`names` of records by id, an artifact's the neutral one where its first version is withheld from `actor`."""
    if not names:
        return {}
    docs = await graph_provider.get_nodes_by_field_in(
        CollectionNames.ARTIFACTS.value, "id", sorted(names), raise_on_error=True,
    )
    withheld = await withheld_versions(graph_provider, actor, docs) if docs else {}
    return {**names, **{aid: neutral_name() for aid, closed in withheld.items() if aid in names and 1 in closed}}


async def withheld_versions(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    actor: Actor,
    artifacts: Iterable[str | Mapping[str, Any]],
    *,
    owned: Collection[str] | None = None,
    beside: Collection[str] = (),
) -> dict[str, Container[int]]:
    """Per artifact, the versions `actor` may not be given: for its owner the closed ones (no entry when there are
    none), for anyone else all but the open ones (`AllBut`).

    `artifacts` are artifact ids, or `artifacts` documents the caller already read; `owned` those of them `actor` holds
    the OWNER edge on, when the caller has read that. `beside`: ids that are asked about with the sources and change no
    answer, so that the same reads are made where nothing has a source. It says nothing of who may open the artifact at
    all: callers check that as before."""
    docs: dict[str, Mapping[str, Any]] = {}
    unread: list[str] = []
    for item in artifacts:
        if isinstance(item, Mapping):
            docs[str(item.get("_key") or item.get("id") or "")] = item
        elif item:
            unread.append(item)
    if unread:
        # One that is not found keeps its empty document: nothing says what it was made from.
        docs.update(dict.fromkeys(unread, {}))
        found = await graph_provider.get_nodes_by_field_in(
            CollectionNames.ARTIFACTS.value, "id", list(dict.fromkeys(unread)), raise_on_error=True,
        )
        for doc in found:
            docs[str(doc.get("_key") or doc.get("id") or "")] = doc
    if not docs:
        return {}

    # The content of a tombstone went with the deleted record: what is left only says so, and its owner is told. A report's
    # owner is not: that it is gone would tell them of a record they can no longer open that it was deleted. The same is
    # read for it as for one that is closed, so that the time it takes doesn't tell either.
    tombstones = {
        artifact_id for artifact_id, doc in docs.items() if doc.get("lifecycleStatus") == LifecycleStatus.SOURCE_REMOVED.value
    }
    reports = {
        artifact_id for artifact_id, doc in docs.items() if doc.get("artifactType") == ArtifactType.DASHBOARD_SNAPSHOT.value
    }
    entries = {
        artifact_id: parse_provenance(artifact_id, doc.get("provenance"))
        for artifact_id, doc in docs.items() if artifact_id not in tombstones - reports
    }

    from app.services.record_content.authorizer import TieredRecordAuthorizer

    authorizer = TieredRecordAuthorizer(graph_provider)
    named = sorted({*beside, *(rid for made in entries.values() for entry in made for rid in every_source(entry))})
    opened = await authorizer.openable_sources(actor, named) if named else set()
    mine = await AccessPolicy(graph_provider).owned_by(actor, sorted(docs)) if owned is None else owned

    # (artifact, version) -> what its owner must be able to open, where a source of it is closed to them.
    closed = {
        (artifact_id, entry.version): (
            owner_sources(entry, agent_made=docs[artifact_id].get("serviceAgentRun") is True), entry.made_for_another,
        )
        for artifact_id, made in entries.items() if artifact_id in mine
        for entry in made if not every_source(entry) <= opened
    }
    missing = {rid for needs, from_another in closed.values() if not from_another for rid in needs - opened}
    published = await authorizer.published_sources(actor, missing) if missing else set()

    withheld: dict[str, Container[int]] = {
        artifact_id: AllBut(
            opened=frozenset(e.version for e in _known(entries.get(artifact_id)) if every_source(e) <= opened),
            known=frozenset(e.version for e in _known(entries.get(artifact_id))),
        )
        for artifact_id in docs if artifact_id not in mine
    }
    of_owner: dict[str, set[int]] = {}
    for (artifact_id, version), (needs, from_another) in closed.items():
        if not needs <= (opened if from_another else opened | published):
            of_owner.setdefault(artifact_id, set()).add(version)
    withheld.update((artifact_id, frozenset(versions)) for artifact_id, versions in of_owner.items())
    # A report has one version, so it is known which is withheld: whoever reads this can't tell it from one that is closed.
    withheld.update((artifact_id, AllBut(opened=frozenset(), known=frozenset({1}))) for artifact_id in tombstones & reports)
    return withheld


def _known(entries: list[ArtifactProvenance] | None) -> list[ArtifactProvenance]:
    """Those of `entries` that name everything their version was made from."""
    return [entry for entry in entries or () if entry.source_record_ids is not None]
