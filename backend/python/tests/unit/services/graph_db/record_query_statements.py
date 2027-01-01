"""Every statement the PostgreSQL record query sends, whole and as it is sent. They are put together from the texts of ``postgres/record_query.py`` when a query runs, so a guard that reads the
source finds pieces only: ``test_postgres_org_predicates.py`` and ``test_kg_copied_columns.py`` read these beside it."""
from __future__ import annotations

import asyncio
import functools
import re
from typing import Any
from unittest.mock import AsyncMock, patch

from app.core.org_context import OrgContext, bind
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.folded import row_fields
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import (
    Pushdown,
    PushedFacts,
    PushedLinks,
    PushedPeople,
)
from app.services.graph_db.common.record_query_rows import (
    PUSHED_LIST_PROPERTIES,
    PUSHED_MAIL_PROPERTIES,
)
from app.services.graph_db.postgres import record_query as pg

ORG = "0" * 24
_TAG = re.compile(r"/\*\s*pipeshub:([\w.]+)\s*\*/")
# What each statement is answered, so that the next one is sent.
_ANSWERS: dict[str, dict[str, Any]] = {
    "graph.record_query_groups": {"id": "group"}, "graph.record_query_seed_groups": {"gid": "group", "id": "record"}, "graph.record_query_walk": {"id": "child", "parent": "root", "connector": "app"},
    "graph.record_query_by_ids": {"id": "record", "sort_ts": 1.0, "more": False}, "graph.record_query_in_org": {"id": "record", "sort_ts": 1.0, "more": False},
    "graph.new_role_carriers": {"id": "app", "pairs": ["TICKET:ASSIGNED_TO"]}, "graph.claim_role_carriers": {"done": False, "free": True, "after": None, "stored": None},
    "graph.page_role_carriers": {"pair": "TICKET:ASSIGNED_TO"}, "graph.advance_role_carriers": {"mine": True, "forward": True}, "kg.record_query_copied": {"sk": 1},
    "graph.probe_role_carriers": {"pair": "TICKET:COMMENTED_BY"}, "graph.carry_role_carriers": {"mine": True}, "graph.get_commenter_backfill_stamps": {"id": "app", "doc": {}},
    "graph.claim_chat_authors": {"done": False, "free": True, "after": None}, "graph.lock_chat_records": {"id": "record"},
    "graph.bare_chat_records": {"id": "record"}, "graph.copy_chat_authors": {"added": 1}, "graph.advance_chat_authors": {"mine": True},
    "graph.get_chat_author_stamps": {"id": "app", "doc": {}},
}
_NO_ROWS = ("graph.get_record_query_rows", "graph.count_record_query_rows", "graph.get_role_carriers", "graph.add_role_carriers")

ENTITIES = ("topic", "category", "record", "record_group", "person", "organization", "named_entity")
# Every condition a query can push.
EVERY = Pushdown(
    sources=["JIRA"], record_types=["TICKET"], created=[1, 2], updated=[3, 4], people=[PushedPeople(edges=["ASSIGNED_TO"], ids=["ann"])], role_missing=[["ASSIGNED_TO"]],
    organizations=[["acme"]], links=[PushedLinks(ids=["other"], relation="BLOCKS")], state_categories=[["open"]], entities=[{"type": t, "id": t} for t in ENTITIES],
    lists=[{"property": p, "values": ["X"]} for p in sorted(PUSHED_LIST_PROPERTIES)], attributes=[{"needle": '"a/b":', "values": ["x"], "chunk": 1}],
    any_attributes=[[{"needle": '"a/b":', "values": []}, {"needle": '"a/c":', "values": ["y"], "chunk": 2}]],
    mail=[*({"properties": [p], "values": ["x"]} for p in sorted(PUSHED_MAIL_PROPERTIES)),
          {"properties": ["mailboxId"], "values": ["x"], "held": ["threadId"]}],
    any_mail=[[{"properties": ["fromAddress"], "values": ["x"]}, {"properties": ["toAddresses", "ccAddresses"], "values": ["x"]}]],
)
# One query for each start of a scan, and the walk.
_STARTS = (
    EVERY, Pushdown(), Pushdown(record_types=["TICKET"]), Pushdown(records=[["r"]]), Pushdown(containers=[["group"]]), Pushdown(people=[PushedPeople(edges=["ASSIGNED_TO"], ids=["ann"])]),
    Pushdown(links=[PushedLinks(ids=["other"], relation=None)]), Pushdown(organizations=[["acme"]]), *(Pushdown(entities=[{"type": t, "id": t}]) for t in ENTITIES),
    Pushdown(walk={"ids": ["root"], "record_types": ["TICKET"], "link_relations": ["BLOCKS"], "link_direction": "any", "depth": 2}),
    Pushdown(partial_mark="commentersPartial", record_types=["TICKET"]),
    Pushdown(partial_mark="authorsPartial", record_types=["MESSAGE"]),
)

