"""The one way a connector lists the records it has stored: by keyset, a page at a time."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.models.entities import Record


async def iter_record_pages(
    get_records_by_status: Callable[..., Awaitable[list[Record]]],
    connector_id: str,
    status_filters: list[str] | None,
    *,
    page_size: int,
    **filters: Any,  # noqa: ANN401
) -> AsyncIterator[list[Record]]:
    """Every record of a connector in id order, one page at a time (``processor.get_records_by_status`` is the first argument).

    A page costs what it returns whatever its position, and a record that leaves the filter while the walk
    runs cannot make it skip a neighbour. ``filters`` are the other ``get_records_by_status`` arguments
    (there is no offset: an offset re-reads every earlier page). A listing that cannot be read raises; it
    does not end the walk as if the records had run out.
    """
    after_key: str | None = None
    while True:
        page = await get_records_by_status(connector_id, status_filters, limit=page_size, after_key=after_key, **filters)
        if not page:
            return
        if after_key is not None and page[-1].id == after_key:
            # a provider that ignored the cursor would repeat the page for ever; it is a fault, not the end of the records
            raise RuntimeError(f"the record listing of connector {connector_id} did not advance past its cursor {after_key!r}")
        yield page
        after_key = page[-1].id
