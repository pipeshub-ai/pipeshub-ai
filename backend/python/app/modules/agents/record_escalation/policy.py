"""
Candidate-selection policy and prompt-policy text for record escalation.

Three pure functions:
- needs_whole_document: boolean from intent marker or conservative regex.
- build_candidates: which records to offer for full-fetch.
- policy_text: the shared instruction block injected into system prompts.

No I/O, no LLM, no thresholds.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from app.modules.agents.record_escalation.models import (
    FetchCandidate,
    FetchPlan,
)

# ---------------------------------------------------------------------------
# Fallback signal — used only when the intent call produced no marker
# (quick mode sets skip_intent, and a failed intent call yields no marker).
# ---------------------------------------------------------------------------
# Matches CLASSES of request, not scenarios. Listing scenarios ("compare two
# reports", "read the full contract") is unbounded and misses the next phrasing
# nobody thought of — "summarize this", "what are the risks here" both slipped
# through an earlier scenario-matching version of this. What actually
# distinguishes the two cases is whether the answer is a property of the whole
# document, and that shows up in the request as an aggregative OPERATION
# (summarize, review, compare), an aggregative OBJECT (risks, obligations, key
# points — things you can only enumerate if you have seen everything), or an
# explicitly exhaustive SCOPE (all/every/entire + a document noun).
#
# Recall is worth more than precision here: a false positive costs a bounded
# candidate list the model is free to ignore, while a false negative leaves the
# model unable to see that it holds 4 of 87 blocks.

# Operations that are whole-scope by construction — you cannot summarize or
# review part of a document and call it a summary or a review.
_AGGREGATIVE_OPERATION = r"""
      summar (?: y | ies | ise[ds]? | ize[ds]? | ising | izing )
    | overview | synops[ie]s | abstract | recap | tl;?\s*dr
    | outline | breakdown | brief \s+ me
    | walk \s+ (?: me \s+ )? through
    | review | audit | assess (?: ment )? | apprais (?: e | al )
    | evaluat (?: e | ion ) | analy (?: se | ze | sing | zing | sis )
    | critique | compar (?: e | ison ) | contrast
    | due \s+ diligence | deep \s+ dive
    | run -? downs? | low -? downs? | round -? ups? | gist | pr[eé]cis
    | sum (?: s | med | ming )? \s+ (?: it \s+ | this \s+ | that \s+ )? up
"""

# Things that can only be reported by having seen the whole document: naming
# "the risks" implies none were missed.
_AGGREGATIVE_OBJECT = r"""
      risks? | issues? | gaps? | concerns? | red \s+ flags? | blockers?
    | obligations? | liabilit (?: y | ies ) | clauses? | provisions?
    | requirements? | deadlines? | milestones? | deliverables?
    | penalt (?: y | ies ) | exclusions? | caveats? | assumptions?
    | highlights
    | (?: key | main | important | major ) \s+
      (?: points? | takeaways? | findings? | themes? | terms? | details? | ideas? )
    | takeaways? | findings? | conclusions? | recommendations?
    | action \s+ items? | next \s+ steps?
    | pros \s+ and \s+ cons | strengths? | weaknesses?
"""

# Generic verbs — document-scoped only in the company of a document noun or an
# exhaustive scope, so they are not sufficient on their own ("explain how to
# reset my password" is not a whole-document request).
_WEAK_OPERATION = r"""
      explain | describe | interpret | unpack
    | list | enumerate | extract | identify | highlight | find | catalogue
    | read | go \s+ (?: over | through ) | look \s+ (?: over | through )
"""

_EXHAUSTIVE_SCOPE = r"""
      all | every | each | entire | whole | complete | completely
    | comprehensive (?: ly )? | thorough (?: ly )? | exhaustive (?: ly )?
    | full | fully | end-to-end | in \s+ detail | detailed
