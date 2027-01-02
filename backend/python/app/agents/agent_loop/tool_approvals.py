"""Per-tool approvals for MCP and toolset tool calls: which calls run, which wait for a person,
which never run.

Each tool has a rule — Allow ("Pre-approved"), Ask ("Allow on approval") or Block ("Deny"). For an
MCP tool the rule is the person's own, set for their MCP servers, and it applies in every chat they
have, agent chats included. For a toolset tool (Jira, Slack, ...) it is the toolset instance's, set
by an admin for everyone in the organization, or by its owner for a personal instance, one a user
added for themselves. An extra layer of MCP rules (`mcp_tool_rule_layer`, none by default) can stand
over the person's: where both set a rule the stricter wins, and where the person set none the layer's
replaces the tool's starting rule, so a layer Allow pre-approves even a deleting tool. An Ask the layer
makes is answered by a person deciding the held call, never by "Don't ask again" or a grant for the
conversation. Without a rule, a tool starts from what it does to data
(`mcp/tool_kind.py`). An MCP tool: a read-only one at Allow, one that changes data at Ask, one that
deletes data at Block. A toolset tool: reads and changes at Allow, one that deletes data at Ask.

- **Block**: the call doesn't run, and the model is told why.
- **Ask**: the call is saved and the turn stops on it, with an approval card on the tool's row.
  The person's answer comes back as a request that resumes that same call (`Tool approval: …`
  with `toolApproval`, like the ask-user card's `User selections:`): the saved call runs, on the
  server, with the arguments it was asked with, and its result becomes the result of the call the
  model made. The model carries on from there in the same reply; it never re-creates the call.
  "Don't ask again" also saves the answer as the person's rule for an MCP tool or a personal
  toolset; an org toolset's rules change only in its rules editor.
- Nobody can answer a card outside the PipesHub web app (Slack, the API, the MCP gateway, a
  service account): there, Ask is Block. Only a pre-approved tool runs there. A turn a schedule
  fired is the exception (ADR-SCH-02 D4): its person reads it later, so its Ask waits for them,
  until the firing's deadline, and they answer it in that conversation.
- PipesHub's own platform tools (`schedule_create`) ask every time: no rule, no "Don't ask
  again", and the env switches below do not turn them off.

Enforced at the tool executor's one checkpoint (PreToolUse). `MCP_TOOL_APPROVALS=false` turns it
off for MCP tools (the extra layer's rules included), `TOOLSET_TOOL_APPROVALS=false` for toolset
tools. Approvals are bound to the signed-in user and the conversation they were asked in, and are answered only from a run someone
is watching. Whether a run is watched rests on the `client-name` header, which Node sets to `api`
for OAuth and personal access tokens, so only a web sign-in can claim the web app's name.
"""
from __future__ import annotations

import json
import logging
import time
import unicodedata
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, Optional, Protocol

from pydantic import Field, ValidationError

from app import edition
from app.agent_loop_lib.core.messages import AssistantMessage, ToolMessage, UserMessage
from app.agent_loop_lib.core.types import ToolCall
from app.agent_loop_lib.events.base import AgentEvent, EventType, ToolCallStatus
from app.agent_loop_lib.hooks.middleware.decisions import PendingApproval, PreDecision
from app.agent_loop_lib.tools.executor import ToolExecutor, log_tool_call_end
from app.agents.actions.util.read_only_sql import read_only_statement
from app.agents.agent_loop import parked_turn
from app.agents.agent_loop.connection_guard import CHANGED as CONNECTION_CHANGED
from app.agents.agent_loop.connection_guard import UNREAD as CONNECTION_UNREAD
from app.agents.agent_loop.connection_guard import ConnectionGuard
from app.agents.agent_loop.connection_guard import used as connection_used
from app.agents.constants.mcp_server_constants import (
    get_mcp_tool_approval_claim_path,
    get_mcp_tool_approval_path,
    get_mcp_user_tool_rules_path,
)
from app.agents.constants.toolset_constants import get_toolset_tool_rules_path
from app.agents.mcp.models import MCPCamelModel
from app.modules.agents.privacy.ledger import (
    note_shared_sign_in,
    note_tool_finished,
    note_tool_started,
)
from app.utils.env_utils import env_bool
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event
from harness_core.tools.tags import EFFECT_TAG_KEY, TAG_SINK_NONE

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.agent_loop_lib.agent import Agent
    from app.agent_loop_lib.context.manager import ContextManager
    from app.agent_loop_lib.core.scope import RunScope
    from app.agent_loop_lib.hooks.middleware.context import (
        AgentLifecycleContext,
        ToolCallContext,
    )
    from app.agent_loop_lib.tools.base import Tool
    from app.agents.agent_loop.context import AgentContext
    from app.agents.agent_loop.mcp_tool_adapter import MCPToolAdapter
    from app.agents.mcp.tool_kind import ToolKind
    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

ENABLED_ENV = "MCP_TOOL_APPROVALS"
TOOLSET_ENABLED_ENV = "TOOLSET_TOOL_APPROVALS"
# A card saved before keeps its own `expires_at`.
APPROVAL_TTL_SECONDS = 3600
# A saved call and its claim are kept longer than they can be answered, so a late or repeated
# answer still finds the call it was about and is told what happened to it.
_RECORD_TTL_SECONDS = 86400
# The web app's `client-name`: the one client that can show an approval card.
WEB_CLIENT_NAME = "pipeshub-ai"
# How the app's answer to a card starts; the rest of the text is only for reading.
TOOL_APPROVAL_RESUME_PREFIX = "Tool approval:"
# How much of an approved call's result the model is given.
_MAX_RESULT_CHARS = 20_000
# How much of it the call's row keeps.
_MAX_PREVIEW_CHARS = 2_000
# Arguments larger than this are shown on the card as a preview only.
# The stopped turn is kept (`parked_turn`) until the card can no longer be answered.
TURN_TTL_SECONDS = APPROVAL_TTL_SECONDS + 600
# The longest a scheduled turn's ask waits for its person: a firing's longest deadline (Node's MAX_DEADLINE_S),
# which is also how long a saved call is kept past being answerable.
SCHEDULED_ASK_MAX_SECONDS = _RECORD_TTL_SECONDS
_TURN_TTL = "_tool_approval_turn_ttl"
# How the result of a call that stopped on a card starts (its row, and its result in the history).
WAITING_PREFIX = parked_turn.WAITING_PREFIX

Rule = Literal["allow", "ask", "block"]
Decision = Literal["allow", "deny"]
# Whose tool: an MCP server's, a toolset's, PipesHub's own (a platform tool such as `schedule_create`), or (for a
# restricted card) any other registered tool.
Source = Literal["mcp", "toolset", "platform", "tool"]
# Set on a call's `ToolCallContext.metadata` by a check that will ask about it on a restricted
# card: the gate then asks no card of its own for it.
RESTRICTED_CALL = "_tool_approval_restricted"
# A card shows the whole call, since an answer runs all of it; a larger one isn't asked about.
MAX_CARD_BYTES = 64 * 1024

# `context.tool_state` keys.
TOOLS_BY_PATH = "_mcp_tools_by_path"
# The toolset tools the gate checks, by path (`ApprovalTarget`s, filled by `tool_loader`).
TOOLSET_TOOLS_BY_PATH = "_toolset_tools_by_path"
# The platform tools the gate checks, by path (`ApprovalTarget`s with source `platform`).
PLATFORM_TOOLS_BY_PATH = "_platform_tools_by_path"
# MCP paths of stand-ins that never reach a server (an unconnected server's masked tools, WS-09): no rule to read.
_NO_SERVER_PATHS = "_mcp_paths_never_reaching_a_server"
MCP_PATH_PREFIX = "/mcp/"
_RULES_CACHE = "_tool_approval_rules"
_PENDING_IN_RUN = "_tool_approval_pending_id"
_STOPPED_CALL = "_tool_approval_stopped_call"
# The answer of a turn that ended waiting for approval (read by `AnswerFinalizer`).
PENDING_MESSAGE = "_tool_approval_pending_message"
_APPROVED_CALL = "_tool_approval_running"
# This request answers a card and continues the turn it stopped (read by the stream bridge).
RESUMING = "_tool_approval_resuming"
# A durable run: its kernel asks the person for an Ask call before the call reaches this gate
# (`app.harness.tool_rules`), so the gate only refuses what is blocked.
KERNEL_ASKS = "_tool_approval_kernel_asks"
_RESUME_HISTORY = "_tool_approval_resume_history"


class ToolRules(MCPCamelModel):
    tools: dict[str, Rule] = Field(default_factory=dict)


class PendingCall(MCPCamelModel):
    approval_id: str
    org_id: str
    user_id: str
    conversation_id: str
    # Calls saved before toolsets were checked are all MCP calls.
    source: Source = "mcp"
    # A personal toolset instance's rules are its owner's, so an answer may set them.
    personal: bool = False
    instance_id: str
    server_name: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # The model's id for the call: the answer becomes that call's result, on that call's row.
    tool_call_id: str = ""
    # Asked on a restricted card: its answer never becomes a rule.
    restricted: bool = False
    # Asked in a sub-agent's run: the call's row is nested in its parent's reply, so no history holds the call.
    nested: bool = False
    created_at: float
    expires_at: float


class ToolApprovalAnswer(MCPCamelModel):
    """What the app sends when a person answers an approval card."""

    approval_id: str = Field(min_length=1, max_length=64)
    decision: Decision
    # "Don't ask again for this tool": the answer becomes the person's rule for it.
    remember: bool = False
    # The history row that held the card, as the app's server found it when it bound the answer; the call runs only
    # while the history it sent still gives the model that row.
    card_row_id: Optional[str] = Field(default=None, min_length=1, max_length=64)


