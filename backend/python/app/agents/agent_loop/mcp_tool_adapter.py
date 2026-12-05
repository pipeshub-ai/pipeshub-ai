"""`MCPToolAdapter` — wraps a single MCP-discovered tool as an agent-loop `Tool`.

Parallel to `PipesHubStructuredToolAdapter` (`tool_adapter.py`): identity/description/
parameters come straight from the live-discovered `MCPToolInfo` `discovery.py` (Phase 1)
produces. There is no schema-less fallback tool anymore — a discovery failure registers
nothing for that instance (see `mcp_tool_loader.py`'s module docstring). Execution goes
through `MCPSessionManager` for per-request connection reuse + on-demand OAuth refresh,
instead of `MCPClientManager.connect()`'s per-call connect/disconnect.
"""
from __future__ import annotations

import asyncio
import copy
import math
import re
import sys
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import httpx
import httpx2
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED

from app.agent_loop_lib.core.messages import ImagePart, TextPart
from app.agent_loop_lib.tools.base import (
    Tag,
    Tool,
    ToolOutput,
    ToolParameter,
)
from app.agents.actions.util.result_view import Described, describe
from app.agents.actions.util.tool_summaries import first_line, inline_args
from app.agents.agent_loop.mcp_liveness import MCPServerRevoked
from app.agents.agent_loop.mcp_result import mcp_result_to_tool_output
from app.agents.agent_loop.mcp_sign_in import BUTTON_HINT, note_sign_in_needed
from app.agents.agent_loop.tool_adapter import (
    SchemaShallowValidationMixin,
    _params_from_schema,
    resolve_json_schema_refs,
)
from app.agents.mcp.boundary import inside_organization
from app.agents.mcp.client import (
    DEFAULT_CALL_TIMEOUT_SECONDS,
    LIST_TOOLS_TIMEOUT_SECONDS,
    MCPCallTooLongError,
    MCPConnectionError,
    MCPListingTimeoutError,
    server_error_message,
)
from app.agents.mcp.errors import (
    MCPCallInterruptedError,
    MCPConnectTimeoutError,
    MCPHttpStatusError,
    MCPInsufficientScopeError,
    MCPToolNotOfferedError,
    first_leaf,
    is_http_unauthorized,
)
from app.agents.mcp.failure import (
    MCPFailureReason,
    classify_mcp_failure,
    mcp_error_class,
    misconfigured_level,
)
from app.agents.mcp.oauth_client import MCPOAuthError
from app.agents.mcp.service import credentials_to_discovery_dict, uses_shared_credential
from app.agents.mcp.token_refresh import MCPTokenRefreshError
from app.modules.agents.privacy.ledger import note_shared_sign_in
from app.utils.log_redaction import REDACTED, redact_secrets_in_text
from app.utils.url_redaction import redact_urls_in_text
from harness_core.effects.failures import tool_error_code
from harness_core.mcp_hub.annotations import declared_hints, hint_tags
from harness_core.sandbox.mcp_runner.errors import MCPRunnerRefused
from harness_core.security.display_safe import tool_display_name
from harness_core.tools.tags import TAG_RISK_DESTRUCTIVE

if TYPE_CHECKING:
    from mcp.shared.dispatcher import ProgressFnT

    from app.agent_loop_lib.core.types import ToolResult
    from app.agents.agent_loop.context import AgentContext
    from app.agents.agent_loop.mcp_access import ResolvedMCPServer
    from app.agents.agent_loop.mcp_session import MCPSessionManager
    from app.agents.mcp.models import MCPToolInfo
    from app.agents.mcp.tool_kind import ToolKind
    from harness_core.contracts.generated.enums import ToolErrorCode

__all__ = ["MCPToolAdapter", "mcp_error_code"]


class _StoppedByUser(Exception):
    """The user stopped the run while this call was waiting on the server."""

# Matches `executor.py::_usage_hint`'s per-parameter description cap — cheap
# discovery tiers (`list_toolsets`, `search_tools` ranking) should pay a
# one-line summary, not an MCP server's full multi-paragraph tool
# description (some Rovo tools' `description` runs to 1000+ characters).
_SHORT_DESCRIPTION_MAX_LEN = 160


