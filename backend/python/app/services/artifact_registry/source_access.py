"""Which versions of an artifact a reader may be given now, by the records they were made from.

A version is given only while its reader can open every record its run is known to have read. Its
owner is no exception: a file repeats what its sources said, so it opens and closes with them, as the
answer it came with does. A record published to its owner counts for it while the publication holds, since
the owner's own run read it; for anyone else, and for a copy of another person's file, only a record they
can open counts. A deleted source is one nobody can open; access given back opens the
version again. Each version is judged by its own sources (`ArtifactProvenance`).

A version no known source was recorded for is not withheld here. That covers a file made from no
record at all and one written before sources were recorded, which its owner keeps; anyone else is
held to complete provenance by `viewer_access`.

One batch per call: the artifacts' documents (when the caller has none) and one access check for
every source of every version. I/O errors propagate, so a caller that gets no answer fails closed.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.models.entities import LifecycleStatus

from .access import AccessPolicy
from .lineage import every_source, owner_sources, parse_provenance

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .models import Actor

__all__ = ["newest_open", "withheld_versions"]


def newest_open(versions: Iterable[int], withheld: frozenset[int]) -> int | None:
    """The newest of `versions` that is not withheld; None when every one is."""
    return max((v for v in versions if v not in withheld), default=None)


async def withheld_versions(
    graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
    actor: Actor,
    artifacts: Iterable[str | Mapping[str, Any]],
) -> dict[str, frozenset[int]]:
    """Per artifact, the versions `actor` may not be given; an artifact with none has no entry.

    `artifacts` are artifact ids, or `artifacts` documents the caller already read. It says nothing
    of who may open the artifact at all: callers check that as before."""
    docs: dict[str, Mapping[str, Any]] = {}
    unread: list[str] = []
    for item in artifacts:
        if isinstance(item, Mapping):
            docs[str(item.get("_key") or item.get("id") or "")] = item
        elif item:
            unread.append(item)
    if unread:
        found = await graph_provider.get_nodes_by_field_in(
            CollectionNames.ARTIFACTS.value, "id", list(dict.fromkeys(unread)), raise_on_error=True,
        )
        for doc in found:
            docs[str(doc.get("_key") or doc.get("id") or "")] = doc

    # (artifact, version) -> what its owner, and anyone else, must be able to open.
    needs: dict[tuple[str, int], tuple[frozenset[str], frozenset[str]]] = {}
    from_another: set[tuple[str, int]] = set()
    for artifact_id, doc in docs.items():
        if doc.get("lifecycleStatus") == LifecycleStatus.SOURCE_REMOVED.value:
            # Its content went with the deleted record: what is left only says so, and its owner is told.
            continue
        agent_made = doc.get("serviceAgentRun") is True
        for entry in parse_provenance(artifact_id, doc.get("provenance")):
            everything = every_source(entry)
            if everything:
                needs[artifact_id, entry.version] = (owner_sources(entry, agent_made=agent_made), everything)
                if entry.made_for_another:
                    from_another.add((artifact_id, entry.version))
    if not needs:
        return {}

    from app.services.record_content.authorizer import TieredRecordAuthorizer

    named = sorted({rid for _, everything in needs.values() for rid in everything})
    authorizer = TieredRecordAuthorizer(graph_provider)
    opened = await authorizer.openable_sources(actor, named)

    closed = {key: owner_needs for key, (owner_needs, everything) in needs.items() if not everything <= opened}
    if not closed:
        return {}
    owned = await AccessPolicy(graph_provider).owned_by(actor, sorted({aid for aid, _ in closed}))
    missing = {
        rid for key, owner_needs in closed.items() if key[0] in owned and key not in from_another
        for rid in owner_needs - opened
    }
    published = await authorizer.published_sources(actor, missing) if missing else set()

    withheld: dict[str, set[int]] = {}
    for key, owner_needs in closed.items():
        artifact_id, version = key
        theirs = opened if key in from_another else opened | published
        if artifact_id not in owned or not owner_needs <= theirs:
            withheld.setdefault(artifact_id, set()).add(version)
    return {artifact_id: frozenset(versions) for artifact_id, versions in withheld.items()}