class Outcome(MCPCamelModel):
    """What came of an answered card: the call's row, and the result the model is given. Kept with
    the claim, so answering the same card again shows the same thing and runs nothing."""

    answer: Literal["allowed", "declined", "expired"]
    status: Literal["completed", "failed", "blocked"]
    result: str
    preview: str = ""
    summary: Optional[str] = None
    ran: bool = False
    # Why an allowed call didn't run, when the card says so: the person no longer has access to the turn it was in.
    reason: Optional[Literal["access_lost"]] = None


def enabled(source: Source = "mcp") -> bool:
    if source == "platform":
        return True
    return env_bool(TOOLSET_ENABLED_ENV if source == "toolset" else ENABLED_ENV, True)


def organization_toolset_tool_rules() -> bool:
    """Whether admins set toolset tools' rules for the organization (an edition extension point)."""
    # Imported late: edition_config imports the routes that import this module.
    from app import edition_config

    return bool(getattr(edition_config, "organization_toolset_tool_rules", False))


class McpToolRuleLayer(Protocol):
    """Rules for an MCP server's tools beyond each person's own, for everyone who uses the server. Where the
    person set a rule too, the stricter of the two wins. Where the person set none, the layer's rule replaces
    the tool's starting rule: a layer Allow pre-approves even a deleting tool, also where nobody can answer a
    card, and a layer Ask makes a deleting tool ask instead of being denied. None (the default) means the
    person's rules alone decide."""

    async def rules(self, config_service: "ConfigurationService", instance_id: str) -> ToolRules:
        """The server's rules, as `ToolRules`. Raises when they can't be read, or what is stored can't be read as
        rules: every tool of the server is then refused, never run on the person's rules alone."""
        ...

    async def forget(self, config_service: "ConfigurationService", instance_id: str) -> None:
        """Drops what is kept for a deleted server."""
        ...


def mcp_tool_rule_layer() -> McpToolRuleLayer | None:
    """The configured layer, read at call time (an extension point)."""
    from app import edition_config

    return getattr(edition_config, "mcp_tool_rule_layer", None)


def agent_credentials_admin_only() -> bool:
    """Whether only an org admin sets a service account agent's own credentials and changes its
    tools (an edition extension point): everyone who uses the agent acts with them. An edition that does
    not say is admin-only."""
    from app import edition_config

    return bool(getattr(edition_config, "agent_credentials_admin_only", True))


@dataclass(frozen=True)
class ApprovalTarget:
    """A tool the gate checks: where its rule is kept, what it does to data, and the tool itself."""

    source: Source
    instance_id: str
    # The rule's key: the server's own name for an MCP tool, the toolset's for a toolset tool.
    tool_name: str
    # The MCP server's or the toolset instance's name, as people know it.
    owner: str
    kind: ToolKind
    tool: Tool
    title: Optional[str] = None
    # A personal toolset instance: its rules are the person's own, as an MCP server's are.
    personal: bool = False
    # Whose starting rules apply where nobody set one, when not its source's own. An API action's
    # operation is any REST call an admin picked from a spec, so it starts like an MCP tool.
    defaults: Source | None = None
    # Why a call cannot succeed, checked before any card (a platform tool's own pre-card checks): such a call is
    # refused to the model without asking anyone. None: the call may be asked about.
    refuses: Callable[[dict[str, Any]], Optional[str]] | None = None
    # The card's details about the thing a call changes, read before asking (a schedule's current values), or why the
    # call cannot succeed (it is gone, or changed since the model read it), which is refused without asking.
    reads: Callable[[dict[str, Any]], Awaitable[tuple[Optional[dict[str, Any]], Optional[str]]]] | None = None
    # The tool's id on the card (`pipeshub@schedules/create`), so the app picks a card by it, never by a name.
    tool_id: Optional[str] = None
    # The app's one loaded connection, where a write may have to ask which connection it goes to.
    connection: Optional["ConnectionGuard"] = None

    def names_its_connection(self, kind: ToolKind) -> bool:
        """Whether a call of this kind waits for the person to see which connection it goes to."""
        return kind != "read" and self.connection is not None and self.connection.must_ask

    @property
    def own_rules(self) -> bool:
        return self.source == "mcp" or self.personal


def _mcp_target(adapter: "MCPToolAdapter") -> ApprovalTarget:
    title = (adapter.tool_info.annotations or {}).get("title")
    return ApprovalTarget(
        source="mcp", instance_id=adapter.instance_id, tool_name=adapter.raw_name,
        owner=adapter.server.display_name, kind=adapter.kind, tool=adapter,
        title=title if isinstance(title, str) else None,
    )


def sql_keeps_its_kind(sql: str) -> bool:
    """Whether a statement is one plain read, by the same test the SQL tools use to run it read-only
    (`read_only_statement`). Anything else, such as INSERT, UPDATE, DELETE, DROP, more than one
    statement, a call to a function that acts on the server, or text that can't be read this way,
    needs a person's approval."""
    return isinstance(sql, str) and read_only_statement(sql)[0] is not None


# Docs batch requests that only add or restyle content. Anything else, a delete, a named-range
# replace (which drops every range after the first), accepting or rejecting a suggestion, or a
# request type added to the API later, counts as a call that can't be undone.
_DOCS_ADDING_REQUESTS = frozenset({
    "insertText", "insertInlineImage", "insertTable", "insertTableRow", "insertTableColumn",
    "insertPageBreak", "insertSectionBreak", "insertPerson", "addDocumentTab",
    "createParagraphBullets", "createNamedRange", "createHeader", "createFooter", "createFootnote",
    "updateTextStyle", "updateParagraphStyle", "updateTableColumnProperties", "updateTableCellStyle",
    "updateTableRowStyle", "updateDocumentStyle", "updateSectionStyle", "updateDocumentTabProperties",
    "pinTableHeaderRows", "mergeTableCells", "unmergeTableCells",
})


def _docs_request_keeps_its_kind(request: Any) -> bool:  # noqa: ANN401
    if not isinstance(request, dict) or len(request) != 1:
        return False
    (name, body), = request.items()
    if name == "replaceAllText":
        # The same change replace_text makes; an empty replacement or a regex match can wipe text.
        if not isinstance(body, dict):
            return False
        contains = body.get("containsText")
        replacement = body.get("replaceText")
        return (
            isinstance(replacement, str) and replacement != ""
            and isinstance(contains, dict) and contains.get("searchByRegex") is not True
        )
    return name in _DOCS_ADDING_REQUESTS


def docs_requests_keep_their_kind(requests: Any) -> bool:  # noqa: ANN401
    """Whether a Google Docs batch update only adds or restyles content. Any other request, or
    requests that aren't a list of request objects, count as a call that can't be undone."""
    return isinstance(requests, list) and bool(requests) and all(map(_docs_request_keeps_its_kind, requests))


# Tools whose one call can do more than the tool's kind says: the argument that decides, and the
# check that it doesn't. A call that fails the check counts as destructive.
_CALL_CHECKS: dict[str, tuple[str, Callable[[Any], bool]]] = {
    "/tools/mariadb/execute_query": ("query", sql_keeps_its_kind),
    "/tools/redshift/execute_query": ("query", sql_keeps_its_kind),
    "/tools/docs/batch_update_document": ("requests", docs_requests_keep_their_kind),
}


def call_kind(target: "ApprovalTarget", tool_path: str, arguments: Any) -> ToolKind:  # noqa: ANN401
    """What this one call does to data: the tool's kind, unless this call can't be undone."""
    check = _CALL_CHECKS.get(tool_path)
    if check is None or target.kind == "destructive":
        return target.kind
    field, keeps_its_kind = check
    value = arguments.get(field) if isinstance(arguments, dict) else None
    return target.kind if keeps_its_kind(value) else "destructive"


@dataclass(frozen=True)
class Verdict:
    rule: Rule
    # Why, for a Block: what the model (and so the person) is told; `layer` on an Ask the layer's rule makes.
    reason: str = ""


# An MCP tool comes from a third-party server; a toolset tool is one of PipesHub's own integrations,
# set up for the organization, so its writes run and only a deleting call waits for a person.
_STARTING_RULES: dict[Source, dict[str, Rule]] = {
    "mcp": {"read": "allow", "write": "ask", "destructive": "block"},
    "toolset": {"read": "allow", "write": "allow", "destructive": "ask"},
    # Nobody sets a rule for a platform tool: each call that acts asks.
    "platform": {"read": "allow", "write": "ask", "destructive": "ask"},
}


def starting_rule(*, kind: ToolKind, source: Source) -> Rule:
    """A tool's rule where nobody set one."""
    return _STARTING_RULES[source][kind]


_STRICTNESS: dict[Rule, int] = {"allow": 0, "ask": 1, "block": 2}


def decide(
    *, own: Optional[Rule], kind: ToolKind, source: Source, watched: bool, approved_call: bool = False,
    enabled_on_project: bool = False, layer: Optional[Rule] = None,
) -> Verdict:
    """The rule for one call. `layer`: the extra layer's rule for the tool, if any. With `own` set too,
    the stricter of the two wins; without, it replaces the tool's starting rule (a layer Allow runs even a
    deleting tool unasked). `approved_call`: this is the call a person just approved (it runs
    unless something now blocks it). `enabled_on_project`: a project chat, where only the tools
    the project enables are loaded; there a tool nobody set a rule for that would start at Block
    asks instead, since enabling it on the project is a request to be able to use it. A Block
    someone set still blocks, and an unwatched run still can't ask."""
    set_rule = max((r for r in (layer, own) if r), key=_STRICTNESS.__getitem__, default=None)
    effective = set_rule or starting_rule(kind=kind, source=source)
    if set_rule is None and effective == "block" and enabled_on_project:
        effective = "ask"
    if effective == "block":
        return Verdict("block", "layer" if layer == "block" else "own" if set_rule else "default")
    if effective == "allow" or approved_call:
        return Verdict("allow")
    if not watched:
        return Verdict("block", "unattended")
    return Verdict("ask", "layer" if layer == "ask" else "")


