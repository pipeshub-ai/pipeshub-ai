# pyright: basic
"""Core Tool interface and supporting types.

A `Tool` is the fundamental unit of agent capability - e.g. "Create Jira
Issue" or "Web Search". Tools are addressed by a hierarchical path
(``/toolsets/{toolset}/{tool_name}``) which is what the middleware routing
layer (see `agent_loop.hooks.middleware.routing`) matches against, while the LLM's
function-calling interface still addresses them by their short, globally
unique `name` (see `ToolRegistry.resolve_by_name`) — paths are for
middleware scoping, not model-facing identity.

Design notes:
    - ``short_description`` vs ``description``: the short form is cheap enough
      to include for every registered tool during agent-side discovery
      (see `ToolRegistry.discover`); the full ``description`` (and the
      complete parameter schema) is only paid for once a caller resolves a
      specific tool via `ToolRegistry.resolve`. This is what enables lazy
      tool loading at scale.
    - ``tags`` are simple key/value pairs (not free-form strings) so they can
      be filtered on deterministically, e.g. ``Tag("provider", "atlassian")``.
      `Tool.risk_level` is a convenience bridge over ``Tag("risk", ...)`` for
      the existing approval system (see `agent_loop.approval`) and `ModeHook`
      — declare risk by tag, read it back either way.
    - ``sources``: tools that fetch external information (web_search,
      web_scrape, knowledge_query, ...) can attach `Source` provenance
      directly on the `ToolOutput` they return, instead of a separate
      wrapper type — see `agent_loop.core.types.Source`.

Note on naming: this module's result envelope is `ToolOutput`, distinct
from `agent_loop.core.types.ToolResult` (the `tool_call_id`/`name`/
`content`/`is_error` shape the agent loop and transport layer expect).
`ToolExecutor` is the one place that bridges the two (a `Tool.execute()`
call produces a `ToolOutput`; `ToolExecutor.call_tool()` converts it into a
`core.types.ToolResult` for the conversation) — see `tools/executor.py`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

from harness_core.kernel.core.types import Source
from harness_core.log_lines import redact_secrets_in_text
from harness_core.tools.errors import ToolValidationError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from harness_core.contracts.generated.enums import ToolErrorCode
    from harness_core.kernel.core.tool_schema import ToolSchema
    from harness_core.kernel.core.types import ToolResult as CoreToolResult
    from harness_core.kernel.ports.approval import RiskLevel

__all__ = [
    "ParameterType",
    "Tag",
    "ToolParameter",
    "ToolSummary",
    "ToolOutput",
    "Tool",
    "error_data",
]


class ParameterType(str, Enum):
    """Supported JSON-schema-compatible parameter types."""

    STRING = "string"
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    ARRAY = "array"
    OBJECT = "object"
    LIST = "list"
    DICT = "dict"


# Python types accepted for each ParameterType during validation.
# bool is intentionally excluded from INTEGER's accepted set because
# `isinstance(True, int)` is True in Python and would silently accept booleans
# as integers otherwise.
def fuzzy_match_enum(value: object, enum: Sequence[object]) -> str | None:
    """Case-insensitive enum matching with whitespace/underscore normalisation.

    Returns the canonical enum member if a match is found, None otherwise.
    Handles model responses like ``"Very High"`` matching enum ``"Very High"``
    even when the model emits ``"very high"`` or ``"VERY HIGH"``.
    """
    if not isinstance(value, str):
        return None
    normalised = value.strip().lower().replace("_", " ")
    for member in enum:
        # A schema's enum can hold numbers and null too (`[1, 2]`, `["alice", null]`).
        if isinstance(member, str) and member.lower().replace("_", " ") == normalised:
            return member
    return None


_PYTHON_TYPES: dict[ParameterType, tuple[type, ...]] = {
    ParameterType.STRING: (str,),
    ParameterType.INTEGER: (int,),
    ParameterType.FLOAT: (int, float),
    ParameterType.BOOLEAN: (bool,),
    ParameterType.ARRAY: (list, tuple),
    ParameterType.OBJECT: (dict,),
    ParameterType.LIST: (list, tuple),
    ParameterType.DICT: (dict,),
}

# JSON Schema type keywords for to_schema().
_JSON_SCHEMA_TYPES: dict[ParameterType, str] = {
    ParameterType.STRING: "string",
    ParameterType.INTEGER: "integer",
    ParameterType.FLOAT: "number",
    ParameterType.BOOLEAN: "boolean",
    ParameterType.ARRAY: "array",
    ParameterType.OBJECT: "object",
    ParameterType.LIST: "array",
    ParameterType.DICT: "object",
}


@dataclass(frozen=True)
class Tag:
    """A key/value pair used to categorize and filter Tools and Toolsets.

    Examples: ``Tag("provider", "atlassian")``, ``Tag("category", "write")``,
    ``Tag("risk", "high")``.
    """

    key: str
    value: str


@dataclass(frozen=True)
class ToolParameter:
    """Declarative description of a single tool argument.

    ``items`` describes the element schema for ``ParameterType.ARRAY``
    parameters (e.g. ``{"type": "string"}``, or a nested ``{"type":
    "object", "properties": {...}}`` for an array of objects); ignored for
    other types.

    ``max_items`` caps the length of an ``ARRAY`` parameter. ``validate`` enforces it; ``to_schema`` does not
    send it as ``maxItems``, because some models read that keyword as an argument name and send ``maxItems``
    itself, which ``validate`` then refuses as unexpected. State the cap in the description instead.

    ``properties``/``required_properties`` describe the field schema for
    ``ParameterType.OBJECT`` parameters — each value in ``properties`` is
    itself a full JSON-schema fragment (which may recursively nest further
    ``properties``/``items``, e.g. an object field containing another
    object or an array of objects). Both are ``None`` for a schema-less
    (untyped) object parameter; ignored for other types.
    """

    name: str
    type: ParameterType
    description: str
    required: bool = True
    default: Any = None
    enum: list[str] | None = None
    items: dict[str, Any] | None = None
    properties: dict[str, Any] | None = None
    required_properties: list[str] | None = None
    max_items: int | None = None


@dataclass(frozen=True)
class ToolSummary:
    """Lightweight tool descriptor used for cheap, phase-1 discovery.

    Contains only what an agent needs to *decide whether* a tool is relevant
    (`name`, `short_description`, `tags`) plus the `path` needed to resolve
    the full tool afterwards. Deliberately excludes `parameters`/`description`.
    """

    name: str
    short_description: str
    path: str
    tags: tuple[Tag, ...] = ()
    result_schema: dict[str, Any] | None = None


@dataclass
class ToolOutput:
    """Uniform result envelope returned by every tool execution.

    Denials, blocks, validation failures, and execution errors are all
    represented as ``ToolOutput(success=False, error=...)`` so callers (and
    LLMs) have exactly one shape to handle, rather than a mix of exceptions
    and return values. ``sources`` carries citation provenance (Phase 5) —
    tools with nothing to cite just leave it empty, as most do.
    """

    success: bool
    data: Any = None
    error: str | None = None
    sources: list[Source] = field(default_factory=list)
    # Why it failed, as the person reads it (ERR-UX); ``error`` stays the detail the model reads.
    error_code: ToolErrorCode | None = None
    # Failure text the tool wrote for the caller from its own input (never exception text): the person sees it.
    public_reason: str | None = None
    # A ``rate_limited`` failure: how long the service asked to wait.
    retry_after_s: float | None = None
    cause: BaseException | None = None
    """The exception behind a failed output; the executor logs it once. Never shown to the model."""
    read_hosts: tuple[str, ...] = ()
    """The hosts a page fetch read from: the one it was asked for, the ones it was redirected
    to and those of the images sent with the page. Set by
    the fetch itself, never read out of the text; the run's review of the page decides by them. Never shown or stored."""
    read_addresses: tuple[str, ...] = ()
    """The addresses that page fetch connected to, redirects included; empty when it cannot tell. As ``read_hosts``."""
    end_fields: Mapping[str, object] = field(default_factory=dict)
    """For the executor's ``tool_call.end`` line: ``reason``, ``error_class``, ``status``,
    ``mcp_reason`` (other keys are dropped). Enums and ids only, never arguments or content."""


