"""Whether a reader may read a record now (H1): the check retrieval applies, made again at a raw read.

A request's record map (``virtual_record_id_to_result``) is filled by more than retrieval: a fetch by a
model-named id, the Slack thread tool, history attachments, a child run's records and the journal's citation
deltas restored on resume. An entry may also outlive a revocation, an expired publication or a removed share.
So a raw read of any record decides access when it happens, the way retrieval admits it (P2.13
``effective_scope``):

- publications off: the retrieval principal's own access;
- a principal reading as itself: its own access, else a live publication that discloses the record to it;
- a service-account agent (retrieving as its creator on a caller's behalf): the creator's own access, and then
  the caller's own access or a live publication to the caller. The creator's clearance never opens a record the
  caller could not see.

A service agent's run reads as the agent, but the files the person asking uploaded to the chat are theirs: the ids
``asker_uploads`` names, asked at every decision, are the person's own to read. It only adds: every other id is
decided as above.

Many ids are decided together (H2): one call of main's access check (``check_access``, #4255) per principal, and
the principal's publications read once, whatever the number of ids.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Protocol

from app.core.org_context import spawn_in_request
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.knowledge.service import KnowledgePublications
from harness_core.knowledge.publications import ReadGrant

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable, Sequence
    from collections.abc import Set as AbstractSet

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from harness_core.knowledge.publications import ReadDecision

    # Of the ids asked, the asker's own uploads to the chat (``ops/scope.askers_own_uploads``); a failed read raises.
    AskerUploads = Callable[[Sequence[str]], Awaitable[AbstractSet[str]]]


class PublicationReads(Protocol):
    async def enabled(self) -> bool: ...

    async def read_grants(
        self, user_id: str | None, org_id: str, record_ids: Sequence[str], *, own: AbstractSet[str]
    ) -> dict[str, ReadGrant]: ...


class RecordReadGate:
    def __init__(
        self,
        graph: IGraphDBProvider,
        org_id: str,
        user_id: str,
        *,
        caller_user_id: str | None = None,
        publications: PublicationReads | None = None,
        asker_uploads: AskerUploads | None = None,
    ) -> None:
        # Every id is decided by main's one access check: retrieval cites by the same one (SYNC4 S7).
        self._graph = graph
        self._org_id = org_id
        self._user_id = user_id
        self._caller = caller_user_id if caller_user_id and caller_user_id != user_id else None
        self._publications: PublicationReads = publications or KnowledgePublications(
            graph, getattr(graph, "config_service", None)
        )
        self._asker_uploads = asker_uploads
        self._on: asyncio.Future[bool] | None = None

    async def decide(self, record_id: str) -> ReadDecision:
        """``own``, ``published_full``, ``published_answer_only`` or ``denied``; a failed check raises, and so
        does one that could not decide this record."""
        grant = (await self.decide_grants([record_id]))[record_id]
        if grant.undecided:
            raise PermissionVerificationUnavailableError()
        return grant.decision

    async def decide_many(self, record_ids: Sequence[str]) -> dict[str, ReadDecision]:
        """The decision on every id at once, for a list. A failed check raises for all of them, and so do ids that
        only publications nobody could read might open. A record the check could not decide comes as ``denied``;
        ``ReadGrant.undecided`` tells the two apart."""
        grants = await self.decide_grants(record_ids)
        if left_out := [rid for rid in dict.fromkeys(record_ids) if rid not in grants]:
            grants |= await self.decide_grants(left_out)  # none of them is the reader's own, so this raises again
        return {rid: grant.decision for rid, grant in grants.items()}

    async def decide_grants(self, record_ids: Sequence[str]) -> dict[str, ReadGrant]:
        """``decide_many`` with the publication behind each published decision (the caller's, for a
        service-account agent): a record served through a publication carries it into the record map (H4).
        Where the publications cannot be read, the ids only they could open are left out; asked alone, they raise."""
        ids = list(dict.fromkeys(record_ids))
        if not ids:
            return {}
        theirs = await self._asker_uploads(ids) if self._asker_uploads is not None else frozenset[str]()
        rest = [rid for rid in ids if rid not in theirs]
        grants = {rid: ReadGrant("own") for rid in ids if rid in theirs}
        return grants | await self._reader_grants(rest) if rest else grants

    async def _reader_grants(self, ids: list[str]) -> dict[str, ReadGrant]:
        own, undecided = await self._readable(self._user_id, ids)
        if not await self._publications_on():
            grants = {rid: ReadGrant("own" if rid in own else "denied") for rid in ids}
            return _marked(grants, undecided)
        if self._caller is None:
            return _marked(await self._publications.read_grants(self._user_id, self._org_id, ids, own=own), undecided)
        grants = {rid: ReadGrant("denied") for rid in ids if rid not in own}
        opened = [rid for rid in ids if rid in own]
        if opened:
            caller_own, callers_undecided = await self._readable(self._caller, opened)
            grants |= await self._publications.read_grants(self._caller, self._org_id, opened, own=caller_own)
            undecided |= callers_undecided
        return _marked(grants, undecided)

    async def bounded_by_caller(self) -> bool:
        """Whether the caller's own access bounds what this gate admits as ``own``: a service-account agent's search,
        with publications on (with them off the reader's access alone decides, as in retrieval)."""
        return self._caller is not None and await self._publications_on()

    async def _readable(self, user_id: str, record_ids: list[str]) -> tuple[frozenset[str], frozenset[str]]:
        """The ids the user may access by main's one access check (#4255), and those it could not decide; a failed
        read raises, an unknown user reads nothing."""
        user = await self._graph.get_user_by_user_id(user_id, raise_on_error=True, org_id=self._org_id)
        user_key = (user or {}).get("_key") or (user or {}).get("id")
        if not user_key:
            return frozenset(), frozenset()
        found = await self._graph.check_access(user_key, self._org_id, node_ids=record_ids)
        return frozenset(found.node_ids), frozenset(found.undecided)

    async def _publications_on(self) -> bool:
        # Read once per gate: one fetch call decides every id under the same setting.
        if self._on is None:
            self._on = spawn_in_request(self._publications.enabled())
        return await self._on


def _marked(grants: dict[str, ReadGrant], undecided: AbstractSet[str]) -> dict[str, ReadGrant]:
    """``grants`` with each denial of an undecided record marked as such; a publication may still open one."""
    return {
        rid: replace(grant, undecided=True) if grant.decision == "denied" and rid in undecided else grant
        for rid, grant in grants.items()
    }


__all__ = ["PublicationReads", "RecordReadGate"]