def watched(context: "AgentContext") -> bool:
    """Whether someone can answer an approval card in this run."""
    return bool(
        context.client_name == WEB_CLIENT_NAME and context.chat_streaming
        and context.conversation_id and not context.is_service_account
    )


def answered_later_until(context: "AgentContext") -> Optional[float]:
    """Until when (epoch s) an ask in a turn a schedule fired waits for its person (ADR-SCH-02 D4): the firing's
    deadline, capped at `SCHEDULED_ASK_MAX_SECONDS`. None for any other turn, or a deadline already past. The marks
    grant nothing: the call still runs only on the person's own answer, in their own request."""
    deadline = context.ask_deadline
    if not context.schedule_firing_id or deadline is None:
        return None
    if not context.conversation_id or context.is_service_account:
        return None
    now = time.time()
    until = min(deadline, now + SCHEDULED_ASK_MAX_SECONDS)
    return until if until > now else None


def can_ask(context: "AgentContext") -> bool:
    """Whether an Ask in this run can be answered: now, by someone watching, or later, in a scheduled turn."""
    return watched(context) or answered_later_until(context) is not None


# ---------------------------------------------------------------------------
# Stores
# ---------------------------------------------------------------------------

async def _read(config_service: "ConfigurationService", key: str) -> Any:  # noqa: ANN401
    # A store that can't be read must not look like "no rules": that would drop every Block.
    return await config_service.get_config(key, default=None, use_cache=False, raise_on_error=True, keep_in_cache=False)


async def _write(config_service: "ConfigurationService", key: str, value: dict[str, Any], *, ttl_seconds: Optional[int] = None) -> bool:
    if ttl_seconds is None:
        # A rule record has no lifetime and is saved again whenever it changes; the build decides how (app.edition).
        return await edition.save_config_record(config_service, key, value)
    return bool(await config_service.set_config(key, value, ttl_seconds=ttl_seconds, keep_in_cache=False))


def _model(model: type, raw: Any) -> Any:  # noqa: ANN401
    try:
        return model.model_validate(raw) if isinstance(raw, dict) else model()
    except ValidationError:
        log_event(logger, "tool_approval.record_malformed", level=logging.WARNING, record=model.__name__)
        return model()


async def load_own_rules(config_service: "ConfigurationService", *, user_id: str, instance_id: str) -> ToolRules:
    return _model(ToolRules, await _read(config_service, get_mcp_user_tool_rules_path(user_id, instance_id)))


async def save_own_rules(config_service: "ConfigurationService", rules: ToolRules, *, user_id: str, instance_id: str) -> bool:
    return await _write(config_service, get_mcp_user_tool_rules_path(user_id, instance_id), rules.model_dump(by_alias=True))


async def load_instance_rules(config_service: "ConfigurationService", *, instance_id: str) -> ToolRules:
    return _model(ToolRules, await _read(config_service, get_toolset_tool_rules_path(instance_id)))


async def save_instance_rules(config_service: "ConfigurationService", rules: ToolRules, *, instance_id: str) -> bool:
    return await _write(config_service, get_toolset_tool_rules_path(instance_id), rules.model_dump(by_alias=True))


@dataclass
class Claim:
    """`claimed`: this answer is the one that settles the call. `used`: an earlier answer did
    (`outcome` is what came of it, once it is known). `expired`: too late to run it. `unknown`:
    no such call for this person in this conversation."""

    status: Literal["claimed", "used", "expired", "unknown"]
    pending: Optional[PendingCall] = None
    outcome: Optional[Outcome] = None
    # Why an answer is `unknown`, for the log only (not part of what the claim is).
    reason: Literal["", "not_found", "other_user", "other_conversation"] = field(default="", compare=False)


async def claim_pending(
    config_service: "ConfigurationService", approval_id: str, *, org_id: str, user_id: str, conversation_id: Optional[str],
) -> Claim:
    """Claims the saved call for this answer. Claiming makes it used: two answers to the same card
    settle it once. A store failure raises, and nothing is claimed."""
    raw = await _read(config_service, get_mcp_tool_approval_path(approval_id))
    try:
        pending = PendingCall.model_validate(raw) if isinstance(raw, dict) else None
    except ValidationError:
        pending = None
    if pending is None:
        return Claim("unknown", reason="not_found")
    if (pending.org_id, pending.user_id) != (org_id, user_id):
        return Claim("unknown", reason="other_user")
    if pending.conversation_id != (conversation_id or ""):
        return Claim("unknown", reason="other_conversation")
    claim_path = get_mcp_tool_approval_claim_path(approval_id)
    earlier = await _read(config_service, claim_path)
    if isinstance(earlier, dict):
        return Claim("used", pending, _outcome_of(earlier))
    if pending.expires_at <= time.time():
        return Claim("expired", pending)
    if not await config_service.create_config_if_absent(claim_path, {"claimedAt": time.time()}, ttl_seconds=_RECORD_TTL_SECONDS):
        return Claim("used", pending, _outcome_of(await _read(config_service, claim_path)))
    return Claim("claimed", pending)


async def expire_claims(config_service: "ConfigurationService", approval_ids: list[str]) -> None:
    """Settles saved calls as expired, so no later answer runs them: the cards they belong to showed a deleted
    record's text and were cleared. A call already answered keeps its outcome. A store failure raises."""
    record = {
        "claimedAt": time.time(),
        "outcome": Outcome(
            answer="expired", status="blocked", result="The approval request expired.",
            preview="The approval request expired.",
        ).model_dump(by_alias=True),
    }
    for approval_id in dict.fromkeys(a for a in approval_ids if isinstance(a, str) and a):
        await config_service.create_config_if_absent(
            get_mcp_tool_approval_claim_path(approval_id), record, ttl_seconds=_RECORD_TTL_SECONDS,
        )


def _outcome_of(raw: Any) -> Optional[Outcome]:  # noqa: ANN401
    try:
        return Outcome.model_validate(raw["outcome"]) if isinstance(raw, dict) and isinstance(raw.get("outcome"), dict) else None
    except ValidationError:
        return None


async def _keep_outcome(config_service: "ConfigurationService", approval_id: str, outcome: Outcome) -> None:
    try:
        kept = await _write(
            config_service, get_mcp_tool_approval_claim_path(approval_id),
            {"claimedAt": time.time(), "outcome": outcome.model_dump(by_alias=True)}, ttl_seconds=_RECORD_TTL_SECONDS,
        )
    except Exception as e:
        log_failure(logger, "tool_approval.outcome_not_kept", e, approval_id=approval_id)
        return
    if not kept:
        log_event(
            logger, "tool_approval.outcome_not_kept", level=logging.WARNING, approval_id=approval_id, error_class="unavailable",
        )


# ---------------------------------------------------------------------------
# The gate (PreToolUse)
# ---------------------------------------------------------------------------

def never_reaches_a_server(context: "AgentContext", path: str) -> None:
    """Marks an MCP path whose tool answers without calling its server, so the gate has no rule to check."""
    context.tool_state.setdefault(_NO_SERVER_PATHS, set()).add(path)


def unresolved_mcp_call(context: "AgentContext", path: str) -> bool:
    """A call to an MCP tool whose server and rules the gate cannot find (GATE-FAILOPEN-1). It is refused: run
    unchecked, a person's Block or a write's starting Ask would be skipped."""
    return (
        enabled("mcp")
        and path.startswith(MCP_PATH_PREFIX)
        and path not in context.tool_state.get(TOOLS_BY_PATH, {})
        and path not in context.tool_state.get(_NO_SERVER_PATHS, set())
    )


def unresolved_message(path: str) -> str:
    tool = path.rsplit("/", 1)[-1]
    return (
        f"{tool} couldn't be checked against the tool approval rules, so it wasn't run. "
        "Tell the user it may need to be connected again."
    )


def _known_target(context: "AgentContext", path: str) -> Optional[ApprovalTarget]:
    """The connected or platform tool a call is for, whether or not its approvals are turned on."""
    adapter: Optional[MCPToolAdapter] = context.tool_state.get(TOOLS_BY_PATH, {}).get(path)
    if adapter is not None:
        return _mcp_target(adapter)
    platform: Optional[ApprovalTarget] = context.tool_state.get(PLATFORM_TOOLS_BY_PATH, {}).get(path)
    return platform or context.tool_state.get(TOOLSET_TOOLS_BY_PATH, {}).get(path)


def _target(context: "AgentContext", path: str) -> Optional[ApprovalTarget]:
    """The tool a call is for, when the gate checks that kind of tool."""
    target = _known_target(context, path)
    return target if target is not None and enabled(target.source) else None


# PipesHub's own tools whose write or code stays with the answer: the files it makes for the chat, a database query
# (it only reads, and saves its rows as a file of the chat) and packages for the sandbox. The API keeps the same list
# for durable runs (`STAYS_IN_CHAT_TOOLS` in the harness's `started-actions.ts`).
_STAYS_IN_CHAT_PATHS = frozenset({
    "/tools/artifacts/save_artifact",
    "/tools/artifacts/update_artifact",
    "/tools/artifacts/promote_artifact",
    "/tools/image_generator/generate_image",
    "/dynamic/sql/execute_sql_query",
    "/toolsets/coding_sandbox/install_packages",
})


