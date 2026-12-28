"""Zendesk ticket custom fields proposed for shared names: INACTIVE, carried for review only.

Nothing reads this table to store, key or answer anything (``ProposedMapping``); the conformance suite checks that the
adapter's output is the same with and without it. A mapping becomes active only through the registry once the shared
vocabulary is signed, and then as catalog data applied at plan time, with no re-sync.

It is empty on purpose. Every Zendesk custom field is the account's own: its id and title are chosen per account, so
no field id can be named here for every install. The fields a shared name could take (a region, a product, a plan
tier) are matched per account at plan time, from the field's title and options, once that matcher exists. The ticket
facts that do have a shared meaning (status, priority, type, requester, submitter) are already stored as the ticket's
own fields and roles, not as custom fields.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.connectors.core.attributes.source import ProposedMapping

PROPOSED_MAPPINGS: tuple[ProposedMapping, ...] = ()
