"""GitHub issue attributes proposed for shared names: INACTIVE, carried for review only.

Nothing reads this table to store, key or answer anything (``ProposedMapping``); the conformance suite checks that the
adapter's output is the same with and without it. A mapping becomes active only through the registry once the shared
vocabulary is signed, and then as catalog data applied at plan time, with no re-sync.

It is empty on purpose. Each repository's labels are one attribute keyed by that repository's id, so no field id can be
named here for every install. An issue's label names are already stored as the ticket's own ``labels`` field, which
is the shared meaning a label carries.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.connectors.core.attributes.source import ProposedMapping

PROPOSED_MAPPINGS: tuple[ProposedMapping, ...] = ()