def acts_outside_chat(context: "AgentContext", ctx: "ToolCallContext") -> bool:
    """Whether this call changes something outside the chat, so that answering again could change it twice.

    A connected tool by what the call does to data; one that doesn't say counts as a change, as its rule does. One of
    PipesHub's own by its declared effect: a write, or code that isn't kept off the network."""
    target = _known_target(context, ctx.tool_path)
    if target is not None:
        check = _CALL_CHECKS.get(ctx.tool_path)
        if check is not None and check[1] is sql_keeps_its_kind and sql_keeps_its_kind(ctx.tool_input.get(check[0], "")):
            return False
        return call_kind(target, ctx.tool_path, ctx.tool_input) != "read"
    if ctx.tool_path in _STAYS_IN_CHAT_PATHS:
        return False
    effects = {tag.value for tag in ctx.tags if tag.key == EFFECT_TAG_KEY}
    return "write" in effects or ("execute" in effects and TAG_SINK_NONE not in ctx.tags)


async def _tell_allowed(context: "AgentContext", ctx: "ToolCallContext") -> None:
    """Says that a call which acts outside the chat is about to run, so its reply isn't generated again: nobody may
    have been asked about it. A durable run journals this itself, and the call on an answered card (which has no
    scope) is told as approved when it starts."""
    if (
        ctx.decision == PreDecision.ALLOW
        and ctx.scope is not None
        and not context.tool_state.get(KERNEL_ASKS)
        and not ctx.metadata.get(RESTRICTED_CALL)
        and acts_outside_chat(context, ctx)
    ):
        call = ctx.scope.call
        await _emit(ctx.scope.turn.run, EventType.TOOL_CALL_ALLOWED, {"tool": call.name, "tool_call_id": call.id})


@dataclass(frozen=True)
class _ApprovedCall:
    """The call on the card this request answers, while the answer runs it: the tool's path and the
    arguments the person saw."""

    tool_path: str
    arguments: str


def _arguments_key(arguments: object) -> str:
    return json.dumps(arguments, sort_keys=True, default=str, ensure_ascii=False, separators=(",", ":"))


# A built-in tool has no server to name on its card: what it does, in words, by its path. The web app knows
# them too, to translate them (`BUILT_IN_TOOLS`, `frontend/app/(main)/chat/tool-approval.ts`).
_BUILT_IN_WORDS: dict[str, str] = {
    "/dynamic/dynamic/fetch_url": "Open a web page",
    "/toolsets/coding_sandbox/run_code": "Run code",
    "/toolsets/coding_sandbox/install_packages": "Install code packages",
}


def _built_in_words(tool_path: str, name: str) -> str:
    """Without words of its own, a tool's name as it reads, less the group it is called under."""
    return _BUILT_IN_WORDS.get(tool_path) or name.rsplit("__", 1)[-1].replace("_", " ").strip().capitalize() or name


def call_target(context: "AgentContext", tool_path: str, tool: "Tool | None", name: str) -> ApprovalTarget:
    """What a restricted card is asked about: the call's MCP server or toolset when it has one
    (whatever its own approvals setting), else the registered tool `name` itself."""
    adapter: Optional[MCPToolAdapter] = context.tool_state.get(TOOLS_BY_PATH, {}).get(tool_path)
    if adapter is not None:
        return _mcp_target(adapter)
    target: Optional[ApprovalTarget] = context.tool_state.get(TOOLSET_TOOLS_BY_PATH, {}).get(tool_path)
    if target is not None:
        return target
    words = _built_in_words(tool_path, name)
    return ApprovalTarget(
        source="tool", instance_id="", tool_name=name, owner=words, kind="write", tool=tool, title=words,  # type: ignore[arg-type]
    )


def is_approved_call(context: "AgentContext", ctx: "ToolCallContext") -> bool:
    """Whether `ctx` is the call a person just approved on its card, as they saw it: the same tool
    with the same arguments, while their answer runs it. A later call, or one whose arguments changed
    on the way to the tool, is judged as if no card had been answered."""
    approved = context.tool_state.get(_APPROVED_CALL)
    return (
        isinstance(approved, _ApprovedCall)
        and ctx.tool_path == approved.tool_path
        and _arguments_key(ctx.tool_input) == approved.arguments
    )


@dataclass
class _InstanceRules:
    rules: ToolRules
    # The rules couldn't be read: every tool of the instance is refused, and nothing is saved.
    unavailable: bool = False
    # The extra layer's rules for an MCP server (`McpToolRuleLayer`); never saved from here.
    layer: ToolRules = field(default_factory=ToolRules)


async def _is_own(context: "AgentContext", instance_id: str) -> bool:
    """Whether the instance is this person's own. ``personal`` alone doesn't prove it: it is also set when the owner
    couldn't be read, and an organization's instance may still have rules stored that no longer apply."""
    from app.agents.toolset_store import get_personal_instance

    return await get_personal_instance(context.config_service, context.org_id, context.user_id, instance_id) is not None


async def _rules_for(context: "AgentContext", source: Source, instance_id: str, *, personal: bool = False) -> _InstanceRules:
    """Read once per request and instance; an answer to a card updates it in place."""
    cache: dict[tuple[str, str], _InstanceRules] = context.tool_state.setdefault(_RULES_CACHE, {})
    key = (source, instance_id)
    if key not in cache:
        held = ToolRules()
        try:
            if source == "platform":
                # No rule, the org's included, can answer a platform tool's call (ADR-SCH-01 D2).
                rules = ToolRules()
            elif source == "mcp":
                rules = await load_own_rules(context.config_service, user_id=context.user_id, instance_id=instance_id)
                # Not through `_model`: what the layer can't read must raise (fail closed), not read as no rules.
                extra = mcp_tool_rule_layer()
                if extra is not None:
                    held = await extra.rules(context.config_service, instance_id)
                    if not isinstance(held, ToolRules):
                        raise TypeError("mcp_tool_rule_layer.rules returned no ToolRules")
            elif instance_id and (organization_toolset_tool_rules() or personal and await _is_own(context, instance_id)):
                # A personal instance's rules are its owner's, in every edition.
                rules = await load_instance_rules(context.config_service, instance_id=instance_id)
            else:
                # Without organization rules, or for a toolset whose instance couldn't be told
                # apart, every tool starts from what it does to data.
                rules = ToolRules()
        except Exception as e:
            # Once per request and instance (cached); each refused call's tool_call.end says deny_reason=rules_unavailable.
            log_failure(logger, "tool_approval.rules_unavailable", e, source=source)
            cache[key] = _InstanceRules(ToolRules(), unavailable=True)
        else:
            cache[key] = _InstanceRules(rules, layer=held)
    return cache[key]


def _blocked_message(reason: str, target: ApprovalTarget) -> str:
    tool, owner = target.tool_name, target.owner
    if reason == "layer":
        return (
            f"{tool} on {owner} is blocked in the organization's tool approval rules, so it wasn't run. "
            "Tell the user an admin can change its rule."
        )
    # An MCP tool's and a personal toolset's rules are the person's own; an org toolset's are the
    # organization's, set by an admin.
    whose, who = ("the user's", "they") if target.own_rules else ("the organization's", "an admin")
    if reason == "unattended":
        can_pre_approve = target.source == "toolset" and not target.personal and organization_toolset_tool_rules()
        return (
            f"{tool} on {owner} needs someone to approve it in the PipesHub app, so it wasn't run here. "
            "Tell the user what you wanted to do"
            + (", and that an admin can pre-approve it." if can_pre_approve else ".")
        )
    if reason == "default":
        # Without organization rules nobody can change an org instance's rule (an API action's).
        can_change = target.own_rules or organization_toolset_tool_rules()
        return (
            f"{tool} on {owner} can delete data, so it's denied unless {whose} tool approval rules allow it. "
            + (f"It wasn't run. Tell the user {who} can change its rule to run it." if can_change
               else f"It wasn't run. Tell the user to do it in {owner} itself.")
        )
    return f"{tool} on {owner} is blocked in {whose} tool approval rules, so it wasn't run."


# Kept as they are on the card: line breaks and tabs.
_SHOWN_CONTROLS = frozenset("\n\r\t")


def _shown_text(text: str) -> str:
    """`text` with every character a person can't see written out as `\\u{XXXX}`: format and control
    characters (zero-width, bidirectional overrides, tags) and private-use ones. A backslash that would read as the
    start of such an escape is written out too, so two different texts are never shown as the same one."""
    text = text.replace("\\u{", "\\u{005C}u{")
    return "".join(
        f"\\u{{{ord(ch):04X}}}"
        if ch not in _SHOWN_CONTROLS and unicodedata.category(ch) in ("Cf", "Cc", "Co", "Cs")
        else ch
        for ch in text
    )


