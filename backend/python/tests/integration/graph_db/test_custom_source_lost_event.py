"""A pushed text whose event the broker never took is announced by the sweep for stranded records, without another push.

Environment: NEO4J_IT_URI, ARANGO_IT_URL, PG_CORE_URL, as for the writer's tests. Three parts are stand-ins: the broker (it
times out for the push and takes what the sweep sends), the clock the sweep reads (moved on, nobody waits an hour) and
the indexer behind the event handler. The writer, the store, the sweep and the event handler are the real ones.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from app import indexing_main
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.test_custom_source_no_content_reindex import (
    Indexing,
    set_up,
)
from tests.integration.graph_db.test_custom_source_writer import (
    Source,
    as_indexed,
    doc,
    s,  # noqa: F401 - one source over one store
)

if TYPE_CHECKING:
    from collections.abc import Awaitable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

MINUTE = 60_000


async def swept(s: Source, minutes: int, org_id: str | None = None) -> list[tuple[str, str, dict, str]]:  # noqa: F811
    """What the sweep sends when it runs in ``minutes`` from now, as ``(topic, event, payload, key)``."""
    producer = AsyncMock()

    async def run(work: Awaitable[object]) -> object:
        return await work

    at = get_epoch_timestamp_in_ms() + minutes * MINUTE
    with patch.object(indexing_main, "get_epoch_timestamp_in_ms", lambda: at):
        await indexing_main._republish_stranded_records(
            graph_provider=s.provider, logger=logging.getLogger("sweep"), producer=producer, run_coordination=run,
            concurrency_manager=None, page_size=50, org_id=org_id or s.org,
        )
    sent = [call.kwargs for call in producer.send_event.await_args_list]
    return [(e["topic"], e["event_type"], e["payload"], e["key"]) for e in sent]


@pytest.mark.parametrize("walk", ["default", "seeks"])
@pytest.mark.parametrize("text", ["first", "replaced"])
async def test_a_pushed_text_whose_event_was_lost_is_announced_by_the_sweep(
    s: Source, monkeypatch: pytest.MonkeyPatch, text: str, walk: str,  # noqa: F811
) -> None:
    for name in ("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "STRANDED_WAITING_BACKFILL_PAGES", "STRANDED_SWEEP_LEGACY_WALK"):
        monkeypatch.delenv(name, raising=False)
    if walk == "seeks":
        # The walk over everything that waits is turned off, and two clean cycles let it go quiet.
        monkeypatch.setenv("STRANDED_SWEEP_LEGACY_WALK", "false")
        monkeypatch.setitem(indexing_main._BACKFILL_CLEAN_CYCLES, s.org, 2)
    await set_up(s)
    version = 1
    if text == "replaced":
        await s.writer.apply(s.ctx, [doc("doc", "ann", text="earlier")])
        await as_indexed(s, "doc", "vrid-doc")
        version = 2
    producer = s.processor.messaging_producer
    producer.reset_mock()
    for send in (producer.send_message, producer.send_messages):  # whichever announces a text
        send.side_effect = TimeoutError("the broker does not answer")

    [outcome] = await s.writer.apply(s.ctx, [doc("doc", "ann", version=version, text="last")])

    assert outcome.error is None, "it is saved all the same"
    assert producer.send_message.await_count + producer.send_messages.await_count >= 1, "it was tried"
    assert (await s.record("doc"))["indexingStatus"] == "NOT_STARTED"
    assert await swept(s, 6) == [], "too soon: the event may still be on its way"
    assert await swept(s, 120, org_id="another-organization") == []

    [(topic, event, payload, key)] = await swept(s, 120)

    assert (topic, key) == ("record-events", s.id("item", "doc"))
    assert (payload["recordId"], payload["orgId"], payload["connectorId"]) == (key, s.org, s.conn)
    indexing = Indexing(s)
    indexing.fetch.side_effect = None
    indexing.fetch.return_value = {"data": b"last"}
    await indexing.handle(event, payload)
    assert (indexing.raised, indexing.parsed) == ([], 1), "the text goes to the indexer"