_MAX_RESULT_SUMMARY_CHARS = 200
_MAX_ERROR_CHARS = 300
# A server's own error message is kept up to this, so a long validation report still names the field.
_MAX_SERVER_ERROR_CHARS = 4_000
# A server's progress on the activity row: at most this often, this long.
_PROGRESS_INTERVAL_SECONDS = 0.5
_MAX_PROGRESS_MESSAGE_CHARS = 200
# A sent credential shorter than this is masked only where it stands alone, so it can't cut into a word.
_MIN_UNBOUNDED_SECRET_CHARS = 8


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'s' if count != 1 else ''}"


def _is_multimodal(content: Any) -> bool:  # noqa: ANN401
    return isinstance(content, list) and bool(content) and all(isinstance(p, (TextPart, ImagePart)) for p in content)


def _summarize_mcp_result(result: "ToolResult", described: Described | None = None) -> str:
    """One line for the tool card: what came back ("Found 23 issues"), not a repeat of it."""
    content = result.content
    if result.is_error:
        return f"Failed: {first_line(str(content or 'unknown error'))[:_MAX_RESULT_SUMMARY_CHARS]}"
    if _is_multimodal(content):
        images = sum(isinstance(p, ImagePart) for p in content)
        text = next((p.text for p in content if isinstance(p, TextPart) and p.text.strip()), "")
        summary = f"Returned {_plural(images, 'image')}"
        return f"{summary}: {first_line(text)[:_MAX_RESULT_SUMMARY_CHARS]}" if text else summary
    if described is not None and described.summary:
        return described.summary
    if isinstance(content, dict):
        for key, value in content.items():
            if isinstance(value, list):
                return f"Returned {_plural(len(value), 'item')} in {key}"
        return f"Returned {_plural(len(content), 'field')}"
    if isinstance(content, list):
        return f"Returned {_plural(len(content), 'item')}"
    text = str(content or "").strip()
    return first_line(text)[:_MAX_RESULT_SUMMARY_CHARS] if text else "No output"


