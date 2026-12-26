"""Steer a question about a span of time to ``knowledgegraph__search_timeline``.

"What came up between March and May", "how did the migration evolve", "what
was decided over 2026": these need material from every part of the span, and
a plain search returns the top matches overall, which bunch around one moment.
When the timeline tool is granted and the question reads like one of these,
a PRE_AGENT middleware adds a short turn-scoped prompt section pointing at the
tool. The model still chooses its tools; the section only says which one fits.

Detection is a few English patterns over the user's own words, with no model
call: a named span ("between March and May", "since Q2", "over the past few
months", "over 2026"), a question about change over time ("how did X evolve",
"what has been happening"), or a recap verb next to a time cue ("what problems
came up ... in September"). It misses questions with no time words at all;
the tool's own description covers those.

The section is turn-volatile (``extra_sections``), so the cached prompt prefix
is the same whether or not it fires. Enterprise-search chat also skips its
upfront search for such a question (``timeline_replaces_prefetch``), so the
model does not answer from that one bunched result.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.timeline import (
    TIMELINE_TOOL_NAME,
    timeline_summaries_enabled,
)

if TYPE_CHECKING:
    from collections.abc import Collection

    from app.agent_loop_lib.hooks.middleware.context import AgentLifecycleContext
    from app.agents.agent_loop.context import AgentContext

PERIOD_SUMMARY_SECTION = "period_summary"

PERIOD_SUMMARY_HINT = (
    "## Questions About a Span of Time\n"
    "This question asks what happened over a span of time. Gather it with "
    f"`{TIMELINE_TOOL_NAME}`: pass the span the question names as start/end (omit "
    "both when it names none), and keep to the channel, project or ticket it names. "
    "Then answer period by period in date order, citing each period's own blocks. "
    "Search further for any period the timeline leaves thin."
)

_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_YEAR = r"(?:19|20)\d{2}"
# A point in time that is neither a month nor a season: "Q2", "2025", "last quarter".
_PLAIN_POINT = rf"(?:q[1-4](?:\s+{_YEAR})?|{_YEAR}|last (?:week|month|quarter|year))"
_SEASON = r"the (?:summer|spring|autumn|fall|winter)"
# "last March", "this March"; never "may", which is as often a verb.
_NEAR_MONTH = rf"(?:last|this)\s+(?!may\b){_MONTH}"
_POINT_PREFIX = r"(?:(?:early|mid|late|the end of|the start of)[- ]?\s*)?"
# One end of a span: "March", "mid-May 2026", "March 1", "2026-03-01", "Q2",
# "last March", "the summer". Only used after between/from/since, which make
# a month name a date.
_DAY_YEAR = rf"(?:\s+\d{{1,2}}(?:st|nd|rd|th)?\b)?(?:,?\s+{_YEAR})?"
_POINT = (
    rf"{_POINT_PREFIX}(?:\d{{4}}-\d{{2}}-\d{{2}}|{_NEAR_MONTH}{_DAY_YEAR}"
    rf"|{_MONTH}{_DAY_YEAR}|{_PLAIN_POINT}|{_SEASON})\b"
)
# A month name only where it is a date: after a preposition, with a year, or
# with an ordinal day. "so we may 1) fix" is not one.
_DATED_MONTH = (
    rf"(?:(?:in|on|during|since|until|by|from|before|after|through|over|throughout|early|mid|late)"
    rf"[- ]+(?:the\s+)?{_MONTH}|{_NEAR_MONTH}|{_MONTH}\s+(?:{_YEAR}|\d{{1,2}}(?:st|nd|rd|th)\b))"
)
_STRETCH = (
    r"the\s+(?:past|last)\s+(?:few\s+|several\s+|couple of\s+|\d+\s+|two\s+|three\s+|six\s+)?"
    r"(?:days|weeks|months|quarters|years)"
)

# Enough on their own: the question names a span or asks how something changed.
_SPAN_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    rf"\bbetween\s+{_POINT}\s+(?:and|to)\s+{_POINT}",
    rf"\bfrom\s+{_POINT}\s+(?:to|until|till|through)\s+{_POINT}",
    rf"\b(?:since|over|during|throughout)\s+(?:{_STRETCH}|(?:all of\s+)?{_YEAR}"
    r"|the (?:year|quarter|month|summer|spring|autumn|fall|winter))\b",
    r"\bacross\s+(?:our|the|all(?:\s+(?:of\s+)?(?:our|the))?)?\s*(?:recent|past|last)\b",
    r"\bover\s+time\b",
    r"\btime\s?line\s+(?:of|for)\b|\bchronolog\w*|\bhistory of\b|\bblow[- ]by[- ]blow\b",
    r"\bhow\s+(?:has|have|did|do)\b[^?.]{0,80}?\b(?:evolve[ds]?|progress(?:ed)?|develop(?:ed)?"
    r"|unfold(?:ed)?|play(?:ed)? out|change[ds]? over)\b",
    r"\bwhat\s+(?:has\s+)?(?:been happening|was going on|has been going on|went on)\b",
))

# A recap, or a question about what came up, counts only next to a time cue:
# "what problems came up" alone is as often about one document.
_RECAP_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"\b(?:recap|summari[sz]e|summary of|catch me up|walk me through|run me through|overview of)\b",
    r"\bwhat\s+(?:happened|has happened)\b",
    r"\bwhat\s+(?:problems|issues|concerns|gaps|blockers|risks|decisions|changes|updates|complaints)\b"
    r"[^?.]{0,60}?\b(?:came up|come up|were raised|got raised|were made|happened|were there"
    r"|have there been|did we (?:hit|see|get))\b",
    r"\bwhat\s+(?:was|were|has been|have been)\s+(?:decided|agreed|discussed|committed)\b",
    r"\bwhat\s+did\s+we\s+(?:commit|agree|promise|decide|tell|send|quote)\b",
    r"\bwhere\s+(?:are|did|do|have)\s+we\s+(?:stand|end(?:ed)? up|got(?:ten)? to|with)\b",
    r"\b(?:went|gone|go) quiet\b",
))
_TIME_CUE = re.compile(
    # No seasons here: "the fall migration", "the spring launch". They count
    # after since/over/during/throughout (_SPAN_PATTERNS) and in a span.
    rf"\b(?:{_DATED_MONTH}|{_PLAIN_POINT}|since\s+(?:then|{_POINT})|recent(?:ly)?|lately|so far"
    r"|this (?:year|quarter|month)|past (?:few )?(?:weeks|months|year))\b",
    re.IGNORECASE,
)


# A year or date that names a thing, not a period, and so is no time cue: a year inside an identifier
# ("IA-2026-07", "SA-2027-004"), a year after a capitalised word that is not the question's first
# ("Policy Manual 2027"; not a month, a quarter or a recap word), and a date after a noun it dates
# ("the board meeting of 10 December 2026", "the letter dated May 3").
_NOT_A_PERIOD = re.compile(
    rf"\b(?!q[1-4]\b|h[12]\b)(?-i:[A-Z][A-Z0-9]*)(?:[-/][a-z0-9]+)*[-/]{_YEAR}(?:[-/][a-z0-9]+)*\b"
    rf"|(?<=\w )(?!{_MONTH}\b|q[1-4]\b)(?-i:[A-Z])[a-z]*\s+{_YEAR}\b"
    r"|\b(?:meeting|call|letter|minutes|pack|memo|invoice|order|session|workshop|visit|email|notice|report)"
    rf"\s+(?:of|dated)\s+(?:the\s+)?(?:\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}|{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?)"
    rf"(?:,?\s+{_YEAR})?\b",
    re.IGNORECASE,
)


def asks_for_period_summary(query: str | None, *, years_in_names: bool = True) -> bool:
    """Whether ``query`` asks what happened over a span of time. ``years_in_names=False`` reads a year or date that
    names a document (`_NOT_A_PERIOD`) as no time cue."""
    if not query or not query.strip():
        return False
    if any(pattern.search(query) for pattern in _SPAN_PATTERNS):
        return True
    cues = query if years_in_names else _NOT_A_PERIOD.sub(" ", query)
    return any(pattern.search(query) for pattern in _RECAP_PATTERNS) and bool(_TIME_CUE.search(cues))


def timeline_replaces_prefetch(query: str | None, granted: Collection[str] | None = None) -> bool:
    """Whether enterprise-search chat skips its one upfront search for this
    question. That search is the top matches overall, bunched around one
    moment; handed to the model as the context to answer from, it would be the
    summary the timeline exists to replace. The model searches with the
    timeline tool instead, pointed there by the hint section.

    ``granted`` is the turn's tool set where its mode fixes one (an AI mode's
    profile); None is the turn's own grant, which holds the timeline tool
    wherever the switch is on, and is read exactly as before. A set without the
    timeline tool keeps the search: nothing would replace it, and the turn
    would answer from nothing. A set with it does not read a year that names a
    document ("Policy Manual 2027", "IA-2026-07") as a period."""
    if granted is not None and TIMELINE_TOOL_NAME not in granted:
        return False
    # shortcut: names with a year read as periods on the turn's own grant (cloud), as they always have; apply
    # `_NOT_A_PERIOD` there too once cloud's behaviour may change.
    return timeline_summaries_enabled() and asks_for_period_summary(query, years_in_names=granted is None)


def _timeline_granted(scope: Any) -> bool:  # noqa: ANN401
    registry = scope.runtime.tool_registry
    if registry is None or not registry.has(TIMELINE_TOOL_NAME):
        return False
    names = scope.spec.tool_names
    return not names or TIMELINE_TOOL_NAME in names


def period_summary_section(scope: Any, query: str | None) -> str | None:  # noqa: ANN401
    """The hint section for the top-level run of a question about a span, when
    that run can call the timeline tool; None otherwise. Both loops add it."""
    if (
        scope is not None
        and not scope.identity.parent_run_id
        and asks_for_period_summary(query)
        and _timeline_granted(scope)
    ):
        return PERIOD_SUMMARY_HINT
    return None


def period_summary_hint(context: AgentContext) -> Any:  # noqa: ANN401
    """PRE_AGENT middleware: ``period_summary_section`` on the legacy loop."""

    async def _middleware(ctx: AgentLifecycleContext, next_fn: Any) -> None:  # noqa: ANN401
        hint = period_summary_section(ctx.scope, context.query)
        if hint is not None:
            ctx.scope.extra_prompt_sections[PERIOD_SUMMARY_SECTION] = hint  # pyright: ignore[reportOptionalMemberAccess]
        await next_fn()

    return _middleware


__all__ = [
    "PERIOD_SUMMARY_HINT",
    "PERIOD_SUMMARY_SECTION",
    "asks_for_period_summary",
    "period_summary_hint",
    "period_summary_section",
    "timeline_replaces_prefetch",
]