def shown_value(value: Any) -> Any:  # noqa: ANN401
    """A JSON-like value as a card shows it: every string through `_shown_text`."""
    if isinstance(value, str):
        return _shown_text(value)
    if isinstance(value, dict):
        return {_shown_text(str(k)): shown_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [shown_value(v) for v in value]
    return value


def card_too_large(arguments: dict[str, Any]) -> bool:
    return len(json.dumps(arguments, default=str, ensure_ascii=False).encode()) > MAX_CARD_BYTES


def _deny_too_large(ctx: "ToolCallContext", target: ApprovalTarget) -> None:
    ctx.deny(
        f"{target.tool_name} on {target.owner} wasn't run: what it would send is too large to show the user "
        "in full for approval. Tell the user what you wanted to send.",
        code="restricted_card_too_large",
    )


# `Verdict.reason` -> the `deny_reason` on the call's tool_call.end.
_DENY_CODE = {"own": "rule", "layer": "rule", "default": "default_rule", "unattended": "unattended",
              "connection_unseen": "connection_unseen", "connection_changed": "connection_changed",
              "connection_unread": "connection_unread"}


def approval_gate(context: "AgentContext") -> Any:  # noqa: ANN401
    """PreToolUse middleware. It asks only once the middleware after it have passed the call, so
    a call one of them denies never leaves a card waiting, whatever order they were added in."""

    async def _gate(ctx: "ToolCallContext", next_fn: Any) -> None:  # noqa: ANN401
        await _decide_call(ctx, next_fn)
        await _tell_allowed(context, ctx)
        await _keep_connection(context, ctx)

    async def _decide_call(ctx: "ToolCallContext", next_fn: Any) -> None:  # noqa: ANN401
        target = _target(context, ctx.tool_path)
        if target is None:
            if unresolved_mcp_call(context, ctx.tool_path):
                ctx.deny(unresolved_message(ctx.tool_path))
            await next_fn()
            return
        target = replace(target, kind=call_kind(target, ctx.tool_path, ctx.tool_input))
        approved_call = bool(context.tool_state.get(KERNEL_ASKS)) or is_approved_call(context, ctx)
        problem = None if approved_call or target.refuses is None else target.refuses(dict(ctx.tool_input))
        shown: Optional[dict[str, Any]] = None
        if problem is None and not approved_call and target.reads is not None:
            shown, problem = await target.reads(dict(ctx.tool_input))
        if problem is not None:
            # A call that cannot succeed is refused as it is: nobody is asked about it.
            ctx.deny(problem, code="invalid_call")
            await next_fn()
            return
        rules = await _rules_for(context, target.source, target.instance_id, personal=target.personal)
        if rules.unavailable:
            ctx.deny(
                f"The approval rules for {target.tool_name} on {target.owner} couldn't be checked, "
                "so it wasn't run. Tell the user to try again in a moment.",
                code="rules_unavailable",
            )
            await next_fn()
            return
        verdict = decide(
            own=rules.rules.tools.get(target.tool_name),
            layer=rules.layer.tools.get(target.tool_name),
            kind=target.kind,
            source=target.defaults or target.source,
            watched=can_ask(context),
            approved_call=approved_call,
            enabled_on_project=context.project_tools_selected,
        )
        # Which connection a write goes to stands over any Allow: a person's, an instance's or the kind's default.
        if verdict.rule == "allow" and not approved_call and target.names_its_connection(target.kind):
            verdict = Verdict("ask") if can_ask(context) else Verdict("block", "connection_unseen")
        refusal = connection_refusal(target, target.kind)
        if refusal is not None:
            verdict = Verdict("block", refusal[0])
        if verdict.rule == "block":
            message = (
                f"{target.tool_name} wasn't run: it would change data through the “{target.owner}” connection, which "
                "someone has to confirm, and no one can here. Tell the user to run it in the PipesHub app."
                if verdict.reason == "connection_unseen"
                else refusal[1] if refusal is not None else _blocked_message(verdict.reason, target)
            )
            ctx.deny(message, code=_DENY_CODE.get(verdict.reason, verdict.reason))
        await next_fn()
        # A restricted card asks about this call instead, and stands over any Allow.
        if verdict.rule == "ask" and ctx.decision != PreDecision.DENY and not ctx.metadata.get(RESTRICTED_CALL):
            await _ask(context, ctx, target, shown=shown, layer_ask=verdict.reason == "layer")

    return _gate


def connection_refusal(target: ApprovalTarget, kind: ToolKind) -> Optional[tuple[str, str]]:
    """The reason and the sentence that refuse a scheduled run's write on another connection than the schedule's."""
    reason = target.connection.refusal if kind != "read" and target.connection is not None else None
    if reason is None:
        return None
    if reason == CONNECTION_UNREAD:
        return reason, (
            f"{target.tool_name} wasn't run: the connection this schedule writes through couldn't be checked. "
            "Tell the user to try again in a moment."
        )
    return reason, _held_elsewhere(target)


def _held_elsewhere(target: ApprovalTarget) -> str:
    return (
        f"{target.tool_name} wasn't run: this schedule writes through another connection of this app, not "
        f"“{target.owner}”, and that one can't be used now. Tell the user to sign in to it again, or to make a new "
        "schedule."
    )


async def _keep_connection(context: "AgentContext", ctx: "ToolCallContext") -> None:
    """Remembers the connection a call that is about to run goes to. A call still waiting for its card is not one."""
    target = _target(context, ctx.tool_path)
    if target is None or target.connection is None or ctx.decision == PreDecision.DENY:
        return
    if context.tool_state.get(_STOPPED_CALL) == getattr(getattr(ctx.scope, "call", None), "id", ""):
        return
    kind = call_kind(target, ctx.tool_path, ctx.tool_input)
    # A card of a schedule's conversation, answered: Node has kept the connection the person allowed and says what the
    # schedule holds (`answeredConnectionHeaders`). Another card of that conversation may name another one.
    held = (context.tool_state.get("held_connections") or {}).get(target.connection.app)
    if kind != "read" and held is not None and held != target.connection.instance_id and is_approved_call(context, ctx):
        ctx.deny(_held_elsewhere(target), code=CONNECTION_CHANGED)
        return
    if not await connection_used(context, target.connection, write=kind != "read"):
        refusal = connection_refusal(target, kind)
        if refusal is not None:
            ctx.deny(refusal[1], code=refusal[0])


async def ask_restricted(
    context: "AgentContext", ctx: "ToolCallContext", target: ApprovalTarget, *, card: dict[str, Any],
) -> None:
    """Holds the call on a restricted card: the whole payload, characters nobody can see written out,
    `card`'s fields, and no "Don't ask again". A payload too large to show is refused instead."""
    await _ask(context, ctx, target, restricted=card)


async def _ask(
    context: "AgentContext", ctx: "ToolCallContext", target: ApprovalTarget, *,
    restricted: Optional[dict[str, Any]] = None, shown: Optional[dict[str, Any]] = None, layer_ask: bool = False,
) -> None:
    tool_name, server = target.tool_name, target.owner
    if card_too_large(ctx.tool_input):
        _deny_too_large(ctx, target)
        return
    if context.tool_state.get(_APPROVED_CALL) is not None:
        # Only the approved call runs while its answer runs it; held again here, it isn't what the card showed.
        ctx.deny(
            f"{tool_name} on {server} wasn't run: it changed after the user approved it. "
            "If it's still needed, call the tool again to ask the user for this one.",
            code="approved_call_changed",
        )
        return
    if context.tool_state.get(_PENDING_IN_RUN):
        # The model reads this when the answer to the other card resumes the turn: it must ask again
        # then, or the action is silently dropped.
        ctx.deny(
            "Not run yet: only one action can wait for the user's approval at a time, and another one is waiting. "
            f"After the user answers it, call {tool_name} again with the same arguments to ask for this one.",
            code="approval_busy",
        )
        return
    now = time.time()
    # Nobody watching here means a scheduled turn (the gate asks only where an answer can come): its ask waits.
    later = None if watched(context) else answered_later_until(context)
    expires_at = later if later is not None else now + APPROVAL_TTL_SECONDS
    record_ttl = _RECORD_TTL_SECONDS if later is None else int(later - now) + _RECORD_TTL_SECONDS
    context.tool_state[_TURN_TTL] = TURN_TTL_SECONDS if later is None else int(later - now) + 600
    call = getattr(ctx.scope, "call", None)
    pending = PendingCall(
        approval_id=uuid.uuid4().hex, org_id=context.org_id, user_id=context.user_id,
        conversation_id=context.conversation_id or "", source=target.source, personal=target.personal,
        instance_id=target.instance_id,
        server_name=server, tool_name=tool_name, arguments=dict(ctx.tool_input), tool_call_id=getattr(call, "id", None) or "",
        restricted=restricted is not None, nested=ctx.scope is not None and ctx.scope.turn.run.identity.parent_run_id is not None,
        created_at=now, expires_at=expires_at,
    )
    # Taken before the write is awaited: calls in one wave run concurrently.
    context.tool_state[_PENDING_IN_RUN] = pending.approval_id
    context.tool_state[_STOPPED_CALL] = pending.tool_call_id
    try:
        saved = await _write(
            context.config_service, get_mcp_tool_approval_path(pending.approval_id),
            pending.model_dump(by_alias=True), ttl_seconds=record_ttl,
        )
    except Exception as e:
        log_failure(
            logger, "tool_approval.requested", e, outcome="failure", reason="not_saved", approval_id=pending.approval_id,
        )
        saved = None
    else:
        if not saved:
            log_event(
                logger, "tool_approval.requested", level=logging.WARNING, outcome="failure", reason="not_saved",
                error_class="unavailable", approval_id=pending.approval_id,
            )
    if not saved:
        context.tool_state.pop(_PENDING_IN_RUN, None)
        ctx.deny(
            f"{tool_name} on {server} needs approval, and the approval couldn't be saved, so it wasn't run.",
            code="approval_not_saved",
        )
        return
    asked = f"“{server}”" if target.source == "tool" else f"{tool_name} on {server}"
    message = f"{WAITING_PREFIX} {asked}."
    context.tool_state[PENDING_MESSAGE] = message
    card_arguments = {"arguments": shown_value(pending.arguments)}
    if restricted is not None:
        card_arguments = {**card_arguments, "restricted": True, **restricted}
    ctx.ask_later(PendingApproval(
        message=message,
        details={
            # First, so nothing it holds can stand in for the approval's own fields.
            **(shown or {}),
            "approvalId": pending.approval_id, "instanceId": target.instance_id, "serverName": server,
            "toolName": tool_name, "toolTitle": target.title, "readOnly": target.kind == "read", "kind": target.kind,
            # "Don't ask again" sets the person's own rule; an org toolset's rules are the admin's, and the
            # person's Allow can't lift a layer's Ask. A restricted card is about this call's content, which no
            # rule can approve ahead of time. No saved rule answers which connection a write goes to either.
            "canRemember": target.own_rules and restricted is None and not layer_ask
            and not target.names_its_connection(target.kind),
            "expiresAt": int(pending.expires_at * 1000), **card_arguments,
            "source": target.source, **({"toolId": target.tool_id} if target.tool_id else {}),
        },
    ))
    # The executor binds the call's tool, tool_call_id and server/toolset id; the arguments are never logged.
    log_event(
        logger, "tool_approval.requested", outcome="success", approval_id=pending.approval_id,
        source=target.source, kind=target.kind, personal=target.personal, restricted=restricted is not None,
        later=later is not None,
    )


# ---------------------------------------------------------------------------
# The answer: the stopped turn carries on from the call
# ---------------------------------------------------------------------------

def is_resume_query(text: Optional[str]) -> bool:
    return isinstance(text, str) and text.lstrip().startswith(TOOL_APPROVAL_RESUME_PREFIX)


def begin_resume(context: "AgentContext", query: Optional[str]) -> bool:
    """Whether this request answers an approval card, and so continues the turn that stopped on
    it rather than starting a new one: the app's answer text, the answer itself, and someone
    watching. Anything else is an ordinary message."""
    if context.tool_approval is None or not is_resume_query(query) or not watched(context):
        return False
    context.tool_state[RESUMING] = True
    return True


def hold_history(context: "AgentContext", agent: "Agent") -> None:
    """The conversation the answer is bound into, once the factory has loaded it."""
    if context.tool_state.get(RESUMING):
        context.tool_state[_RESUME_HISTORY] = agent.context


def resume_parked_call(context: "AgentContext") -> Any:  # noqa: ANN401
    """PRE_AGENT middleware of a request that answers an approval card: settles the stopped call
    (runs it when the person allowed it) and makes what happened that call's result, on the call's
    own row. PRE_AGENT, not the first turn: a loop may add its own message (a plan request) before
    that turn, and the result must follow the call, not that message."""

    async def _middleware(ctx: "AgentLifecycleContext", next_fn: Any) -> None:  # noqa: ANN401
        if ctx.scope is None or ctx.scope.identity.parent_run_id:
            await next_fn()
            return
        history: Optional[ContextManager] = context.tool_state.pop(_RESUME_HISTORY, None)
        answer, context.tool_approval = context.tool_approval, None
        if history is None or answer is None:
            if answer is not None:
                # Not the app's answer text, or nobody watching: an ordinary message, and the answer is dropped.
                log_event(
                    logger, "tool_approval.answered", approval_id=answer.approval_id, decision="ignored",
                    reason="not_resumable",
                )
            await next_fn()
            return
        settled = await _settle(context, ctx.scope, answer)
        # A turn the history no longer gives the model (the person lost access to something it used) never goes back:
        # not its calls, not their arguments. Only the outcome, without them (`_Settled.unshown`), is bound.
        names = await parked_turn.restore(context, history, call_id=settled.call_id) if settled.carried else None
        if names:
            _show_tools(ctx.scope, names)
        await _answer_after_others(context, history, settled.call_id)
        await _bind(history, settled, ctx.scope.goal)
        parked_turn.carried_on(context, len(await history.messages()))
        await next_fn()

    return _middleware


def awaiting_approval(context: "AgentContext") -> bool:
    """The run stopped on an approval card and waits for the person's answer."""
    return bool(context.tool_state.get(_PENDING_IN_RUN))


async def keep_stopped_turn(context: "AgentContext", agent: "Agent") -> None:
    """After a run that stopped on a card: the turn as the model had it, for the answer (`parked_turn`)."""
    call_id = context.tool_state.get(_STOPPED_CALL)
    if awaiting_approval(context) and call_id:
        ttl = context.tool_state.get(_TURN_TTL, TURN_TTL_SECONDS)
        await parked_turn.keep(context, agent, call_id=call_id, ttl_seconds=ttl)


def _show_tools(run: "RunScope", names: list[str]) -> None:
    """Makes the tools the stopped turn could see visible again."""
    registry = run.runtime.tool_registry
    visible = set(names) & set(registry.names()) if registry is not None else set()
    if visible:
        from app.agent_loop_lib.agent.tool_loop import initial_visible_tools

        run.visible_tools = (run.visible_tools or initial_visible_tools(run.spec, run.runtime)) | visible


@dataclass
class _Settled:
    # The stopped call's id ("" when it isn't known); its tool and arguments, for a history without it.
    call_id: str
    tool: str
    arguments: dict[str, Any]
    result: str
    is_error: bool
    # How the card was answered (`Outcome.answer`), and why an allowed call didn't run (`Outcome.reason`), when it
    # was; whether it was a restricted card, whose arguments and result may hold what the run read; whether a
    # sub-agent asked (`PendingCall.nested`); and whether this request's history still gives the model the turn.
    answer: str = ""
    restricted: bool = False
    nested: bool = False
    reason: Optional[str] = None
    carried: bool = True

    def unshown(self) -> str:
        """The outcome without the call's arguments or what it returned, for a history that no longer
        carries the turn the call was in."""
        if self.answer != "allowed" or self.reason is not None:
            return self.result
        if self.is_error:
            return ("The user approved the action on their card, but it didn't complete. Its details aren't shown "
                    "here: the reply it was in is no longer in this conversation's history.")
        return ("The user approved the action on their card, and it ran. Its details aren't shown here: the reply "
                "it was in is no longer in this conversation's history.")


_NOT_RUN_REASON = {"expired": "expired", "declined": "declined"}


def _given(row: dict[str, Any]) -> bool:
    """Whether the app's server gave the model this history row: sealed with its id (`_ref`), as it seals every row it
    gives, and not one a check withheld (`_withheld`), which goes empty and unsealed."""
    return isinstance(row.get("_ref"), str) and row["_ref"] != "" and row.get("_withheld") is not True


def _turn_carried(context: "AgentContext", answer: ToolApprovalAnswer, pending: PendingCall) -> bool:
    """Whether the history the app's server sent with the answer still gives the model the turn the card stopped:
    the row that held the card (`card_row_id`, which the server binds to every answer), sealed with its id as every
    row given to the model is. With no row named, the call's own result in a row that history gives the model. A
    sub-agent's call, whose row is nested in its parent's reply, can only be checked by its row: with none named it
    is not carried, so access lost since the card was shown never lets it run."""
    rows = [row for row in context.previous_conversations or () if isinstance(row, dict) and _given(row)]
    if answer.card_row_id is not None:
        return any(row["_ref"] == answer.card_row_id for row in rows)
    if pending.nested:
        return False
    return any(
        isinstance(result, dict) and result.get("tool_id") == pending.tool_call_id
        for row in rows if row.get("role") == "bot_response"
        for result in row.get("tool_results") or ()
    )


def _log_answered(
    answer: ToolApprovalAnswer, pending: Optional[PendingCall], decision: str, *, call_id: str = "", tool: str = "",
    outcome: Optional[Outcome] = None, reason: Optional[str] = None, remembered: Optional[str] = None,
    level: int = logging.INFO, error_class: Optional[str] = None,
) -> None:
    """The answer's one `tool_approval.answered` line. `_settle` runs before any tool call, so nothing has
    bound the instance: it is passed here. Never the call's arguments."""
    instance: dict[str, str] = {}
    if pending is not None and pending.instance_id and pending.source != "platform":
        instance["mcp_server_id" if pending.source == "mcp" else "toolset_id"] = pending.instance_id
    log_event(
        logger, "tool_approval.answered", level=level, approval_id=answer.approval_id, decision=decision, reason=reason,
        remember=answer.remember, remembered=remembered, ran=outcome.ran if outcome else None,
        status=outcome.status if outcome else None, tool=tool or None, tool_call_id=call_id or None,
        error_class=error_class, **instance,
    )


async def _settle(context: "AgentContext", run: "RunScope", answer: ToolApprovalAnswer) -> _Settled:
    try:
        claim = await claim_pending(
            context.config_service, answer.approval_id,
            org_id=context.org_id, user_id=context.user_id, conversation_id=context.conversation_id,
        )
    except Exception as e:
        log_failure(logger, "tool_approval.answered", e, decision="claim_failed", approval_id=answer.approval_id)
        # Nothing was claimed, so the card can be answered again.
        return _Settled("", "", {}, "The user's answer to the approval request couldn't be applied, so nothing ran. "
                        "Tell them to answer the card again.", True)
    pending = claim.pending
    if pending is None:
        other_user = claim.reason == "other_user"
        _log_answered(
            answer, None, "refused", reason=claim.reason or "not_found",
            level=logging.WARNING if other_user else logging.INFO, error_class="forbidden" if other_user else None,
        )
        return _Settled("", "", {}, "The approval request the user answered wasn't found, so nothing ran.", True)
    target = _target_for(context, pending, run)
    # "Don't ask again" is never offered on a restricted card; an answer that asks for it anyway changes no rule.
    remember = answer.remember and not pending.restricted
    call_id = pending.tool_call_id or f"approval_{pending.approval_id[:16]}"
    tool_name = target.tool.name if target is not None else pending.tool_name
    if claim.status == "used":
        outcome = claim.outcome
        if outcome is None:
            _log_answered(answer, pending, "already_answered", call_id=call_id, tool=tool_name, reason="in_progress")
            # The first answer is still being applied; its own request finishes the row.
            return _Settled(call_id, tool_name, pending.arguments, (
                f"The user already answered the approval for {pending.tool_name} on {pending.server_name}; "
                "it may still be running. Don't run it again."
            ), True, restricted=pending.restricted, nested=pending.nested)
        _log_answered(answer, pending, "already_answered", call_id=call_id, tool=tool_name, outcome=outcome)
        if outcome.ran:
            _note_earlier_result(call_id, tool_name, pending, target)
        await _show(run, call_id, tool_name, pending, target, outcome)
        return _Settled(
            call_id, tool_name, pending.arguments, outcome.result, outcome.status != "completed",
            answer=outcome.answer, restricted=pending.restricted, nested=pending.nested, reason=outcome.reason,
            carried=_turn_carried(context, answer, pending),
        )
    tool, server = pending.tool_name, pending.server_name
    outcome: Optional[Outcome] = None
    remembered: Optional[str] = None
    # Approving a card grants no access the person has since lost: decided with the claim, so the refusal is the
    # card's settled outcome and no later answer runs the call.
    carried = _turn_carried(context, answer, pending)
    if claim.status == "expired":
        decision = "expired"
    elif answer.decision == "deny":
        decision = "declined"
    elif not carried:
        decision = "access_lost"
    else:
        decision = "approved" if target is not None else "unavailable"
    try:
        if claim.status == "expired":
            outcome = Outcome(
                answer="expired", status="blocked", preview="The approval request expired.",
                result=f"The approval request for {tool} on {server} expired before the user answered, so it didn't run. "
                "If it's still needed, call the tool again to ask again.",
            )
        elif answer.decision == "deny":
            outcome = Outcome(
                answer="declined", status="blocked", preview="Declined by the user.",
                # Said plainly: models otherwise report it as "declined by the system".
                result=f"The user declined: they chose Deny on the approval card for {tool} on {server}, so it didn't run. "
                # "That call", not the tool: another call of it may still be waiting to be asked for.
                "Tell them you didn't do it because they declined, and don't make that call again unless they ask for it.",
            )
            if remember:
                remembered = await _remember(context, pending, "block")
                if remembered == "failed":
                    outcome.result += (" Also tell them that their choice not to be asked again couldn't be saved, so the "
                                       "tool isn't blocked in other chats.")
        elif not carried:
            outcome = Outcome(
                answer="allowed", status="blocked", reason="access_lost",
                preview="Didn't run: you no longer have access to something it used.",
                result=f"The user approved {tool} on {server}, but it didn't run, because they no longer have access "
                "to something it used. Tell them it didn't run and why, and don't call it again.",
            )
        elif target is None:
            outcome = Outcome(
                answer="allowed", status="blocked", preview="This tool is no longer available.",
                result=f"{tool} on {server} is no longer available here, so the approved action didn't run.",
            )
        else:
            outcome = await _run(context, run, target, pending, call_id)
            if remember and outcome.status != "blocked":
                remembered = await _remember(context, pending, "allow")
    finally:
        # Kept even when the run is stopped mid-call, so a later answer says what may have happened.
        kept = outcome or Outcome(
            answer="allowed", status="failed", ran=True, preview="Stopped before its result came back.",
            result=f"The user approved running {tool} on {server}, but the request was stopped while it ran, so it "
            "may or may not have run. Don't run it again; tell the user to check its effect.",
        )
        # Logged before the awaited write: a second cancel arriving during it would skip the rest of this block.
        _log_answered(
            answer, pending, decision, call_id=call_id, tool=tool_name, outcome=kept, remembered=remembered,
            reason="stopped" if outcome is None else ("tool_gone" if decision == "unavailable" else None),
        )
        if claim.status == "claimed":
            await _keep_outcome(context.config_service, pending.approval_id, kept)
    if outcome.answer != "allowed" or target is None or outcome.reason is not None:
        # Not run: the parked call's one `tool_call.end` (the executor logs it when it runs).
        log_tool_call_end(
            outcome="skipped", reason=outcome.reason or _NOT_RUN_REASON.get(outcome.answer, "unavailable"),
            tool=tool_name, tool_call_id=call_id,
        )
        await _show(run, call_id, tool_name, pending, target, outcome)
    return _Settled(
        call_id, tool_name, pending.arguments, outcome.result, outcome.status != "completed",
        answer=outcome.answer, restricted=pending.restricted, nested=pending.nested, reason=outcome.reason,
        carried=carried,
    )


def _note_earlier_result(call_id: str, tool_name: str, pending: PendingCall, target: Optional[ApprovalTarget]) -> None:
    """The model is given what the call returned to an earlier answer of its card, and nothing runs: tagged for the
    label as the executor tags a call that ran. A tool this request no longer has could have used any sign-in."""
    note_tool_started(call_id, target.tool.path if target is not None else "", tool_name)
    note_tool_finished(call_id)
    shared = getattr(target.tool, "shared_sign_in", None) if target is not None else pending.instance_id
    if shared:
        note_shared_sign_in(shared)


async def _saved(save: Any, rule: Rule) -> str:  # noqa: ANN401
    """Awaits a rules write: `saved`, or `failed` logged once (a raise, or the store saying no)."""
    try:
        ok = await save
    except Exception as e:
        log_failure(logger, "tool_approval.rule_not_saved", e, rule=rule, step="save")
        return "failed"
    if not ok:
        log_event(
            logger, "tool_approval.rule_not_saved", level=logging.WARNING, rule=rule, step="save", error_class="unavailable",
        )
        return "failed"
    return "saved"


async def _save_rule(context: "AgentContext", rules: ToolRules, path: str, tool_name: str, rule: Rule) -> str:
    """Changes one rule in the record as it is stored now, not as this request read it: a rule the person set
    meanwhile stays, and a Block stands over an Allow."""
    def change(current: Any) -> dict[str, Any]:  # noqa: ANN401
        latest = _model(ToolRules, current)
        if rule == "block" or latest.tools.get(tool_name) != "block":
            latest.tools[tool_name] = rule
        rules.tools = latest.tools
        return latest.model_dump(by_alias=True)

    rules.tools[tool_name] = rule
    saved = await _saved(context.config_service.update_config(path, change, keep_in_cache=False), rule)
    return "block_kept" if rules.tools[tool_name] != rule else saved


async def _remember(context: "AgentContext", pending: PendingCall, rule: Rule) -> str:
    """ "Don't ask again for this tool": the answer becomes the person's rule for it. A Deny set
    since the card was shown stands over an Allow. An org toolset's rules are the admin's: an answer
    never changes them, whatever the request says. A platform tool's answer is never kept: it asks every
    time. Returns what came of it, for the log."""
    if pending.source == "platform":
        return "not_allowed"
    if pending.source != "mcp":
        return await _remember_for_personal_toolset(context, pending, rule)
    rules = await _rules_for(context, "mcp", pending.instance_id)
    if rules.unavailable:
        return "failed"
    if rule == "allow" and rules.rules.tools.get(pending.tool_name) == "block":
        return "block_kept"
    path = get_mcp_user_tool_rules_path(context.user_id, pending.instance_id)
    return await _save_rule(context, rules.rules, path, pending.tool_name, rule)


async def _remember_for_personal_toolset(context: "AgentContext", pending: PendingCall, rule: Rule) -> str:
    """A personal toolset instance's rules are its owner's: the answer is saved there, once the
    instance is confirmed to be this person's own (the saved call alone doesn't prove it)."""
    if not pending.personal:
        return "not_allowed"
    from app.agents.toolset_store import get_personal_instance

    try:
        own = await get_personal_instance(context.config_service, context.org_id, context.user_id, pending.instance_id)
    except Exception as e:
        log_failure(logger, "tool_approval.rule_not_saved", e, rule=rule, step="check_instance")
        return "failed"
    if own is None:
        return "not_allowed"
    rules = await _rules_for(context, "toolset", pending.instance_id, personal=True)
    if rules.unavailable:
        return "failed"
    if rule == "allow" and rules.rules.tools.get(pending.tool_name) == "block":
        return "block_kept"
    return await _save_rule(context, rules.rules, get_toolset_tool_rules_path(pending.instance_id), pending.tool_name, rule)


def _target_for(context: "AgentContext", pending: PendingCall, run: Any = None) -> Optional[ApprovalTarget]:  # noqa: ANN401
    """The tool a saved call was for, as this request loaded it."""
    if pending.source == "tool":
        registry = getattr(getattr(run, "runtime", None), "tool_registry", None)
        if registry is None or not registry.has(pending.tool_name):
            return None
        tool = registry.resolve_by_name(pending.tool_name)
        return call_target(context, tool.path, tool, pending.tool_name)
    if pending.source == "mcp":
        targets = [_mcp_target(adapter) for adapter in context.tool_state.get(TOOLS_BY_PATH, {}).values()]
    elif pending.source == "platform":
        targets = list(context.tool_state.get(PLATFORM_TOOLS_BY_PATH, {}).values())
    else:
        targets = list(context.tool_state.get(TOOLSET_TOOLS_BY_PATH, {}).values())
    return next((t for t in targets if (t.instance_id, t.tool_name) == (pending.instance_id, pending.tool_name)), None)


def _start_payload(call_id: str, tool_name: str, pending: PendingCall, target: Optional[ApprovalTarget], outcome_answer: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tool": tool_name, "args": pending.arguments, "tool_call_id": call_id, "approval_answer": outcome_answer,
    }
    if target is not None:
        payload["display_name"] = target.tool.display_name
        args_summary = _quietly(target.tool.summarize_args, pending.arguments)
        if isinstance(args_summary, str):
            payload["args_summary"] = args_summary
    return payload


async def _show(run: Any, call_id: str, tool_name: str, pending: PendingCall, target: Optional[ApprovalTarget], outcome: Outcome) -> None:  # noqa: ANN401
    """The stopped call's row, settled: the same id, so it replaces the card's row in the reply."""
    start = _start_payload(call_id, tool_name, pending, target, outcome.answer)
    if outcome.reason is not None:
        # The card says why it didn't run. A call refused for lost access shows none of its arguments: they may
        # hold what the person can no longer read.
        start.update(args={}, approval_reason=outcome.reason)
        start.pop("args_summary", None)
    elif outcome.answer == "expired":
        # An expired call ran nothing, and its card may have been cleared of a deleted record's text
        # (`expire_claims`): its saved arguments are not shown again.
        start.update(args={})
        start.pop("args_summary", None)
    if outcome.ran:
        # Kept on the reply's part: regenerating that reply could run the action again.
        start["approved"] = True
    await _emit(run, EventType.TOOL_CALL_START, start)
    await _emit(run, EventType.TOOL_CALL_END, {
        "tool": tool_name, "tool_call_id": call_id, "is_error": outcome.status == "failed",
        "content": outcome.preview, "result_summary": outcome.summary, **_end_status(outcome),
    })


def _end_status(outcome: Outcome) -> dict[str, Any]:
    if outcome.status == "blocked":
        return {"status": ToolCallStatus.BLOCKED, "reason": outcome.preview}
    return {"status": ToolCallStatus.ERROR if outcome.status == "failed" else ToolCallStatus.SUCCESS}


async def _run(context: "AgentContext", run: Any, target: ApprovalTarget, pending: PendingCall, call_id: str) -> Outcome:  # noqa: ANN401
    """The saved call, through the executor (so every PreToolUse check runs again: a Block set
    since the card was shown still stops it), on the stopped call's row."""
    tool, server = pending.tool_name, pending.server_name
    name = target.tool.name
    denied: list[str] = []

    async def _on_denied(reason: str) -> None:
        denied.append(reason)

    call = ToolCall(id=call_id, name=name, arguments=pending.arguments)
    await _emit(run, EventType.TOOL_CALL_START, {**_start_payload(call_id, name, pending, target, "allowed"), "approved": True})
    context.tool_state[_APPROVED_CALL] = _ApprovedCall(
        target.tool.path, _arguments_key(pending.arguments),
    )
    try:
        result = await ToolExecutor(run.runtime.tool_registry, run.runtime.hooks).call_tool(
            call, session_id=run.session_id, on_denied=_on_denied,
        )
    except Exception as e:
        # The executor already logged it with its stack; this line is DEBUG then.
        log_failure(logger, "tool_approval.run_failed", e, include_error_text=False)
        outcome = Outcome(
            answer="allowed", status="failed", ran=True, preview="Something went wrong while it ran.",
            result=f"The user approved running {tool} on {server}, but something went wrong while it ran, so it may "
            "or may not have run. Don't run it again; tell the user to check its effect.",
        )
        await _emit(run, EventType.TOOL_CALL_END, {
            "tool": name, "tool_call_id": call_id, "is_error": True, "content": outcome.preview,
            "result_summary": None, "status": ToolCallStatus.ERROR,
        })
        return outcome
    finally:
        context.tool_state.pop(_APPROVED_CALL, None)
    end: dict[str, Any] = {"tool": name, "tool_call_id": call_id, "is_error": result.is_error, "result_summary": None}
    text = _text(result.content)
    if denied:
        outcome = Outcome(
            answer="allowed", status="blocked", preview=denied[0],
            result=f"The user approved running {tool} on {server}, but it wasn't run: {denied[0]}",
        )
        end.update(content=denied[0], status=ToolCallStatus.BLOCKED, reason=denied[0])
    elif result.is_error:
        outcome = Outcome(
            answer="allowed", status="failed", ran=True, preview=text[:_MAX_PREVIEW_CHARS],
            result=f"The user approved running {tool} on {server}, but it failed: {text}",
        )
        end.update(content=outcome.preview, status=ToolCallStatus.ERROR)
    else:
        summary = _quietly(target.tool.summarize_result, pending.arguments, result)
        outcome = Outcome(
            answer="allowed", status="completed", ran=True, preview=text[:_MAX_PREVIEW_CHARS],
            summary=summary if isinstance(summary, str) else None, result=text,
        )
        end.update(content=outcome.preview, result_summary=outcome.summary, status=ToolCallStatus.SUCCESS)
        view = _quietly(target.tool.result_view, pending.arguments, result)
        if isinstance(view, dict):
            end["result_view"] = view
    await _emit(run, EventType.TOOL_CALL_END, end)
    return outcome


def _quietly(fn: Any, *args: Any) -> Any:  # noqa: ANN401
    try:
        return fn(*args)
    except Exception:
        return None


def _stopped_index(messages: list[Any], call_id: str) -> Optional[int]:
    """Where the stopped call's result is. Call ids are unique in the history, so it is looked for in
    all of it; without an id, in the last turn, by its waiting words."""
    if call_id:
        candidates: range = range(len(messages) - 1, -1, -1)
    else:
        turn_start = max((i for i, m in enumerate(messages) if isinstance(m, UserMessage)), default=0)
        candidates = range(turn_start, len(messages))
    return next((i for i in candidates if isinstance(messages[i], ToolMessage) and _is_stopped_call(messages[i], call_id)), None)


async def _answer_after_others(context: "AgentContext", history: "ContextManager", call_id: str) -> None:
    """When other people wrote after the turn that stopped (a room), the person's answer to its card
    follows their rows as the person's own words for this request: the request then ends on the
    person's message, never on someone else's reply, and the stopped turn stays where it is."""
    messages = list(await history.messages())
    index = _stopped_index(messages, call_id)
    if index is not None:
        newest = not any(isinstance(m, UserMessage) and not m.injected for m in messages[index + 1:])
    else:
        newest = bool(messages) and parked_turn.closes_a_stopped_turn(messages[-1])
    if not newest and isinstance(context.query, str) and context.query.strip():
        await history.add(UserMessage(content=context.query.strip()))


def _drop_closing_words(messages: list[Any], index: int) -> None:
    """The stopped turn's closing words ("Waiting for your approval…") go: the result follows the
    call. They follow the turn's last result; whatever comes after them, another person's turn
    included, stays."""
    end = index + 1
    while end < len(messages) and isinstance(messages[end], ToolMessage):
        end += 1
    stop = end
    while stop < len(messages) and parked_turn.closes_a_stopped_turn(messages[stop]):
        stop += 1
    del messages[end:stop]


async def _bind(history: "ContextManager", settled: _Settled, goal: Any) -> None:  # noqa: ANN401
    """Makes the outcome the stopped call's result in the conversation the model reads, in place, and
    drops the turn's closing words. A sub-agent's call, whose row is nested, is added at the end with
    its result: adding one that is already there would repeat its id, which providers refuse. Any
    other call the history doesn't have was in a turn the history no longer carries, and a call asked
    on a restricted card may hold what the run read: either is told as its outcome alone."""
    messages = list(await history.messages())
    index = _stopped_index(messages, settled.call_id)
    if index is not None:
        messages[index] = ToolMessage(
            content=settled.result, tool_call_id=messages[index].tool_call_id, is_error=settled.is_error,
        )
        _drop_closing_words(messages, index)
    else:
        while messages and parked_turn.closes_a_stopped_turn(messages[-1]):
            messages.pop()
        if settled.call_id and settled.nested and settled.carried and not settled.restricted:
            messages.append(AssistantMessage(
                content=[], tool_calls=[ToolCall(id=settled.call_id, name=settled.tool, arguments=settled.arguments)],
            ))
            messages.append(ToolMessage(content=settled.result, tool_call_id=settled.call_id, is_error=settled.is_error))
        elif settled.call_id:
            # Node blanked or removed the reply, or the model may not be given the call: what came of it, and
            # nothing of the call itself.
            goal.constraints.append(settled.unshown())
        else:
            goal.constraints.append(settled.result)
    await history.clear()
    for message in messages:
        await history.add(message)


def _is_stopped_call(message: ToolMessage, call_id: str) -> bool:
    if call_id:
        return message.tool_call_id == call_id
    return isinstance(message.content, str) and message.content.startswith(WAITING_PREFIX)


async def _emit(run: Any, event_type: EventType, payload: dict[str, Any]) -> None:  # noqa: ANN401
    emitter = run.runtime.event_emitter
    if emitter is not None:
        await emitter.emit(AgentEvent(event_type=event_type, run_context=run.identity, payload=payload))


def _text(content: Any) -> str:  # noqa: ANN401
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(str(getattr(part, "text", "")) for part in content if getattr(part, "text", None))
    else:
        text = json.dumps(content, default=str, ensure_ascii=False)
    return text if len(text) <= _MAX_RESULT_CHARS else text[:_MAX_RESULT_CHARS] + "\n[result cut]"
