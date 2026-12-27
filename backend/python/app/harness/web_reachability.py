"""``fetch_url``'s side of WP83-FU-3: a page from an address only the organization reaches is not public.

The page fetch is an unauthenticated GET that refuses every private address (FG2), so its pages are public web content
(``WEB_RULE``) unless the org's ``PublicReachability`` says where it was read from is org-only: a host by name, or an
address in a range the org declared. Both are the fetch's own word (``ToolExecution.read_hosts``: the host asked for and
the one that answered; ``read_addresses``: what it connected to), never read out of the answer, whose text a stranger may
have written, and never looked up again here. An answer without hosts is not cleared while the org declares anything, nor
one without addresses while it declares ranges. Then the result is claimed ``unknown``
(``ProvenanceStamp``'s review, before anything decides or caches it), and a later send outside the organization asks as
after any private read. Such a page, or one nobody could check, names no source either: ``mark_org_only_reads`` notes that
for every call of the run, a sub-agent's among them, whose results reach the run without a provenance of their own.
``repository_fetch`` asks the same classifier for its clones (``app.harness.repositories``).

An org that declares nothing costs nothing here.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from harness_core.effects.types import ToolExecution
from harness_core.kernel.hooks.events import HookEvent
from harness_core.logs import HarnessLog
from harness_core.provenance.types import ResultProvenance
from harness_core.security.reachability import UNREADABLE, PublicReachability
from harness_core.tools.tags import TAG_SINK_NONE, TAG_SINK_SELF

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from pydantic import JsonValue

    from harness_core.journal.types import NewEvent
    from harness_core.kernel.hooks.middleware.context import (
        ToolCallContext,
        ToolResultContext,
    )
    from harness_core.kernel.hooks.middleware.pipeline import Next
    from harness_core.kernel.hooks.registry import HookRegistry
    from harness_core.sandbox.types import EgressDestination

# The page fetch under the names a run's port and the Tool Gateway call it by (``tool_sources.WEB_TOOLS``).
PAGE_FETCH_NAMES: Final = frozenset({"dynamic__fetch_url", "fetch_url"})
# What a page from an org-only address carries: content nobody outside can be said to read, written by its author.
ORG_ONLY_PAGE: Final = ResultProvenance("unknown", "external", ())
_RUN_CODE: Final = "/toolsets/coding_sandbox/run_code"
_LOG = HarnessLog.named("app.harness.web_reachability")


@dataclass
class PageReview:
    """``ResultReview`` for a run: ``reachability`` reads the org's classifier at each call."""

    reachability: Callable[[], Awaitable[PublicReachability]]
    log: HarnessLog = field(default_factory=lambda: _LOG)

    async def __call__(self, name: str, execution: ToolExecution) -> ToolExecution:
        if name not in PAGE_FETCH_NAMES or execution.status != "ok":
            return execution
        if await self.public(execution.read_hosts, execution.read_addresses):
            return execution
        self.log.info("web.page_org_only")
        return dataclasses.replace(execution, provenance=ORG_ONLY_PAGE)

    async def public(self, hosts: Sequence[str], addresses: Sequence[str]) -> bool:
        """Whether a page read from ``hosts`` at ``addresses`` is one anyone could read: none of them is org-only. No
        host known is public only while the org declares nothing."""
        reach = await self.reach()
        if not hosts:
            return not reach.declares
        return not any(reach.org_only(host, addresses) for host in hosts)

    async def reach(self) -> PublicReachability:
        try:
            return await self.reachability()
        except Exception as exc:  # the org's addresses cannot be read: nothing is cleared (fail closed)
            self.log.warning("web.reachability_unread", errorType=type(exc).__name__)
            return UNREADABLE


def _failed_fetch(content: JsonValue) -> bool:
    """``fetch_url``'s own word that it read no page. A page's text can say the same: asked only of an answer without
    hosts."""
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return False
    return isinstance(content, dict) and content.get("ok") is False


def mark_org_only_reads(hooks: HookRegistry, review: PageReview, state: dict[str, Any]) -> None:
    """Notes on the run's ``state`` what a call may have read from an address only the org reaches (``note_unnamed``),
    whoever of the run makes it: a page fetched there or not checked, and, while the org declares any such address, code
    that can reach the network, since nothing says where it went. Code is noted before it runs: the files it leaves are
    registered with its result. Registered after the hooks that refuse a call, so one that never ran is not noted."""
    from app.agents.agent_loop.hooks._tool_naming import resolve_tool_name
    from app.modules.agents.privacy.ledger import note_unnamed

    async def page(ctx: ToolResultContext, next_fn: Next) -> None:
        name, answer = resolve_tool_name(ctx), ctx.tool_response
        if name in PAGE_FETCH_NAMES and answer.success and (answer.read_hosts or not _failed_fetch(answer.data)):
            fetched = ToolExecution(
                "ok", answer.data, read_hosts=answer.read_hosts, read_addresses=answer.read_addresses,
            )
            try:
                public = (await review(name, fetched)) is fetched
            except Exception as exc:  # an answer this can't read is not cleared (fail closed)
                review.log.warning("web.page_unchecked", errorType=type(exc).__name__)
                public = False
            if not public:
                note_unnamed(state)
        await next_fn()

    async def code(ctx: ToolCallContext, next_fn: Next) -> None:
        online = TAG_SINK_NONE not in ctx.tags and TAG_SINK_SELF not in ctx.tags
        if online and (await review.reach()).declares:
            note_unnamed(state)
        await next_fn()

    hooks.on(HookEvent.POST_TOOL_USE).use(page)
    hooks.on(HookEvent.PRE_TOOL_USE).use(_RUN_CODE, code)


@dataclass
class SitesOnRecord:
    """An engine run's allowed websites (``RunSites``) as each turn binds them. What its shell reads there is in no
    result the run records, so while the org declares any address only it reaches, or its list can't be read, the run
    says that not all it reads is named (``call_said``), before the turn that can reach a site starts. What approvals go
    by is unchanged."""

    sites: Callable[[], Awaitable[tuple[EgressDestination, ...]]]
    review: PageReview
    append: Callable[[Sequence[NewEvent]], Awaitable[None]]
    _said: bool = field(default=False, init=False)

    async def __call__(self) -> tuple[EgressDestination, ...]:
        from app.harness.citations import citations_event
        from app.harness.labels import call_said

        bound = await self.sites()
        if bound and not self._said and (await self.review.reach()).declares:
            await self.append([citations_event({"skillLabels": [call_said("websites", named=False)]}, log=self.review.log)])
            self._said = True
        return bound


__all__ = ["ORG_ONLY_PAGE", "PAGE_FETCH_NAMES", "PageReview", "SitesOnRecord", "mark_org_only_reads"]
