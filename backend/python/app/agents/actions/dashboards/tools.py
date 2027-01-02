"""``dashboards__preview`` and ``dashboards__propose``: one pair of tools for the classic chat loop and the agent harness.

Both take a whole definition, check it and count it once through the one evaluator, as the run's person and inside the run's
own limits (``Viewer.of_run``). Neither changes a dashboard. ``propose`` also writes a ``PROPOSED_FRAME`` with the checked
definition to the turn's stream, and no number: the card counts for itself, as the person, in their browser. In the harness
the presenter journals that frame as ``x.pipeshub.dashboard.proposed``.

The result holds our words, the author's words and numbers. The text of a record (a title, a label, a person's name) is not
in it, but for the names of the things the definition names by id, which stand in quote marks. An answer after either tool
is the asker's until they share it: it can tell what no record stands for.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final, override

from app.agents.actions.dashboards import words
from app.agents.actions.dashboards.attached import attached_in, is_attached
from app.agents.agent_loop.knowledge_graph_policy import (
    RECORD_QUERY_PROVIDER_METHOD,
    knowledge_graph_policy_in,
)
from app.agents.agent_loop.protocol.agui import AGUIEventType, frame
from app.modules.agents.privacy.ledger import (
    note_shown,
    note_unnamed,
)
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.modules.agents.qna.chat_state import remember_record_ids
from app.modules.dashboards import availability
from app.modules.dashboards.contract import (
    Definition,
    DefinitionRefused,
    TileRef,
    check_draft,
    query_conditions,
)
from app.modules.dashboards.evaluator import Asked, answer, apart
from app.modules.dashboards.generated.enums import KEY_CONDITIONS
from app.modules.dashboards.limits import (
    KEYED_AT_ONCE,
    Limits,
    LimitsUnavailable,
    OverLimit,
)
from app.modules.dashboards.source import RecordsSource
from app.modules.dashboards.viewer import NoPerson, NoSource, Viewer, reads_a_source
from app.modules.dashboards.words import UnknownTimeZone, tile_words
from app.services.messaging.messaging_factory import MessagingFactory
from app.services.messaging.utils import MessagingUtils
from app.utils import clock
from app.utils.chat_helpers import get_record_id_shortener_if_enabled
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event
from app.utils.record_access import knowledge_reader_of
from harness_core.journal.types import DASHBOARD_PROPOSALS
from harness_core.tools.base import (
    ParameterType,
    Tag,
    Tool,
    ToolOutput,
    ToolParameter,
)
from harness_core.tools.tags import TAG_EFFECT_READ, TAG_SINK_SELF

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator, Mapping, Sequence

    from app.agents.agent_loop.context import AgentContext
    from app.modules.dashboards.evaluator import Answer
    from app.modules.dashboards.plan import QueryRun
    from app.modules.dashboards.result import HoldsRole, RunOutcome
    from app.modules.retrieval.record_query.relative_time import TimeAnchor
    from harness_core.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# Off until a proposal is shown to its person alone, live and stored: then this constant goes, and the switch of dashboards
# alone decides.
TOOLS_OFFERED: Final[bool] = False

PREVIEW_TOOL: Final = "dashboards__preview"
PROPOSE_TOOL: Final = "dashboards__propose"
TOOL_IDS: Final = {PREVIEW_TOOL: "pipeshub@dashboards/preview", PROPOSE_TOOL: "pipeshub@dashboards/propose"}
TOOLSET: Final = "dashboards"
_TOOLSET_SAYS: Final = 'Make a live dashboard of tickets, projects, deals or files ("show my overdue tickets as a dashboard")'
_CUES: Final = (r"\bdashboards?\b",)
_HINTS: Final = (r"\b(?:charts?|widgets?|tiles?|kpis?)\b",)
# The name of the stream's frame that carries a proposal: ``{proposalId, definition, dashboardId?, baseVersion?}``.
PROPOSED_FRAME: Final = "dashboard_proposed"
# The part of a saved answer that holds one. Its type is what keeps it from everybody but the person who asked: a reader of
# somebody else's answer is given text parts and job cards alone, while a field of the message would be copied to them.
PROPOSAL_PART: Final = "dashboard_proposal"
_PROPOSALS_STATE_KEY: Final = "dashboards_proposed"

# Markup, a script or an address. A page shows a definition's text as text, so this is the second lock, for what a model may
# have been told to write by something it read. And the marker of a list the server writes into an answer (``server_lists``),
# which nothing replaces in a definition.
_NOT_PLAIN: Final = re.compile(
    r"\[\[\s*list\s|<[a-z/!?]|\]\(|!\[|&#x?[0-9a-f]+;|[a-z][a-z0-9+.-]*://|\bwww\.\w|\b(?:javascript|vbscript|mailto):\S|\bdata:[a-z]+/", re.IGNORECASE)


class _Refused(Exception):
    """The call cannot be answered as asked; ``str`` is for the model and holds nothing the call did not."""


@dataclass
class _Read:
    """What the runs of one call read."""

    records: set[str] = field(default_factory=set[str])

    def source(self, definition: Definition, anchor: TimeAnchor) -> _Noted:
        return _Noted(RecordsSource(definition, anchor), self)


@dataclass(frozen=True)
class _Noted:
    """A ``TileSource`` that keeps which records its numbers come from."""

    inner: RecordsSource
    read: _Read

    async def run(self, viewer: Viewer, run: QueryRun, deadline: float) -> RunOutcome:
        outcome = await self.inner.run(viewer, run, deadline)
        if outcome.result is not None:
            self.read.records |= outcome.result.matched_ids
        return outcome

    async def holds_role(self, viewer: Viewer, deadline: float) -> HoldsRole:
        return await self.inner.holds_role(viewer, deadline)


class _DashboardTool(Tool):
    _name: str
    _short: str
    _long: str
    _shown_as: str
    # What the model is told did not happen, when a call fails.
    _undone: str

    def __init__(self, context: AgentContext) -> None:
        self._context = context

    @property
    @override
    def name(self) -> str:
        return self._name

    @property
    @override
    def short_description(self) -> str:
        return self._short

    @property
    @override
    def description(self) -> str:
        return self._long

    @property
    @override
    def path(self) -> str:
        return f"/tools/{self._name.replace('__', '/')}"

    @property
    @override
    def display_name(self) -> str | None:
        return self._shown_as

    @property
    @override
    def tags(self) -> list[Tag]:
        return [TAG_EFFECT_READ, TAG_SINK_SELF]

    @property
    @override
    def parameters(self) -> list[ToolParameter]:
        return [ToolParameter("definition", ParameterType.OBJECT, words.DEFINITION)]

    @override
    def summarize_args(self, args: dict[str, Any]) -> str | None:
        return self._shown_as

    @override
    async def execute(self, **kwargs: Any) -> ToolOutput:
        state = self._context.tool_state
        # What the model may now tell is on no list: a total, a zero, the words of the definition. So the answer stays with the
        # person who asked until they share it.
        note_unnamed(state)
        try:
            definition = _checked(kwargs.get("definition"), state)
            return await self._answered(definition, await _counted(self._context, definition))
        except _Refused as exc:
            return ToolOutput(success=False, error=f"Refused: {exc}. {self._undone}", error_code="invalid_call")
        except (NoPerson, UnknownTimeZone) as exc:
            why = "this chat's time zone is not known" if isinstance(exc, UnknownTimeZone) else "this run does not read as a person"
            return ToolOutput(success=False, error=f"Not possible here: {why}. {self._undone}", error_code="failed")
        except NoSource:
            return ToolOutput(success=False, error=f"Not possible here: this chat has no source of company knowledge. {self._undone}",
                              error_code="failed")
        except OverLimit as exc:
            return ToolOutput(success=False, error=f"The person has too many dashboard requests under way. {self._undone}",
                              error_code="rate_limited", retry_after_s=float(exc.retry_after))
        except LimitsUnavailable as exc:
            log_failure(logger, "dashboards.tool_unavailable", exc, include_error_text=False)
            return ToolOutput(success=False, error=f"Dashboards could not be read right now. {self._undone}", error_code="unavailable")

    async def _answered(self, definition: Definition, counted: dict[str, Any]) -> ToolOutput:
        raise NotImplementedError


class PreviewTool(_DashboardTool):
    _name, _short, _long, _shown_as = PREVIEW_TOOL, words.PREVIEW_SHORT, words.PREVIEW, "Checked a dashboard"
    _undone = "Nothing was counted."

    @override
    async def _answered(self, definition: Definition, counted: dict[str, Any]) -> ToolOutput:
        return ToolOutput(success=True, data=counted)


class ProposeTool(_DashboardTool):
    _name, _short, _long, _shown_as = PROPOSE_TOOL, words.PROPOSE_SHORT, words.PROPOSE, "Suggested a dashboard"
    _undone = "Nothing was proposed."

    @override
    async def _answered(self, definition: Definition, counted: dict[str, Any]) -> ToolOutput:
        never = [tile["says"] for tile in counted["tiles"] if tile["status"] == "unsupported"]
        if never:
            raise _Refused(never[0])
        proposal: dict[str, Any] = {"proposalId": f"dpr_{uuid.uuid4().hex}", "definition": definition.data}
        if (attached := attached_in(self._context.tool_state)) is not None:
            proposal |= attached.target
        if not await self._show(proposal):
            return ToolOutput(success=False, error=f"The card could not be shown. {self._undone}", error_code="unavailable")
        log_event(logger, "dashboards.proposed", tiles=len(counted["tiles"]))
        return ToolOutput(success=True, data={
            "proposalId": proposal["proposalId"], "result": "The person now sees the card. Nothing is saved until they save it.", **counted})

    async def _show(self, proposal: dict[str, Any]) -> bool:
        sink = self._context.tool_state.get("event_sink")
        if sink is None:
            return False
        # For Node alone, as the run's other frames say it (``AGUIEventEmitter``): a record named by this call reaches the
        # person in the card, before the call's own result says it was read.
        read = sources_read_of_state(self._context.tool_state)
        try:
            await sink.write(frame(AGUIEventType.CUSTOM, name=PROPOSED_FRAME, value=proposal, runId=self._context.run_id,
                                   **({"sourcesRead": read} if read is not None else {})))
        except Exception as exc:
            log_failure(logger, "dashboards.proposal_not_shown", exc, include_error_text=False)
            return False
        self._context.tool_state.setdefault(_PROPOSALS_STATE_KEY, []).append(proposal)
        return True


# --- the definition ----------------------------------------------------------------------------------------------------------------


def _checked(raw: object, state: dict[str, Any]) -> Definition:
    """``raw`` as it would be stored, with the ids the model was shown short written out. A tile may carry the id it has in the
    dashboard the turn is about to change, and no other."""
    attached = attached_in(state)
    issued = attached.tile_ids if attached is not None else frozenset[str]()
    try:
        definition = check_draft(raw, issued=issued)
        if (shortener := get_record_id_shortener_if_enabled(state)) is not None:
            for query in definition.data["queries"].values():
                for condition in query_conditions(query):
                    for kind in KEY_CONDITIONS:
                        if "ids" in condition.get(kind, {}):
                            condition[kind]["ids"] = [shortener.resolve(key) for key in condition[kind]["ids"]]
            definition = check_draft(definition.data, issued=issued)
    except DefinitionRefused as exc:
        why = exc.refusal
        at = f" at {why.path}" if why.path else ""
        raise _Refused(f"{words.refused(why.code)}{at}" + (f"; use {why.use}" if why.use else "")) from None
    for path, text in _texts(definition.data):
        if _NOT_PLAIN.search(text):
            raise _Refused(f"plain words only, without markup, a script or an address, at {path}")
    return definition


def _texts(part: Any, path: str = "") -> Iterator[tuple[str, str]]:  # noqa: ANN401 - any part of a JSON document
    if isinstance(part, str):
        yield path, part
    elif isinstance(part, dict):
        for name, inner in part.items():
            yield from _texts(inner, f"{path}.{name}" if path else name)
    elif isinstance(part, list):
        for place, inner in enumerate(part):
            yield from _texts(inner, f"{path}[{place}]")


# --- the counting ------------------------------------------------------------------------------------------------------------------


@asynccontextmanager
async def _limits(state: Mapping[str, Any]) -> AsyncIterator[Limits]:
    """The person's own counts, the same their open pages use. Opened for one call: a preview is rare, and a handle kept by
    the process would need somebody to close it in each service that runs a loop."""
    services: Any = SimpleNamespace(config_service=lambda: state["config_service"])  # all that is read of a container
    try:
        leases = MessagingFactory.create_lease_manager(logger, await MessagingUtils._get_redis_config(services))
        await leases.initialize()
    except Exception as exc:
        raise LimitsUnavailable from exc
    try:
        yield Limits(leases)
    finally:
        await leases.cleanup()


async def _counted(context: AgentContext, definition: Definition) -> dict[str, Any]:
    """Each tile of ``definition``, counted now for the run's person, and noted for the label of the run's answer."""
    state, read, turns = context.tool_state, _Read(), asyncio.Semaphore(KEYED_AT_ONCE)

    async def asked(tiles: Sequence[TileRef], limits: Limits) -> Answer:
        async with turns:
            got = await answer(
                Asked(definition, tuple(tiles)), lambda: Viewer.of_run(state), limits, org_id=context.org_id,
                user_id=context.user_id, started=clock.monotonic(), source_of=read.source)
            await got.sent()
            return got

    async with _limits(state) as limits:
        # Each ends by itself, so that no place is held after the store of the limits is closed.
        ended = await asyncio.gather(*(asked(group, limits) for group in apart(definition)), return_exceptions=True)
    bodies: list[dict[str, Any]] = []
    for got in ended:
        if isinstance(got, BaseException):
            raise got
        bodies.append(got.body)
    _note(state, definition, read, bodies)
    # In the author's order: a tile that is saved is known by its id, a new one by its place.
    places = {tile.get("id", place): place for place, tile in enumerate(definition.data["tiles"])}
    tiles = sorted((_said(tile) for body in bodies for tile in body["tiles"]), key=lambda tile: places[tile["tile"]])
    told = {part: body[part] for body in bodies for part in ("today", "timezone", "note") if part in body}
    return {"tiles": tiles, **told}


def _said(tile: Mapping[str, Any]) -> dict[str, Any]:
    """A tile for the model: how it is counted, its verdict and its numbers. Of bars, months and rows only how many."""
    out: dict[str, Any] = {"tile": tile["tile"], "type": tile["type"], "status": tile["status"]}
    if tile["reason"] is not None:
        out |= {"reason": tile["reason"], "says": words.why(tile["reason"])}
    out |= {part: tile[part] for part in ("value", "total", "lowerBound", "withoutNumber") if tile.get(part) is not None}
    if out.get("total") == out.get("value"):
        out.pop("total", None)
    if "groups" in tile:
        out["groups"] = len(tile["groups"])
    if "sentence" in tile:
        out["counts"] = words.sentence(tile["sentence"])
    return out


def _note(state: dict[str, Any], definition: Definition, read: _Read, bodies: Sequence[Mapping[str, Any]]) -> None:
    """The records counted, for the answer's label alone: nothing of them is in the answer, so a deletion of one leaves it.
    A record named in the words by its own id, so that a deletion of that one finds the run and the answer."""
    note_shown(records=sorted(read.records))
    for tile in (tile for body in bodies for tile in body["tiles"] if "sentence" in tile):
        for asked, shown in zip(tile_words(definition, tile["tile"]), tile["sentence"], strict=True):
            # A key that is not shown stands there as words of ours.
            if asked.kind != shown["kind"]:
                continue
            if asked.kind == "parent":
                remember_record_ids(state, [asked.text], {asked.text: shown["text"]})
            elif asked.kind == "container":
                # On the label alone: what looks for deleted records takes any other id it finds for one.
                note_shown(nodes=[asked.text])


# --- who is offered them ------------------------------------------------------------------------------------------------------------


async def offered_in(context: AgentContext) -> bool:
    """Whether the run of ``context`` may have the tools at all, in either loop: this build offers them, dashboards are on for
    its organisation and can be counted here, and the run reads as the person who asks, not with an account of its own, and has
    a source to read (``reads_a_source``, which each count asks again)."""
    graph = context.graph_provider
    return bool(
        TOOLS_OFFERED
        and context.user_id
        and not context.is_service_account
        and not context.service_agent
        and knowledge_reader_of(context) == context.user_id
        and reads_a_source(context.tool_state)
        and knowledge_graph_policy_in(context.tool_state).record_query
        and graph is not None
        and graph.serves(RECORD_QUERY_PROVIDER_METHOD)
        and await availability.dashboards_on(context.config_service)
    )


def proposal_parts(context: AgentContext) -> list[dict[str, Any]]:
    """What the turn proposed, as parts of its answer: the only place it is saved."""
    return [{"type": PROPOSAL_PART, **proposal} for proposal in context.tool_state.get(_PROPOSALS_STATE_KEY, ())]


def dashboard_tools(context: AgentContext) -> list[Tool]:
    return [PreviewTool(context), ProposeTool(context)]


def add_to(registry: ToolRegistry, context: AgentContext) -> list[str]:
    """Registers both as one group the model sees as a line until a request asks for a dashboard; their names. In a turn about
    a dashboard that is open they are listed from the start: "make it red" names no dashboard."""
    at_once = is_attached(context.tool_state)
    tools = dashboard_tools(context)
    for tool in tools:
        registry.register_tool(tool)
    names = [tool.name for tool in tools]
    registry.register_toolset(TOOLSET, _TOOLSET_SAYS, names, on_demand=not at_once, cues=_CUES, hints=_HINTS)
    if at_once and TOOLSET not in context.essential_toolset_names:
        context.essential_toolset_names.append(TOOLSET)
    return names


async def register_dashboard_tools(registry: ToolRegistry, context: AgentContext) -> list[str]:
    """For the classic chat loop: a person's own turn in the web app, watched, where the card has somebody to see it, under a
    Node that shows it to them alone. A harness run has the same tools from its assembler."""
    from app.agents.agent_loop.tool_approvals import watched

    chat = (
        watched(context) and context.schedule_firing_id is None and not context.harness_run
        and context.durable_run_id is None and DASHBOARD_PROPOSALS in context.node_features and await offered_in(context))
    return add_to(registry, context) if chat else []


__all__ = [
    "PREVIEW_TOOL",
    "PROPOSAL_PART",
    "PROPOSED_FRAME",
    "PROPOSE_TOOL",
    "TOOL_IDS",
    "add_to",
    "dashboard_tools",
    "offered_in",
    "proposal_parts",
    "register_dashboard_tools",
]