"""

_DOCUMENT_NOUN = r"""
      document | doc | file | record | report | contract | agreement | policy
    | paper | deck | memo | minutes | transcript | spec (?: ification )?
    | attachment | pdf | page | pages | chapter | chapters | section | sections
    | text | content | it | this | that
"""

# A kind of document asked for whole: "the" (or "this", "my"…) and a scope word before it, at most one other word
# between ("the full notice", "the whole signed invoice"), and nothing after it but the end, punctuation or a small
# function word ("the full letter from Lindqvist"). A kind followed by another noun is a field or another thing ("the
# full invoice number", "the full notice period", "the entire charter school"), and one without a determiner is an
# idiom ("give full notice", "in full receipt of"). "The whole thing" is the whole of whatever was named.
_WHOLE_KIND = r"""
      (?: whole | entire ) \s+ thing
    | (?: the | this | that | my | our | your | their ) \s+ (?: whole | entire | full | complete ) \s+
      (?: (?! (?: the | a | an | this | that ) \b ) [a-z'-]+ \s+ )?
      (?: notice | letter | handbook | guide | runbook | playbook | charter | certificate
        | invoice | receipt | statement | proposal | postmortem | addendum ) s?
      (?= \s* (?: $ | [.,;:!?)] | (?: from | about | for | on | to | with | in | at | we | you | they | i | it | that
                                   | which | please | pls | and | or | so | again ) \b ) )
"""


def _alt(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{pattern})\b", re.IGNORECASE | re.VERBOSE)


# Long words that ask for the whole of something, matched with one typo (a letter wrong, missing, extra, or two
# swapped: "overveiw", "summarsie"). Short words are left exact: one edit turns them into other words. An operation's
# typo counts as the operation; a scope's typo only as the scope, so it still needs a document beside it.
_TYPO_TOLERANT_OPERATIONS: tuple[str, ...] = (
    "overview", "summary", "summarise", "summarize", "summarised", "summarized", "rundown", "breakdown", "synopsis",
)
_TYPO_TOLERANT_SCOPES: tuple[str, ...] = ("comprehensive",)
# Real words one edit from a target, which mean something else.
_NOT_TYPOS: frozenset[str] = frozenset({"summery", "sundown", "rundowns", "breakdowns", "overviews", "synopses"})
_WORD_RE = re.compile(r"[a-z]+")
# Three or more of one letter typed for emphasis ("fulll", "alll"): two, so the word is read as meant.
_REPEATED_RE = re.compile(r"([a-z])\1{2,}", re.IGNORECASE)


def _one_edit_apart(word: str, target: str) -> bool:
    if word == target or abs(len(word) - len(target)) > 1:
        return False
    if len(word) == len(target):
        diff = [i for i, (a, b) in enumerate(zip(word, target)) if a != b]
        return len(diff) == 1 or (
            len(diff) == 2 and diff[1] == diff[0] + 1
            and word[diff[0]] == target[diff[1]] and word[diff[1]] == target[diff[0]]
        )
    short, long_ = (word, target) if len(word) < len(target) else (target, word)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def _misspelt(text: str, targets: tuple[str, ...]) -> bool:
    return any(
        len(word) >= 7 and word not in _NOT_TYPOS and any(_one_edit_apart(word, target) for target in targets)
        for word in _WORD_RE.findall(text.lower())
    )


_AGGREGATIVE_OPERATION_RE = _alt(_AGGREGATIVE_OPERATION)
_AGGREGATIVE_OBJECT_RE = _alt(_AGGREGATIVE_OBJECT)
_WEAK_OPERATION_RE = _alt(_WEAK_OPERATION)
_EXHAUSTIVE_SCOPE_RE = _alt(_EXHAUSTIVE_SCOPE)
_DOCUMENT_NOUN_RE = _alt(_DOCUMENT_NOUN)
_WHOLE_KIND_RE = _alt(_WHOLE_KIND)


def needs_whole_document(marker: str | None, *texts: str) -> bool:
    """
    Return True if answering this request plausibly depends on whole-document
    content rather than on a locatable passage.

    Args:
        marker: The WHOLE_DOCUMENT marker from the intent call ("yes"/"no"), or
                None when the intent call was skipped or produced no marker.
                A real model judgment, so it wins outright when present.
        *texts: Request texts, used only when `marker` is None.

    The fallback is class-based (see the module constants above), not a list of
    known request shapes: it fires on aggregative operations, aggregative
    objects, or an exhaustive scope applied to a document. It biases toward
    True because a false positive only costs a candidate list the model can
    ignore, whereas a false negative hides coverage information it needs.
    """
    if marker is not None:
        return marker.lower().strip() == "yes"

    combined = _REPEATED_RE.sub(r"\1\1", " ".join(t for t in texts if t))
    if not combined.strip():
        return False

    if _AGGREGATIVE_OPERATION_RE.search(combined) or _misspelt(combined, _TYPO_TOLERANT_OPERATIONS):
        return True
    if _AGGREGATIVE_OBJECT_RE.search(combined):
        return True

    document_scoped = bool(_DOCUMENT_NOUN_RE.search(combined))
    exhaustive = bool(_EXHAUSTIVE_SCOPE_RE.search(combined)) or _misspelt(combined, _TYPO_TOLERANT_SCOPES)
    if (exhaustive and document_scoped) or _WHOLE_KIND_RE.search(combined):
        return True
    return bool(_WEAK_OPERATION_RE.search(combined)) and (document_scoped or exhaustive)


# The candidate list is a relevance gate, so the summary must carry enough to
# judge one. Kept well under the summary's full length: the extraction prompt
# front-loads type/subject/parties/date into the first sentences for this reason.
_CANDIDATE_SUMMARY_CHARS = 600


def build_candidates(
    *,
    coverage: dict[str, tuple[int, int]],
    records_in_relevance_order: Sequence[dict[str, Any]],
    already_fetched_ids: set[str],
    max_candidates: int = 8,
) -> FetchPlan:
    """
    Build a FetchPlan from records that are incomplete and not yet fetched.

    Ordering follows `records_in_relevance_order` — the upstream relevance
    ranking from final_results (before the display sort).  Each record appears
    at most once.

    Exclusion reasons are recorded for logging only and never shown to the model.
    """
    candidates: list[FetchCandidate] = []
    excluded: list[tuple[str, str]] = []
    seen_record_ids: set[str] = set()

    for record in records_in_relevance_order:
        if len(candidates) >= max_candidates:
            break

        record_id: str | None = record.get("id")
        if not record_id:
            continue
        if record_id in seen_record_ids:
            continue
        seen_record_ids.add(record_id)

        if record_id in already_fetched_ids:
            excluded.append((record_id, "already fetched"))
            continue

        cov = coverage.get(record_id)
        if cov is None:
            excluded.append((record_id, "not in coverage"))
            continue

        blocks_held, blocks_total = cov
        if blocks_total > 0 and blocks_held >= blocks_total:
            excluded.append((record_id, "all blocks already retrieved"))
            continue

        # Metadata for the candidate list — from context_metadata / semantic_metadata.
        record_name = record.get("record_name") or record.get("recordName") or ""
        sem = record.get("semantic_metadata") or {}
        topics: tuple[str, ...] = tuple(sem.get("topics") or [])
        summary: str = (sem.get("summary") or "")[:_CANDIDATE_SUMMARY_CHARS]

        candidates.append(
            FetchCandidate(
                record_id=record_id,
                record_name=record_name,
                topics=topics,
                summary=summary,
                blocks_held=blocks_held,
                blocks_total=blocks_total,
            )
        )

    return FetchPlan(
        candidates=tuple(candidates),
        excluded=tuple(excluded),
    )


# Under a full-read policy (enterprise search with THOROUGH_RETRIEVAL), every
# text that tells the model when it may skip a fetch says this instead of
# "the fact is already visible in a block".
ONE_BLOCK_IS_NOT_ENOUGH = (
    "A fact seen in one block still needs the rest of the record when your "
    "answer rests on it: the rest can revise, qualify or complete it."
)


# The only exits a full-read policy leaves; every text that states one uses this.
FULL_READ_SKIP = (
    "you already hold the record in full or nearly so, or its metadata alone "
    "(status, assignee) settles the question"
)


# TARGETED_RETRIEVAL: search shows a few passages per record, so a detail the
# question names is read from the record before it is answered.
def focused_read_policy(tool_ref: str) -> str:
    return (
        "\n\nReading the right part: search shows only a few passages of each "
        "record. When the question asks for a specific detail (an exact value, "
        "version, tag, name, field, setting, rule, status or date) and the "
        "passages you hold point to the record but do not state that detail word "
        f"for word, call `{tool_ref}` with that record_id and a `query` naming "
        "the detail before answering. Prefer that to another broad search once "
        "you know which record holds the answer, and never fill in a detail the "
        "passages only imply."
    )


def policy_text(tool_ref: str, *, read_in_full: bool = False, focused_reads: bool = False) -> str:
    """
    Return the full-record fetch policy injected into system prompts.

    States the decision inline so smaller models that do not follow
    cross-references to function-calling schemas still get the rule.

    Step 1 — relevance: is the record actually about the question? If not, skip.
    Step 2 — fetch by default: if relevant, call `tool_ref` unless the exact
    fact needed is already visible in a block you hold (or metadata alone
    settles a status/assignee-style question). The skip case is a subordinate
    "unless", not a co-equal step — without a gate/judge backstop, giving it
    equal billing reads as permission to stop after step 1.

    `tool_ref` is the tool name the model should call.

    ``read_in_full`` (enterprise search under THOROUGH_RETRIEVAL) narrows the
    skip case to a record already held in full: an answer resting on a fact
    seen in one block used an outdated value or half a list, which the rest
    of the record would have revised or completed.

    ``focused_reads`` (``TARGETED_RETRIEVAL``) adds when to read the part of a
    record that holds a specific detail. Ignored under ``read_in_full``, whose
    rule already reads those records whole.
    """
    skip_case = (
        f"{FULL_READ_SKIP}."
        if read_in_full else
        "the exact fact needed is already visible in a block you hold, or "
        "metadata alone (status, assignee) settles the goal."
    )
    # In the scope sentence, not after the skip clause, where "This covers
    # both..." would read as narrowing the one-block rule to its two cases.
    single_fact = (
        ", and a single fact seen in one block that your answer rests on: the "
        "rest of the record can revise, qualify or complete it"
        if read_in_full else ""
    )
    return (
        f"## Reading Records in Full\n\n"
        f"Search results are ranked fragments, not complete documents. "
        f"`lookup_record`, `navigate`, and `list_files` return even less: "
        f"an ID and metadata, no content at all. Before answering, check "
        f"each record the question is actually about:\n\n"
        f"1. Is the record relevant? If not, skip it.\n"
        f"2. If it is relevant, call `{tool_ref}` with those record_ids in "
        f"ONE call, then answer — UNLESS {skip_case} This covers both no content yet from lookup/"
        f"navigate/list_files, and incomplete coverage for a whole-document "
        f"property (a summary, risks or key points, a comparison, whether it "
        f"mentions something anywhere){single_fact}. Never infer content from a title.\n\n"
        f"A retrieval result may include a candidate list showing how much of "
        f"each record you hold ('you have 4 of 87 blocks'), which tells you "
        f"whether reading further would add anything; use it when present. "
        f"Pass the exact Record ID value(s) shown — never invent IDs."
        + (focused_read_policy(tool_ref) if focused_reads and not read_in_full else "")
    )
