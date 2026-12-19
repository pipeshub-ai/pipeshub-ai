"""Governance records: what people decided about attribute values. This slice holds verdicts on extracted values.

A verdict either rejects a value a model extracted (it is dropped and not extracted again from that content) or
corrects it (the stored value wins over extraction). Neither ever touches a value the source system gave: no user
value overrides a source value. Review queues, bulk verdicts and certification can be built on
this seam; mappings, value maps and overrides join it in later slices.

``GovernanceStore`` is the seam. Its graph-backed implementation (org-scoped nodes through ``IGraphDBProvider``, an
append-only change record per write, the verdict and the subject's ``attrRev`` bump in one transaction) lands with
the claim writers; until then ``NoGovernanceStore`` is the default, which holds nothing and refuses writes.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Protocol

from app.modules.attributes.definition import AttributeDefinition, ClaimMethod, Subject

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class VerdictAction(str, Enum):
    REJECT = "reject"
    CORRECT = "correct"


class InvalidVerdict(ValueError):
    pass


class GovernanceUnavailable(RuntimeError):
    """This installation cannot store governance records; never read as "no verdicts were written"."""


@dataclass(frozen=True)
class Verdict:
    org_id: str
    subject_id: str
    key: str
    action: VerdictAction
    #: REJECT: the extracted value refused. CORRECT: the value that replaces extraction.
    value: object
    author_id: str
    at_ms: int
    subject: Subject = Subject.RECORD
    #: REJECT only: the content revision the refused value was read from; empty refuses it from any content.
    content_rev: str = ""


def check_verdict(verdict: Verdict, definition: AttributeDefinition) -> None:
    """Raises ``InvalidVerdict`` for a verdict the key cannot take."""
    if verdict.key != definition.key:
        raise InvalidVerdict("the verdict names another key")
    if ClaimMethod.EXTRACTED not in definition.claim_methods:
        raise InvalidVerdict("only an extracted value takes a verdict")
    if verdict.action is VerdictAction.CORRECT and ClaimMethod.CORRECTION not in definition.claim_methods:
        raise InvalidVerdict("this key takes no corrections")
    if verdict.value is None:
        raise InvalidVerdict("a verdict names a value")
    if verdict.action is VerdictAction.CORRECT and verdict.content_rev:
        raise InvalidVerdict("a correction holds for every content revision")
    if not verdict.org_id or not verdict.subject_id or not verdict.author_id:
        raise InvalidVerdict("a verdict names its org, subject and author")


class GovernanceStore(Protocol):
    async def verdicts(self, org_id: str, subject_ids: Sequence[str]) -> Mapping[str, tuple[Verdict, ...]]:
        """Each subject's verdicts; a subject with none is absent. A store failure raises."""
        ...

    async def put_verdict(self, verdict: Verdict) -> None:
        """A correction replaces the subject's earlier correction of the key; a rejection adds to its rejections."""
        ...

    async def withdraw(self, org_id: str, subject_id: str, key: str, action: VerdictAction,
                       value: object = None) -> bool:
        """Remove a correction (``value`` ignored) or the rejection of ``value``; False when there was none."""
        ...


class NoGovernanceStore:
    """The default until a store is configured: nothing to read, and a write is refused rather than lost."""

    async def verdicts(self, org_id: str, subject_ids: Sequence[str]) -> Mapping[str, tuple[Verdict, ...]]:
        return {}

    async def put_verdict(self, verdict: Verdict) -> None:
        raise GovernanceUnavailable("no governance store is configured")

    async def withdraw(self, org_id: str, subject_id: str, key: str, action: VerdictAction,
                       value: object = None) -> bool:
        raise GovernanceUnavailable("no governance store is configured")


class InMemoryGovernanceStore:
    """The reference implementation: the contract tests run against it, and every store must answer as it does."""

    def __init__(self) -> None:
        self._by_subject: dict[tuple[str, str], list[Verdict]] = {}

    async def verdicts(self, org_id: str, subject_ids: Sequence[str]) -> Mapping[str, tuple[Verdict, ...]]:
        return {s: tuple(found) for s in dict.fromkeys(subject_ids) if (found := self._by_subject.get((org_id, s)))}

    async def put_verdict(self, verdict: Verdict) -> None:
        held = self._by_subject.setdefault((verdict.org_id, verdict.subject_id), [])
        held[:] = [v for v in held if not _same_slot(v, verdict)]
        held.append(verdict)

    async def withdraw(self, org_id: str, subject_id: str, key: str, action: VerdictAction,
                       value: object = None) -> bool:
        held = self._by_subject.get((org_id, subject_id), [])
        probe = Verdict(org_id, subject_id, key, action, value, "-", 0)
        kept = [v for v in held if not _same_slot(v, probe)]
        removed = len(kept) != len(held)
        if held:
            self._by_subject[(org_id, subject_id)] = kept
        return removed


def _same_slot(a: Verdict, b: Verdict) -> bool:
    """Two verdicts one replaces the other: the same key's correction, or the rejection of the same value from the
    same content."""
    if (a.key, a.action) != (b.key, b.action):
        return False
    return a.action is VerdictAction.CORRECT or (a.value == b.value and a.content_rev == b.content_rev)
