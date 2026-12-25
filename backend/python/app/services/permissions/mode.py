"""`AclFilterMode`: which permission filter a search uses. Legacy is the default and the only one that reads
the serving path today; `shadow` and `scopes` are for the shadow comparator and the pre-filter."""

from __future__ import annotations

import logging
import os
from enum import Enum
from typing import TYPE_CHECKING

from app import platform_events

from .errors import ViewerScopesUnavailable

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .scopes import ViewerScopes
    from .service import ViewerScopeService

ENV_ACL_FILTER_MODE = "ACL_FILTER_MODE"
#: Scope fields are written, back-filled and kept by the sweep on every install: without them a large connector that is not exact
#: has no tier that counts for a broad asker. A constant, not a setting: the filter mode (legacy by default) decides whether a search reads them.
SCOPE_FIELDS_ON = True
_logger = logging.getLogger(__name__)


class AclFilterMode(str, Enum):
    LEGACY = "legacy"  # graph check only: container filter plus post-check
    SHADOW = "shadow"  # legacy answers, except for a connector an admin switched to `scopes`; ViewerScopes are compared on the side
    SCOPES = "scopes"  # ViewerScopes pre-filter, post-check still authoritative

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AclFilterMode:
        """Unset, `off` or anything unrecognised is legacy: a typo never turns a new filter on."""
        raw = (env if env is not None else os.environ).get(ENV_ACL_FILTER_MODE, "").strip().lower()
        if raw in ("", "off", "legacy"):
            return cls.LEGACY
        try:
            return cls(raw)
        except ValueError:
            _logger.warning("%s=%r is not a mode; using legacy", ENV_ACL_FILTER_MODE, raw)
            return cls.LEGACY


async def scopes_or_legacy(
    mode: AclFilterMode, service: ViewerScopeService, org_id: str, user_key: str
) -> ViewerScopes | None:
    """The viewer's scopes, or None when the caller must use the legacy path: legacy mode (the service is not
    touched) or `ViewerScopesUnavailable` (counted). Never an empty or a wide scope in place of a failure."""
    if mode is AclFilterMode.LEGACY:
        return None
    try:
        return await service.scopes(org_id, user_key)
    except ViewerScopesUnavailable as exc:
        platform_events.emit("permission.viewer_scopes.unavailable", reason=exc.reason.split(":", 1)[0])
        return None


def scope_fields_enabled() -> bool:
    """Whether writers stamp scope fields on vector points and record index documents (`SCOPE_FIELDS_ON`). Independent of the filter mode:
    the fields are written and back-filled before any mode other than legacy is switched on."""
    return SCOPE_FIELDS_ON


def graph_serves_scope_fields(graph_provider: object) -> bool:
    """Whether this graph store can compute scope fields: it has a permission stamp graph to write them from (Neo4j and ArangoDB; PostgreSQL's
    is for reads only, `IGraphDBProvider.serves`). Where it cannot, writers write the stale marker without trying, and no sweep starts: with
    the filter mode legacy, nothing reads the fields there."""
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    method = getattr(type(graph_provider), "permission_stamp_graph", None)
    if not isinstance(graph_provider, IGraphDBProvider) or method is None:
        return True      # a wrapper or a test double: the call itself says
    return method is not IGraphDBProvider.permission_stamp_graph and graph_provider.serves("permission_stamp_graph")