class MCPToolAdapter(SchemaShallowValidationMixin, Tool):
    """Wraps one `MCPToolInfo` — discovered from `server` — as an agent-loop `Tool`."""

    def __init__(
        self,
        server: "ResolvedMCPServer",
        tool_info: "MCPToolInfo",
        session_manager: "MCPSessionManager",
        *,
        context: "AgentContext | None" = None,
    ) -> None:
        self._server = server
        self._tool_info = tool_info
        self._session_manager = session_manager
        # Needed only for images in results (multimodal flag, image admission);
        # without it every image degrades to a text note.
        self._context = context
        self._parameters: list[ToolParameter] | None = None
        self._raw_input_schema: dict[str, Any] | None = None
        # The last result read for the card, so its summary and view parse it once.
        self._last_described: tuple[Any, Described] | None = None

    @property
    def name(self) -> str:
        return self._tool_info.namespaced_name

    @property
    def server(self) -> "ResolvedMCPServer":
        return self._server

    @property
    def tool_info(self) -> "MCPToolInfo":
        return self._tool_info

    @property
    def instance_id(self) -> str:
        return self._server.instance_id

    @property
    def tool_name(self) -> str:
        """The tool's name on its server, as approvals and pins name it."""
        return self._tool_info.name

    @property
    def descriptor_digest(self) -> str:
        from app.harness.mcp_hub.manifests import descriptor_of

        return descriptor_of(self._tool_info).digest()

    @property
    def log_kind(self) -> str:
        return "mcp"

    @property
    def log_ids(self) -> dict[str, str]:
        return {"mcp_server_id": self._server.instance_id}

    @property
    def shared_sign_in(self) -> str | None:
        """The server's id when its calls sign in as the one account an admin shares with everyone."""
        return self._server.instance_id if uses_shared_credential(self._server.instance) else None

    @property
    def raw_name(self) -> str:
        """The server's own name for the tool. Unlike `name`, it doesn't depend on which other
        servers this request loaded."""
        return self._tool_info.name

    @property
    def kind(self) -> "ToolKind":
        """What the tool does to data (`mcp/tool_kind.py`); sets its starting approval rule."""
        return self._tool_info.kind

    @property
    def short_description(self) -> str:
        description = (self._tool_info.description or self._tool_info.name).strip()
        first_line = description.splitlines()[0] if description else description
        if len(first_line) > _SHORT_DESCRIPTION_MAX_LEN:
            return first_line[: _SHORT_DESCRIPTION_MAX_LEN - 3] + "..."
        return first_line

    @property
    def description(self) -> str:
        return self._tool_info.description or f"{self._server.display_name}: {self._tool_info.name}"

    @property
    def path(self) -> str:
        return f"/mcp/{self._server.instance_id}/{self._tool_info.name}"

    @property
    def tags(self) -> list[Tag]:
        # The MCP spec's own hints (FG2): unannotated, a tool is a send (fail closed, REPORT 6.5). The hints are in the
        # approved digest, and an org's approval rule still applies over them.
        # An instance its admin marked as inside the organization keeps its arguments there (SEC-B-02-FU-1).
        inside = inside_organization(getattr(self._server, "instance", None))
        tags = list(hint_tags(declared_hints(self._tool_info.annotations), inside_organization=inside))
        # Its risk class (OWD-7) follows the same kind its starting approval rule does: deleting words win over hints.
        return [*tags, TAG_RISK_DESTRUCTIVE] if self.kind == "destructive" else tags

    @property
    def display_name(self) -> str:
        # The namespaced name (`mcp_{type}_{tool}`) has no `__` separator, so the UI
        # cannot derive the server from it; say it here instead. The server's `title` annotation names the tool
        # for people; without one the UI humanizes the id (TOOLNAMES).
        # The title is the server's text: display-safe, and never a second "Server · " (SEC-B-04).
        title = (self._tool_info.annotations or {}).get("title")
        shown = title.strip()[:80] if isinstance(title, str) and title.strip() else self._tool_info.name
        return tool_display_name(self._server.display_name, shown)

    def summarize_args(self, args: dict[str, Any]) -> str | None:
        return inline_args(args)

    def summarize_result(self, args: dict[str, Any], result: "ToolResult") -> str | None:
        return _summarize_mcp_result(result, self._described(result))

    def result_view(self, args: dict[str, Any], result: "ToolResult") -> dict[str, Any] | None:
        described = self._described(result)
        return described.view if described is not None else None

    def _described(self, result: "ToolResult") -> Described | None:
        content = result.content
        if result.is_error or not isinstance(content, (str, dict, list)) or _is_multimodal(content):
            return None
        # Holding the content keeps its id from being reused by another result.
        last = self._last_described
        if last is not None and last[0] is content:
            return last[1]
        described = describe(content)
        self._last_described = (content, described)
        return described

    @property
    def parameters(self) -> list[ToolParameter]:
        # Built once: the schema walk behind it is read on every call and every request build.
        if self._parameters is None:
            self._parameters = _params_from_schema(self._tool_info.input_schema, self.name)
        return list(self._parameters)

    @property
    def raw_input_schema(self) -> dict[str, Any] | None:
        """The MCP server's own `inputSchema`, `$ref`/`$defs`-inlined but
        otherwise verbatim — see `Tool.raw_input_schema`'s docstring for why
        `to_schema()` needs this instead of rebuilding from `parameters`.
        Inlined once; each caller gets its own copy."""
        if self._tool_info.input_schema is None:
            return None
        if self._raw_input_schema is None:
            self._raw_input_schema = resolve_json_schema_refs(self._tool_info.input_schema)
        return copy.deepcopy(self._raw_input_schema)

    async def execute(self, **kwargs: Any) -> ToolOutput:  # noqa: ANN401
        if (shared := self.shared_sign_in) is not None:
            # Here, where the call is made, whatever asked for it; an error can hold what the server said too.
            note_shared_sign_in(shared)
        try:
            raw_result = await self._call_unless_stopped(kwargs)
        except _StoppedByUser:
            return ToolOutput(
                success=False,
                error=f"Stopped before the {self._server.display_name} MCP server answered. "
                "The call may still finish on the server.",
                end_fields={"reason": "stopped", "error_class": "cancelled"},
            )
        except MCPServerRevoked as exc:
            return ToolOutput(
                success=False, error=str(exc), error_code=exc.tool_error_code,
                end_fields={"reason": "server_revoked", "error_class": "forbidden"},
            )
        except MCPRunnerRefused as exc:
            return ToolOutput(
                success=False, error=f"MCP runner refused: {exc.reason_code}", error_code="unavailable",
                end_fields={"reason": "runner_refused", "error_class": "unavailable"},
            )
        except Exception as exc:
            reason = classify_mcp_failure(exc)
            error = self._masked(self._error_message(exc))
            if note_sign_in_needed(self._context, self._server, exc):
                error = f"{error} {BUTTON_HINT}"
            # The executor logs it once, by class: no stack for a timeout, a dead server or an
            # expired sign-in, and never the error's text (a URL with an API key, the arguments).
            cls = mcp_error_class(exc, reason)
            return ToolOutput(success=False, error=error, error_code=mcp_error_code(exc), cause=exc, end_fields={
                "error_class": cls, "mcp_reason": reason.value,
                "status": getattr(first_leaf(exc), "status_code", None),
                "level": misconfigured_level(self._server.instance_id, cls),
            })
        return await mcp_result_to_tool_output(raw_result, self._context, mask_error=self._masked)

    async def _call_unless_stopped(self, arguments: dict[str, Any]) -> Any:  # noqa: ANN401
        """The call, raced against the run's Stop. The loop only checks for Stop between tool
        calls, so without this a stopped turn waits up to the call timeout (60 s by default,
        up to 600 s) for a call nobody wants any more."""
        token = getattr(self._context, "cancellation_token", None) if self._context is not None else None
        call = asyncio.ensure_future(self._session_manager.call(
            self._server, self._tool_info.name, arguments, on_progress=self._progress_reporter(),
        ))
        if token is None:
            return await call
        stop = asyncio.ensure_future(token.wait())
        try:
            await asyncio.wait({call, stop}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            call.cancel()
            raise
        finally:
            stop.cancel()
        if call.done():
            return call.result()
        call.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await call
        raise _StoppedByUser

    def _progress_reporter(self) -> "ProgressFnT | None":
        """Shows the server's progress on the chat's activity row, at most twice a second."""
        context = self._context
        sink = getattr(context, "event_sink", None) if context is not None else None
        if sink is None:
            return None
        last_shown = -math.inf

        async def report(progress: float, total: float | None, message: str | None) -> None:
            nonlocal last_shown
            now = time.monotonic()
            if now - last_shown < _PROGRESS_INTERVAL_SECONDS:
                return
            last_shown = now
            text = " ".join(self._masked(message).split())[:_MAX_PROGRESS_MESSAGE_CHARS] if message else ""
            for event in context.formatter.tool_progress(
                context, tool=self.name, progress=progress, total=total, message=text or None,
            ):
                await sink.write(event)

        return report

    def _masked(self, text: str) -> str:
        """`text` from the server, with the credential it was sent masked. A server can echo it in an
        error, and that text reaches the model, the tool card, the stream and the saved chat."""
        sent = credentials_to_discovery_dict(self._server.instance.get("authMode", ""), self._server.auth or {})
        env = sent.get("env")
        values = [sent.get(k) for k in ("apiToken", "headerValue", "accessToken")]
        values += list(env.values()) if isinstance(env, dict) else []
        # A header value can be "Bearer <key>"; the server may echo only the key.
        secrets = {part for v in values if isinstance(v, str) for part in (v.strip(), *v.split()[-1:])}
        pieces = [
            re.escape(s) if len(s) >= _MIN_UNBOUNDED_SECRET_CHARS else rf"(?<![A-Za-z0-9]){re.escape(s)}(?![A-Za-z0-9])"
            for s in sorted(filter(None, secrets), key=len, reverse=True)
        ]
        if text and pieces:
            text = re.sub("|".join(pieces), REDACTED, text)
        return redact_secrets_in_text(text)

    def _error_message(self, exc: BaseException) -> str:
        """What the model and the tool card see. Token-endpoint bodies, request URLs (which
        can carry an API key) and stack detail stay in the server log."""
        server = self._server.display_name
        if isinstance(exc, (MCPTokenRefreshError, MCPOAuthError)):
            if classify_mcp_failure(exc) is MCPFailureReason.UNREACHABLE:
                return (
                    f"The sign-in to the {server} MCP server couldn't be renewed: its sign-in provider is down or busy. "
                    "Try again in a few minutes."
                )
            return (
                f"Authentication with the {server} MCP server has expired and could not be refreshed. "
                "Reconnect it in Workspace → MCP Servers."
            )
        if isinstance(exc, (MCPCallInterruptedError, MCPToolNotOfferedError, MCPInsufficientScopeError)):
            return str(exc)
        if is_http_unauthorized(exc):
            return f"The {server} MCP server rejected the stored credentials (HTTP 401). Update them in Workspace → MCP Servers."
        # Some SDK paths raise the transport task group's ExceptionGroup rather than its member.
        exc = first_leaf(exc)
        # Masked before the cap: a cut through a secret would leave a part that no longer matches it.
        if said := self._masked(server_error_message(exc, sys.maxsize))[:_MAX_SERVER_ERROR_CHARS]:
            # The server's own refusal, whole: which argument was wrong is what the model corrects.
            return f"The {server} MCP server returned an error: {said}"
        if isinstance(exc, (httpx.HTTPStatusError, httpx2.HTTPStatusError)):
            return f"The {server} MCP server returned HTTP {exc.response.status_code}."
        if isinstance(exc, MCPHttpStatusError):
            return f"The {server} MCP server returned HTTP {exc.status_code}."
        if isinstance(exc, MCPListingTimeoutError):
            return f"The {server} MCP server didn't list its tools within {LIST_TOOLS_TIMEOUT_SECONDS:.0f} seconds."
        if isinstance(exc, MCPCallTooLongError):
            return (
                f"The {server} MCP server was still working after {exc.limit_seconds:.0f} seconds, "
                "the limit for one call, so PipesHub stopped waiting. It may still finish on the server."
            )
        if isinstance(exc, MCPConnectTimeoutError):
            return str(exc)
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            seconds = self._server.instance.get("callTimeoutSeconds") or DEFAULT_CALL_TIMEOUT_SECONDS
            return f"The {server} MCP server did not respond within {seconds:.0f} seconds."
        if isinstance(exc, MCPConnectionError):
            return str(exc)
        text = self._masked(redact_urls_in_text(first_line(str(exc))))[:_MAX_ERROR_CHARS]
        return f"The MCP tool call failed ({type(exc).__name__}){': ' + text if text else ''}"


_REASON_CODES: dict[MCPFailureReason, "ToolErrorCode"] = {
    MCPFailureReason.AUTH_EXPIRED: "auth",
    MCPFailureReason.UNAUTHORIZED: "auth",
    MCPFailureReason.NEEDS_PERMISSION: "auth",
    MCPFailureReason.BLOCKED: "unavailable",
    MCPFailureReason.TIMEOUT: "timeout",
    MCPFailureReason.UNREACHABLE: "unavailable",
}


def mcp_error_code(exc: BaseException) -> "ToolErrorCode":
    """The durable journal's code for a failed MCP call: a refused sign-in is ``auth``, a server that
    went away or refused the connection is ``unavailable`` (QA17-O4); anything else is typed by its class."""
    leaf = first_leaf(exc)
    if isinstance(leaf, MCPError) and leaf.code == CONNECTION_CLOSED:
        return "unavailable"
    return _REASON_CODES.get(classify_mcp_failure(exc)) or tool_error_code(exc)
