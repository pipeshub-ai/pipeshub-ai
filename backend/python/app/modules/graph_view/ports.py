"""What the graph view needs from a source of nodes and edges."""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.agents.actions.code_graph.ops import RecordAccess

    from .models import Candidates, ExpandQuery, PathRequest, ResolveRequest


class GraphSource(Protocol):
    #: The OAuth scope a token needs to read this source; checked per request, by the route.
    scope: str

    async def expand(self, q: ExpandQuery, access: RecordAccess) -> Candidates:
        """One hop from ``q.anchors`` (ids the policy admitted), reading only what ``access`` allows."""
        ...

    async def resolve(
        self, req: ResolveRequest, connector_id: str, group_id: str, access: RecordAccess,
    ) -> str | None:
        """The node id of the symbol, or of a file's first symbol, ``req`` names; the policy still judges it."""
        ...

    async def path(self, req: PathRequest, access: RecordAccess) -> tuple[Candidates | None, bool, bool]:
        """The hops from ``req.fromId`` to ``req.toId`` (or back: the first flag), or ``None`` when none was found;
        the second flag says the search stopped at a limit, so ``None`` does not prove there is none."""
        ...