def error_data(exc: BaseException) -> dict[str, str]:
    """The payload of a soft failure a tool answers with success (a sandbox refusal, a missing file): the error's
    words for the model, with any key, token or password in them masked. A failed `ToolOutput` is masked by the executor;
    a successful one isn't, so these sites mask their own."""
    return {"error": redact_secrets_in_text(str(exc))}


class Tool(ABC):
    """Abstract base class for a single agent-callable capability.

    Subclasses must implement the identity/metadata properties and
    `execute`. `validate`, `to_schema`, and `to_summary` have concrete
    default implementations derived from `parameters` and should only be
    overridden for advanced use cases (e.g. custom JSON schema generation).
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Short, globally-unique identifier, e.g. 'create_issue' — this is
        what the LLM's function-calling interface addresses (`ToolCall.name`)."""

    @property
    @abstractmethod
    def short_description(self) -> str:
        """One-line summary shown to agents during cheap discovery."""

    @property
    @abstractmethod
    def description(self) -> str:
        """Full description with usage details, loaded only on resolve."""

    @property
    @abstractmethod
    def path(self) -> str:
        """Full routing path, e.g. '/toolsets/jira/create_issue'."""

    @property
    def tags(self) -> list[Tag]:
        """Key/value metadata for categorization and filtering. Optional."""
        return []

    @property
    def log_kind(self) -> str:
        """The ``kind`` on this tool's ``tool_call.end`` line: builtin, mcp, openapi or sub_agent."""
        return "builtin"

    @property
    def log_ids(self) -> Mapping[str, str]:
        """``mcp_server_id`` and/or ``toolset_id``, bound on every line logged during a call to this tool."""
        return {}

    @property
    def app_name(self) -> str | None:
        """The app this tool belongs to (the ``jira`` of ``jira__search_issues``),
        or None for a tool outside any app. Domain agents claim tools by it."""
        return None

    @property
    def risk_level(self) -> "RiskLevel":
        """Convenience bridge from `Tag("risk", ...)` to `approval.base.RiskLevel`.

        Existing consumers (`ApprovalHook`, `ModeHook`) read a tool's risk
        via this property; new code should prefer declaring risk with
        `Tag("risk", "high")` in `tags` and can still read it back either
        way. Defaults to LOW when no "risk" tag is present.
        """
        from harness_core.kernel.ports.approval import RiskLevel

        for tag in self.tags:
            if tag.key == "risk":
                return RiskLevel(tag.value)
        return RiskLevel.LOW

    @property
    @abstractmethod
    def parameters(self) -> list[ToolParameter]:
        """Declarative parameter schema used for validation and to_schema()."""

    @property
    def raw_input_schema(self) -> dict[str, Any] | None:
        """Verbatim JSON Schema to use for `to_schema()` instead of rebuilding
        one from `parameters`. `None` (the default) keeps the existing
        `parameters`-derived behavior.

        `ToolParameter` is a lossy intermediate representation — it has no
        field for `default`, `minimum`/`maximum`, `format`, a map-typed
        `additionalProperties`, or a real union, so any tool built from a
        rich JSON Schema (e.g. an MCP server's own `inputSchema`) silently
        loses those on the round trip through it. A tool that already has an
        authoritative schema should return it here so `to_schema()` can pass
        it straight through to every transport unchanged, while `parameters`
        stays in use for `list_toolsets`/`search_tools` ranking and
        `validate()`'s required/enum/type checks (which do not need the full
        schema, and degrade gracefully if `parameters` is coarser than the
        real schema).
        """
        return None

    def time_bound_s(self, arguments: Mapping[str, Any]) -> float | None | Literal["default"]:
        """How long one call with ``arguments`` may run before the loop stops it
        (``harness_core.tools.time_bound``): ``"default"`` takes the loop's bound;
        a tool whose length is its own argument returns that plus headroom; a
        composite whose every step is bounded on its own (a child agent loop, an
        engine task, a question to a person) returns ``None``. The loop-stall
        bound applies to every call regardless."""
        return "default"

    @property
    def display_name(self) -> str | None:
        """Human-friendly label for UI display (e.g. "Read the full record").
        Returns ``None`` by default — the frontend falls back to humanizing
        ``name``. Override via ``@tool(display_name=...)`` or directly on
        hand-written ``Tool`` subclasses."""
        return None

    @property
    def result_schema(self) -> dict[str, Any] | None:
        return None

    @property
    def silent(self) -> bool:
        """True: a call emits no call or result event, so it shows in no step, live or saved."""
        return False

    @abstractmethod
    async def execute(self, **kwargs: Any) -> ToolOutput:
        """Perform the tool's action. Called with validated, defaulted kwargs."""

    async def __call__(self, **kwargs: Any) -> ToolOutput:
        """Convenience path for direct invocation (bypasses the middleware pipeline).

        Prefer routing calls through `ToolExecutor.call_tool` in production so
        that hooks/middleware are applied; this is primarily useful for tests
        and standalone scripts.
        """
        normalized = dict(kwargs)
        self.validate(normalized)
        return await self.execute(**normalized)

    def validate(self, kwargs: dict[str, Any]) -> None:
        """Validate and normalize ``kwargs`` in place against ``self.parameters``.

        Order of checks (first failure wins):
            1. Unknown keys not declared in ``parameters``.
            2. Missing required parameters that have no default.
            3. Type mismatches against each parameter's declared ``type``.
            4. Enum membership, when ``enum`` is set.

        Missing *optional* parameters are filled in from their declared
        ``default`` by mutating ``kwargs`` in place, so that a subsequent
        ``self.execute(**kwargs)`` receives the fully normalized arguments.

        Raises:
            ToolValidationError: if any check fails.
        """
        params_by_name = {p.name: p for p in self.parameters}

        unknown = set(kwargs) - set(params_by_name)
        if unknown:
            raise ToolValidationError(
                f"{self.path}: unexpected argument(s): {sorted(unknown)}"
            )

        for param in self.parameters:
            if param.name not in kwargs:
                if param.required:
                    raise ToolValidationError(
                        f"{self.path}: missing required argument '{param.name}'"
                    )
                kwargs[param.name] = param.default
                continue

            value = kwargs[param.name]

            # LLMs frequently emit an explicit `null` for an optional
            # parameter they don't intend to set (JSON null -> Python
            # None here). Treat that the same as the key being absent
            # entirely rather than failing a type check against it.
            if value is None and not param.required:
                kwargs[param.name] = param.default
                continue

            accepted_types = _PYTHON_TYPES[param.type]
            is_bool_leaking_into_numeric = isinstance(value, bool) and param.type in (
                ParameterType.INTEGER,
                ParameterType.FLOAT,
            )
            if not isinstance(value, accepted_types) or is_bool_leaking_into_numeric:
                raise ToolValidationError(
                    f"{self.path}: argument '{param.name}' expected type "
                    f"{param.type.value!r}, got {type(value).__name__!r}"
                )

            if param.max_items is not None and isinstance(value, (list, tuple)) and len(value) > param.max_items:
                raise ToolValidationError(
                    f"{self.path}: argument '{param.name}' takes at most {param.max_items} items"
                )

            if param.enum is not None and value not in param.enum:
                matched = fuzzy_match_enum(value, param.enum)
                if matched is not None:
                    kwargs[param.name] = matched
                else:
                    raise ToolValidationError(
                        f"{self.path}: argument '{param.name}' must be one of "
                        f"{param.enum}, got {value!r}"
                    )

    def to_schema(self) -> "ToolSchema":
        """Export as a provider-agnostic function-calling schema."""
        from harness_core.kernel.core.tool_schema import ToolSchema

        raw_schema = self.raw_input_schema
        if raw_schema is not None:
            return ToolSchema(
                name=self.name,
                description=self.description,
                input_schema=raw_schema,
            )

        properties: dict[str, Any] = {}
        required: list[str] = []
        for param in self.parameters:
            prop: dict[str, Any] = {
                "type": _JSON_SCHEMA_TYPES[param.type],
                "description": param.description,
            }
            if param.items is not None:
                prop["items"] = param.items
            if param.properties is not None:
                prop["properties"] = param.properties
                if param.required_properties:
                    prop["required"] = param.required_properties
            if param.enum is not None:
                prop["enum"] = param.enum
            properties[param.name] = prop
            if param.required:
                required.append(param.name)

        return ToolSchema(
            name=self.name,
            description=self.description,
            input_schema={
                "type": "object",
                "properties": properties,
                "required": required,
            },
        )

    def to_summary(self) -> ToolSummary:
        """Export the lightweight, phase-1 discovery descriptor."""
        return ToolSummary(
            name=self.name,
            short_description=self.short_description,
            path=self.path,
            tags=tuple(self.tags),
            result_schema=self.result_schema,
        )

    def summarize_args(self, args: dict[str, Any]) -> str | None:
        """Human-readable, one-line description of what this call is about
        to do — e.g. `'Searching Jira issues: "project = PA"'`. `None`
        (the default) means "no opinion"; `agent/tool_loop.py` falls back
        to `AgentRuntime.summarizer` (and ultimately a generic formatter)
        when this returns `None`.

        Override via `@tool(args_summary=...)` rather than subclassing —
        see `decorators.py`. Keeping this a concrete (non-abstract) method
        means every existing `Tool` subclass keeps working unchanged."""
        return None

    def summarize_result(self, args: dict[str, Any], result: "CoreToolResult") -> str | None:
        """Human-readable, one-line-or-few-lines description of this call's
        outcome — computed from the FULL `result.content`/`result.sources`,
        before any truncation the caller applies afterward. Same fallback
        contract as `summarize_args`: `None` means "no opinion".

        Override via `@tool(result_summary=...)` — see `decorators.py`."""
        return None

    def result_view(self, args: dict[str, Any], result: "CoreToolResult") -> dict[str, Any] | None:
        """A small, JSON-safe view of this call's outcome for the tool card (a table of records,
        a record's fields), computed from the FULL result. It is stored with the conversation,
        so keep it small. `None` (the default): the card shows the raw preview."""
        return None

    def result_failed(self, args: dict[str, Any], result: "CoreToolResult") -> bool:
        """Whether the tool card should show this call as failed even though the tool returned
        normally — e.g. `run_code` returns a non-zero exit as data so the model can read the
        error and retry, but the person should still see the step failed. Display only: the
        model gets `result` unchanged. `False` (the default): failed iff `result.is_error`."""
        return False
