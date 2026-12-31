"""Governance records: what people decided about attribute values. Today they hold verdicts on extracted values.

A verdict either rejects a value a model extracted (it is dropped and not extracted again from that content) or
corrects it (the stored value wins over extraction). Neither ever touches a value the source system gave: no user
value overrides a source value. Review queues, bulk verdicts and certification can be built on
this seam, and so can mappings, value maps and overrides.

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
    #: The key's ``AttributeDefinition.type_gen`` the verdict was made against: after a change of type, a verdict made
    #: under the old one is not applied (``resolver.resolve``).
    type_gen: int = 0


def check_verdict(verdict: Verdict, definition: AttributeDefinition) -> None:
    """Raises ``InvalidVerdict`` for a verdict the key cannot take."""
    if verdict.key != definition.key:
        raise InvalidVerdict("the verdict names another key")
    if verdict.type_gen != definition.type_gen:
        raise InvalidVerdict("the verdict was made against another type of the key")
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
                       value: object = None, *, content_rev: str | None = None) -> bool:
        """Remove a correction (``value`` ignored) or the rejection of ``value``: from content revision
        ``content_rev`` only (``""`` the one that refuses it from any content), or every rejection of it when None.
        False when there was none."""
        ...


class NoGovernanceStore:
    """The default until a store is configured: nothing to read, and a write is refused rather than lost."""

    async def verdicts(self, org_id: str, subject_ids: Sequence[str]) -> Mapping[str, tuple[Verdict, ...]]:
        return {}

    async def put_verdict(self, verdict: Verdict) -> None:
        raise GovernanceUnavailable("no governance store is configured")

    async def withdraw(self, org_id: str, subject_id: str, key: str, action: VerdictAction,
                       value: object = None, *, content_rev: str | None = None) -> bool:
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
                       value: object = None, *, content_rev: str | None = None) -> bool:
        held = self._by_subject.get((org_id, subject_id), [])
        kept = [v for v in held if not _withdrawn(v, key, action, value, content_rev)]
        removed = len(kept) != len(held)
        if held:
            self._by_subject[(org_id, subject_id)] = kept
        return removed


def _withdrawn(v: Verdict, key: str, action: VerdictAction, value: object, content_rev: str | None) -> bool:
    if (v.key, v.action) != (key, action):
        return False
    if action is VerdictAction.CORRECT:
        return True
    return v.value == value and (content_rev is None or v.content_rev == content_rev)


def _same_slot(a: Verdict, b: Verdict) -> bool:
    """Two verdicts one replaces the other: the same key's correction, or the rejection of the same value from the
    same content."""
    if (a.key, a.action) != (b.key, b.action):
        return False
    return a.action is VerdictAction.CORRECT or (a.value == b.value and a.content_rev == b.content_rev)
