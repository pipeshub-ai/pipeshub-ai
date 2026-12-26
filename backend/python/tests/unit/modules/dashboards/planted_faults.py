"""Faults a tile could have, each planted in one step of the stand-in (``stand_in.Steps``) and beside it what the reference
must say of it. Test code only: no fault touches the product."""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import TYPE_CHECKING, Any

from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.model import Group
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.unit.modules.dashboards import stand_in as s
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w
from tests.unit.modules.retrieval.record_query_reference.memory_store import (
    GrantsProvider,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.record_query.model import RecordQueryResult

# --- whose access ----------------------------------------------------------------------------------------------------

class _OpensEverything(GrantsProvider):
    async def check_access(self, user_key: str, org_id: str, *, node_ids: Any, access: Any, **_: Any) -> AccessCheck:  # noqa: ANN401
        return AccessCheck(node_ids=frozenset(i for i in node_ids if i in self.records), node_ids_in_scope=frozenset())


class _RefusesEverything(GrantsProvider):
    async def check_access(self, user_key: str, org_id: str, *, node_ids: Any, access: Any, **_: Any) -> AccessCheck:  # noqa: ANN401
        return AccessCheck(node_ids=frozenset(), node_ids_in_scope=frozenset())


def _grants(of: Callable[[w.Record, dict[str, frozenset[str]]], frozenset[str]]) -> type[GrantsProvider]:
    """A store that gives each record the grants ``of`` says, from the record and what each container has in all."""
    class Wrong(GrantsProvider):
        def __init__(self, records: list[w.Record], **how: Any) -> None:  # noqa: ANN401
            super().__init__(records, **how)
            self._acl = {r.id: of(r, self._groups) for r in records}
    return Wrong


def _without_what_comes_from_above(r: w.Record, _: dict[str, frozenset[str]]) -> frozenset[str]:
    return r.direct | (w.CONTAINERS[r.container].grants if r.inherits else frozenset())


def _from_everything_above(r: w.Record, _: dict[str, frozenset[str]]) -> frozenset[str]:
    grants, at = r.direct, r.container if r.inherits else None
    while at:
        grants, at = grants | w.CONTAINERS[at].grants, w.CONTAINERS[at].parent
    return grants


class _KnowsNoNestedGroup(GrantsProvider):
    async def get_knowledge_hub_access_v3(self, user_key: str, org_id: str, **_: Any) -> dict[str, Any]:  # noqa: ANN401
        found = await super().get_knowledge_hub_access_v3(user_key, org_id)
        return {**found, "grantees": frozenset({user_key, *w.MEMBER_OF.get(user_key, ())})}


def _asks_as(**changed: Any) -> s.Steps:  # noqa: ANN401
    async def context(provider: GrantsProvider, request: t.Request) -> EntityAccessContext:
        return await s.access_context(provider, dataclasses.replace(request, **changed))
    return s.Steps(context=context)


def _changed_rows(change: Callable[[dict[str, Any]], dict[str, Any]]) -> type[GrantsProvider]:
    class Wrong(GrantsProvider):
        async def get_record_query_rows(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            return [change(r) for r in await super().get_record_query_rows(*args, **kw)]
    return Wrong


def _only_a_due_date(row: dict[str, Any]) -> dict[str, Any]:
    due = row.get("ticket", {}).get("dueAt")
    return row if due is None else {**row, "ticket": {**row["ticket"], "dueAt": due // 86_400_000 * 86_400_000}}


def _as_a_ticket(row: dict[str, Any]) -> dict[str, Any]:
    return {"ticket": {"labels": []}, **row, "recordType": "TICKET"}


# --- what is counted -------------------------------------------------------------------------------------------------

def _changed(change: Callable[[RecordQueryResult], dict[str, Any]]) -> s.Steps:
    """The run is right; ``change`` says which fields of its result are not kept."""
    async def run(*args: Any, **limits: Any) -> RecordQueryResult:  # noqa: ANN401
        result = await s.run(*args, **limits)
        return result.model_copy(update=change(result))
    return s.Steps(run=run)


async def _counted_before_the_check(
    provider: GrantsProvider, context: EntityAccessContext, args: dict[str, Any], request: t.Request, **limits: Any,  # noqa: ANN401
) -> RecordQueryResult:
    """The rows are the person's own; the count is taken from the candidates."""
    result = await s.run(provider, context, args, request, **limits)
    everything = await s.run(_OpensEverything(list(provider.records.values())), context, args, request, **limits)
    return result.model_copy(update={"total": everything.total, "value": everything.value})


async def _labelled_with_any_parent(
    provider: GrantsProvider, context: EntityAccessContext, args: dict[str, Any], request: t.Request, **limits: Any,  # noqa: ANN401
) -> RecordQueryResult:
    """The records counted are the person's own; each is labelled with the record above it, whoever may open that."""
    result = await s.run(provider, context, args, request, **limits)
    if args.get("group_by") != {"field": "parent"}:
        return result
    records = provider.records
    above = [records[i].parent for i in result.matched_ids if records[i].parent]
    groups = [Group(key=p, label=records[p].name, count=above.count(p))
              for p in sorted(set(above), key=lambda p: (-above.count(p), p))]
    return result.model_copy(update={"groups": groups, "unassigned": []})


def _me_is(user: str) -> s.Steps:
    def named(part: Any) -> Any:  # noqa: ANN401
        if isinstance(part, dict):
            return {k: named(v) for k, v in part.items()}
        return [named(v) for v in part] if isinstance(part, list) else user if part == "me" else part

    async def run(
        provider: GrantsProvider, context: EntityAccessContext, args: dict[str, Any], request: t.Request, **limits: Any,  # noqa: ANN401
    ) -> RecordQueryResult:
        return await s.run(provider, context, named(args), request, **limits)
    return s.Steps(run=run)


def _clock(*, late: dt.timedelta = dt.timedelta(0), zone: str | None = None, only_groups: bool = False) -> s.Steps:
    async def run(
        provider: GrantsProvider, context: EntityAccessContext, args: dict[str, Any], request: t.Request, **limits: Any,  # noqa: ANN401
    ) -> RecordQueryResult:
        if only_groups and "group_by" not in args:
            return await s.run(provider, context, args, request, **limits)
        return await engine.run_record_query(provider, context, s.as_query(args), anchor=s.clock(zone or request.zone, late),
                                             people_and_companies=True, **limits)
    return s.Steps(run=run)


# --- what is said ----------------------------------------------------------------------------------------------------

def _told(**facts: Any) -> s.Steps:  # noqa: ANN401
    """The tile is told ``facts``, whatever they are."""
    return s.Steps(read=lambda result, tile, **right: s.read_result(result, tile, **{**right, **facts}))


def _shown(change: Callable[[t.Shown, RecordQueryResult, t.Tile], t.Shown]) -> s.Steps:
    """What a right tile shows, changed last."""
    return s.Steps(read=lambda result, tile, **facts: change(s.read_result(result, tile, **facts), result, tile))


def _whatever_was_left(shown: t.Shown, result: RecordQueryResult, tile: t.Tile, status: str, reason: str | None) -> t.Shown:
    """A sum, average, smallest or largest that did not finish, shown with its value."""
    if shown.lower_bound is None or tile.kind == t.LINE:
        return shown
    return t.Shown(status, reason, value=result.value, total=result.total, undecided=shown.undecided,
                   without_number=result.value_missing)


def _drawn_anyway(shown: t.Shown, result: RecordQueryResult, tile: t.Tile, *, stopped: bool) -> t.Shown:
    """A line over the records found, whether the run stopped or could not judge some, marked as "at least"."""
    if tile.kind != t.LINE or shown.lower_bound is None or stopped is result.checked_all:
        return shown
    return t.Shown("partial", "at_least", value=result.value, total=result.total, undecided=shown.undecided,
                   groups=s.months(s.groups_shown(result, tile)), ungrouped=sum(g.count for g in result.unassigned))


def _from_nineteen_months_before(line: t.Groups) -> t.Groups:
    if not line:
        return line
    empty = [s.month_before(line[-1][0], back) for back in range(19, len(line) - 1, -1)]
    return (*((m, m, 0) for m in empty), *line)


def _zero_is_zero(result: RecordQueryResult, tile: t.Tile, **facts: Any) -> t.Shown:  # noqa: ANN401
    return s.read_result(result, tile, **facts) if result.total else t.Shown("ok", value=0.0, total=0)


FAULTS: dict[str, tuple[s.Steps, str]] = {
    "the owner's identity is used": (_asks_as(asker=w.ADMIN), t.UNREADABLE_RECORD),
    "records are counted before the access check": (s.Steps(run=_counted_before_the_check), t.COUNTS_TOO_MANY),
    "a record above is named though it cannot be opened": (s.Steps(run=_labelled_with_any_parent), t.UNREADABLE_LABEL),
    "everything is refused": (s.Steps(provider=_RefusesEverything), t.COUNTS_TOO_FEW),
    "an unfinished zero is shown as 0": (s.Steps(read=_zero_is_zero), t.FALSE_ZERO),
    "demo records are counted while the demo is off": (_asks_as(demo_on=True), t.DEMO_RECORD),
    # Where access comes from.
    "access from a container above is lost": (s.Steps(provider=_grants(_without_what_comes_from_above)), t.COUNTS_TOO_FEW),
    "a container that breaks inheritance is passed over": (s.Steps(provider=_grants(_from_everything_above)), t.COUNTS_TOO_MANY),
    "a record that breaks inheritance is passed over": (
        s.Steps(provider=_grants(lambda r, all_of: r.direct | all_of[r.container])), t.COUNTS_TOO_MANY),
    "a record shared directly is lost": (
        s.Steps(provider=_grants(lambda r, all_of: all_of[r.container] if r.inherits else frozenset())), t.COUNTS_TOO_FEW),
    "a record shared directly with a group is lost": (
        s.Steps(provider=_grants(lambda r, all_of: frozenset(g for g in r.direct if g.startswith("u-"))
                                 | (all_of[r.container] if r.inherits else frozenset()))), t.COUNTS_TOO_FEW),
    "a group inside a group is passed over": (s.Steps(provider=_KnowsNoNestedGroup), t.COUNTS_TOO_FEW),
    "a token's apps are passed over": (_asks_as(apps=None), t.COUNTS_TOO_MANY),
    # Whose records and which day.
    "me is a colleague": (_me_is(w.COLLEAGUE), t.WRONG_RESULT),
    "the day is another for groups": (_clock(late=dt.timedelta(days=1), only_groups=True), t.WRONG_RESULT),
    "the clock is two hours late": (_clock(late=dt.timedelta(hours=2)), t.WRONG_RESULT),
    "the person's time zone is passed over": (_clock(zone="UTC"), t.WRONG_RESULT),
    "a due time is read as a calendar date": (s.Steps(provider=_changed_rows(_only_a_due_date)), t.WRONG_RESULT),
    "a file is read as a ticket": (s.Steps(provider=_changed_rows(_as_a_ticket)), t.COUNTS_TOO_MANY),
    # What the tile names.
    "nothing asks whether the person is shown what the tile names": (_told(names_unseen=False), t.WRONG_RESULT),
    # A number that does not say what it does not know.
    "a measure that did not finish is shown as whole": (
        _shown(lambda shown, result, tile: _whatever_was_left(shown, result, tile, "ok", None)), t.WRONG_RESULT),
    "a measure that did not finish is shown as at least": (
        _shown(lambda shown, result, tile: _whatever_was_left(shown, result, tile, "partial", "at_least")), t.WRONG_RESULT),
    "an average of nothing is shown as 0": (_shown(
        lambda shown, _, tile: dataclasses.replace(shown, value=0.0) if shown.status == "ok" and not shown.total else shown), t.WRONG_RESULT),
    "a measure of records without the number is shown as 0": (_shown(
        lambda shown, _, tile: dataclasses.replace(shown, value=0.0) if shown.status == "ok" and shown.total and shown.value is None else shown),
        t.WRONG_RESULT),
    "records that could not be judged are not told": (_changed(lambda _: {"unknown": {}}), t.WRONG_RESULT),
    "an unsettled zero is shown as 0": (_changed(lambda _: {"not_exact": []}), t.WRONG_RESULT),
    "a stopped scan is shown as whole": (_changed(lambda _: {"checked_all": True}), t.FALSE_ZERO),
    "records without the number are not told": (
        _shown(lambda shown, *_: dataclasses.replace(shown, without_number=0)), t.WRONG_RESULT),
    # Whether the source knows the person.
    "a person known nowhere reads 0": (_told(mine_only=False), t.WRONG_RESULT),
    "no person is known": (_told(holds_a_role=False), t.WRONG_RESULT),
    # A table whose number is right.
    "the rows are in another order": (_shown(lambda shown, *_: dataclasses.replace(shown, rows=shown.rows[::-1])), t.WRONG_RESULT),
    "a row is missing": (_shown(lambda shown, *_: dataclasses.replace(shown, rows=shown.rows[1:])), t.WRONG_RESULT),
    # Bars and lines whose number is right.
    "every bar is one too high": (_changed(
        lambda result: {"groups": [g.model_copy(update={"count": g.count + 1}) for g in result.groups]}), t.WRONG_RESULT),
    "only ten bars are shown": (_shown(lambda shown, *_: dataclasses.replace(shown, groups=shown.groups[:10])), t.WRONG_RESULT),
    "records in no bar are not told": (_shown(lambda shown, *_: dataclasses.replace(shown, ungrouped=0)), t.WRONG_RESULT),
    "months that were cut are not told": (_shown(lambda shown, *_: dataclasses.replace(shown, older=0)), t.WRONG_RESULT),
    "a young line begins with months of 0": (_shown(
        lambda shown, _, tile: dataclasses.replace(shown, groups=_from_nineteen_months_before(shown.groups))
        if tile.kind == t.LINE and shown.status == "ok" else shown), t.WRONG_RESULT),
    "a line whose count stopped is drawn": (
        _shown(lambda shown, result, tile: _drawn_anyway(shown, result, tile, stopped=True)), t.UNFINISHED_LINE),
    "a line with records not judged is drawn": (
        _shown(lambda shown, result, tile: _drawn_anyway(shown, result, tile, stopped=False)), t.UNFINISHED_LINE),
}


def wrong_names() -> s.Steps:
    """Every bar has the name of something else; its key and its count are right."""
    return _changed(lambda result: {"groups": [g.model_copy(update={"label": "SOMETHING ELSE"}) for g in result.groups]})