# Questions a store answers by combinations: of the record alone, of every type node, and of people with their commenter edges.
COUNTED = (
    {}, *({"group_by": {"field": f}} for f in ("state_category", "labels", "health", "extension", "deal_outcome", "subject", "channel_type", "in_thread", "has_file")),
    {"group_by": {"person_role": "commenter"}},
)


class _Unit:
    """A unit of work that keeps what is sent. ``copied``: whether the typed copy of the connectors is finished."""

    def __init__(self, sent: dict[str, str], *, copied: bool) -> None:
        self.sent, self.copied = sent, copied

    async def fetch(self, sql: str, *_args: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        tag = found.group(1) if (found := _TAG.search(sql)) else ""
        self.sent[sql] = tag
        if tag in _NO_ROWS or (tag == "kg.record_query_copied" and not self.copied):
            return []
        return [_ANSWERS.get(tag, {"id": "record", "node_id": "record"})]


async def _send() -> dict[str, str]:
    sent: dict[str, str] = {}
    facts = PushedFacts(people=["ann"], person_edges=["ASSIGNED_TO"], organizations=["acme"], links=["other"], parents=True)
    for copied in (False, True):
        unit = _Unit(sent, copied=copied)
        store = pg.RecordQueryMixin.__new__(pg.RecordQueryMixin)
        store._q = lambda fn, _transaction, unit=unit, **_options: fn(unit)
        with bind(OrgContext(ORG, None, "job", "job:test", "t")):
            for pushed in _STARTS:
                for within in (None, [{"apps": ["app"], "groups": ["group"], "records": ["record"]}]):
                    await store.get_record_query_candidates(ORG, connector_ids=["app"], pushdown=pushed, within=within)
            for asked in (PushedFacts(), facts, PushedFacts(all_organizations=True)):
                await store.get_record_query_rows(ORG, admitted=AdmittedIds.for_system_job(ORG, ["record"]), pushdown=Pushdown(entities=EVERY["entities"], facts=asked))
            for question in COUNTED:
                await store.count_record_query_rows(ORG, admitted=AdmittedIds.for_system_job(ORG, ["record"]), pushdown=Pushdown(facts=facts),
                                                    fields=row_fields(RecordQuery.model_validate({**question, "limit": 0})))
            await store.get_role_carriers(ORG, ["app"])
            with patch.object(pg, "records_after", AsyncMock(return_value=["record"])):      # another module's read
                await store.backfill_role_carriers(ORG, "app", limit=1)
            await pg._note_role_carriers(unit, ORG, [{"rid": "record", "edge": "ASSIGNED_TO"}])
            await store._carry_role_carriers_forward(ORG, "app", "version")
            await store.get_commenter_backfill_stamps(ORG, ["app"])
            with patch.object(pg, "records_after", AsyncMock(return_value=["record"])):
                await store.backfill_chat_authors(ORG, "app", limit=1)
            await store.get_chat_author_stamps(ORG, ["app"])
            with patch.object(pg, "records_after", AsyncMock(return_value=["record"])):
                await store.chat_records_unmarked(ORG, "app")
    return sent


@functools.cache
def sent_statements() -> dict[str, str]:
    """``{statement: tag}`` of every statement the record query sends, over every condition, every start and both states of the typed copy."""
    return asyncio.run(_send())
