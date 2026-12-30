from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import config_node_constants
from app.connectors.core.address_policy import connector_public_only
from app.connectors.core.base.source_metadata import prepare_shown_fields
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.knowledge.read_gate import RecordReadGate
from app.models.entities import (
    USER_EMAIL_PLACEHOLDER,
    Record,
    RecordType,
    TicketRecord,
    is_fields_only,
    learn_app_types,
    substitute_user_email,
)
from app.modules.authz.chat_content_access import is_chat_content
from app.modules.demo_data.access import excluded_demo_connector_ids
from app.modules.pipeline.parse_now import (
    CHAT_CONTENT,
    FOLDER,
    READY,
    is_folder_record,
    max_per_call,
    parse_outcome,
)
from app.modules.transformers.blob_storage import (
    BlobStorage,
    StorageDocumentNotFoundError,
)
from app.services.featureflag.platform_settings import parse_now_wait_seconds
from app.services.graph_db.common.record_visibility import (
    is_live_record,
    is_readable_record,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.chat_helpers import (
    _not_admitted,
    accessible_node_ids,
    accessible_node_ids_for_enrichment,
    attach_connector_instance_names,
    collection_map,
    create_record_instance_from_dict,
    enrich_read_records_with_address_links,
    get_record,
    keep_record_text_inside_connection,
    live_record_ids,
)
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import error_text, log_failure
from app.utils.logger import create_logger
from app.utils.not_indexed import (
    FIELDS_NOT_LOADED,
    FIELDS_ONLY,
    record_metadata_lines,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from harness_core.knowledge.errors import PublicationAnswerOnly
from harness_core.knowledge.publications import ReadGrant

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from app.harness.knowledge.read_gate import AskerUploads
    from app.modules.pipeline.parse_now import ParseNow
    from app.utils.chat_helpers import AdmitIds

logger = create_logger(__name__)


class FetchFullRecordArgs(BaseModel):
    """
    Required tool args for fetching full records.
    """
    record_ids: list[str] = Field(
        ...,
        description=(
            "List of Record IDs to fetch. Each Record ID is shown in the 'Record ID:' line "
            "of the record's context metadata in the conversation. "
            "Use ONLY the exact Record IDs from the context — do NOT invent, guess, or reuse example IDs. "
            "Pass ALL record IDs in a single call."
        )
    )
    reason: str = Field(
        default="Fetching full record content for comprehensive answer",
        description="Brief explanation of why the full records are needed (e.g., 'query asks for complete details')."
    )


# Live Jira lines that name other issues, or the project above this one. Read
# with the connector's own credentials, so nothing checks them against a limit.
_LIVE_LINES_NAMING_OTHERS = (
    "* Parent:", "* Parent Link:", "* Linked Issues:", "* Sub-tasks:",
    "* Epic Link:", "* Epic Name:", "* Epic Status:", "* Project:",
)


async def _apply_live_ticket_context_metadata(
    record: dict[str, Any],
    *,
    config_service: ConfigurationService | None,
    graph_provider: IGraphDBProvider | None,
    frontend_url: str | None,
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    org_id: str = "",
    user_id: str = "",
    admit_ids: AdmitIds | None = None,
    admit_links: AdmitIds | None = None,
) -> None:
    """Upgrade ticket context_metadata with live Jira fields (fetch_full_record only).

    For a connected app whose limit does not cover the ticket's whole app, a
    live line that names another issue or the project is left out. An issue the
    turn's people scope (``admit_ids``) does not admit is not named either; if the
    scope cannot answer, none is. ``admit_links``: the same for an issue the ticket
    only links to (neither its parent, epic nor sub-task)."""
    if not config_service:
        return

    record_type = record.get("record_type") or record.get("recordType")
    if record_type != RecordType.TICKET.value:
        return

    record_key = record.get("id") or record.get("_key")
    if not record_key:
        return

    graph_doc = None
    if graph_provider:
        collection = collection_map.get(record_type)
        if collection:
            try:
                graph_doc = await graph_provider.get_document(
                    document_key=record_key,
                    collection=collection,
                )
            except Exception as e:
                logger.warning(
                    "Could not fetch ticket graph doc for live context on %s: %s",
                    record_key,
                    error_text(e),
                )

    record_instance = create_record_instance_from_dict(record, graph_doc)
    if not isinstance(record_instance, TicketRecord):
        return

    issue_ids_named: set[str] = set()

    async def readable_issue_ids(
        connector_id: str, issue_ids: set[str], only_linked: Collection[str] = (),
    ) -> set[str]:
        """External ids of the issues this user may read; none if that cannot be checked."""
        if not graph_provider or not issue_ids:
            return set()
        # shortcut: one lookup per referenced issue, 16 at a time (no batch lookup by
        # external id exists); upgrade when the graph provider gains one.
        gate = asyncio.Semaphore(16)

        async def key_of(ext_id: str) -> str | None:
            async with gate:
                return await graph_provider.get_record_key_by_external_id(ext_id, connector_id)

        keys = await asyncio.gather(*(key_of(i) for i in issue_ids))
        key_to_ext = {k: i for i, k in zip(issue_ids, keys, strict=True) if k}
        ok = set(await accessible_node_ids_for_enrichment(graph_provider, set(key_to_ext), user_id, org_id))
        links = {k for k in ok if key_to_ext[k] in only_linked} if admit_links is not None else set()
        for admit, keys in ((admit_ids, ok - links), (admit_links, links)):
            if admit is None:
                continue
            try:
                ok -= await _not_admitted(admit, keys)
            except Exception:
                logger.warning("Could not check the people for the issues related to %s", record_key, exc_info=True)
                return set()
        issue_ids_named.update(ok)
        return {key_to_ext[k] for k in ok}

    live = await record_instance.to_llm_context_with_live_fields(
        frontend_url=frontend_url,
        config_service=config_service,
        readable_issue_ids=readable_issue_ids,
        public_only_for=lambda connector_id: connector_public_only(graph_provider, connector_id),
    )
    app_id = record.get("connector_id") or record.get("connectorId")
    if connection_sources is not None and app_id not in set(connection_sources.get("apps") or ()):
        # Every such line goes, the ones the record already held included: a
        # record read earlier, unlimited, may carry them in from the live fields.
        live = "\n".join(
            line for line in live.split("\n") if not line.lstrip().startswith(_LIVE_LINES_NAMING_OTHERS)
        )
        issue_ids_named.clear()
    record["context_metadata"] = live
    # The records of the issues that text names, for the list of what the answer read (``note_read_neighbours``).
    record["live_issue_ids"] = sorted(issue_ids_named)


async def _enrich_sql_table_with_fk_relations(
    record: dict[str, Any],
    graph_provider: IGraphDBProvider,
    user_id: str = "",
    org_id: str = "",
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    admit_ids: AdmitIds | None = None,
) -> dict[str, Any]:
    """Add the tables a SQL_TABLE record is linked to by a foreign key.

    Returns a copy of ``record`` with ``fk_parent_record_ids`` and
    ``fk_child_record_ids``: one dict per live related table the user may
    access, with its record id, table name and columns. ``user_id`` and
    ``org_id`` say whose fetch this is; ``connection_sources`` is a connected
    app's limit, and a table outside it is not named; ``admit_ids`` is the turn's people scope, which holds the
    same way.
    """
    from app.config.constants.arangodb import RecordRelations

    record_id = record.get("id") or record.get("record_id")
    if not record_id:
        logger.debug("FK enrichment skipped: no record_id found in record")
        return record

    record_name = record.get("record_name") or record.get("recordName") or ""
    fk_child_ids: list[dict[str, Any]] = []
    fk_parent_ids: list[dict[str, Any]] = []

    try:
        fk_child_ids = list(await graph_provider.get_child_record_ids_by_relation_type(
            record_id, RecordRelations.FOREIGN_KEY.value
        ))
    except Exception as e:
        logger.warning("Could not fetch child record IDs for %s: %s", record_id, error_text(e))

    try:
        fk_parent_ids = list(await graph_provider.get_parent_record_ids_by_relation_type(
            record_id, RecordRelations.FOREIGN_KEY.value
        ))
    except Exception as e:
        logger.warning("Could not fetch parent record IDs for %s: %s", record_id, error_text(e))

    # A related table's id is shown only to a user who may open it (nobody may open a placeholder), and only while
    # it is live: the trash keeps a dropped table's node and FK edges until the
    # purge, so the edge reads still return it.
    def fk_id(entry: dict[str, Any] | str) -> str | None:
        return entry.get("record_id") if isinstance(entry, dict) else entry

    related = {fk_id(e) for e in fk_child_ids + fk_parent_ids} - {None}
    try:
        allowed = await accessible_node_ids(graph_provider, related, user_id, org_id)
    except PermissionVerificationUnavailableError:
        # The related tables are extra context: the record itself is still shown.
        logger.warning("Could not check access to the tables related to %s", record_id, exc_info=True)
        allowed = set()
    allowed &= await live_record_ids(graph_provider, allowed, org_id)
    if connection_sources is not None and allowed:
        from app.modules.retrieval.selection_scope import outside_connection

        try:
            allowed -= await outside_connection(graph_provider, user_id, org_id, allowed, connection_sources)
        except Exception:
            logger.warning("Could not check the limit for the tables related to %s", record_id, exc_info=True)
            allowed = set()
    if admit_ids is not None and allowed:
        try:
            allowed -= await _not_admitted(admit_ids, allowed)
        except Exception:
            logger.warning("Could not check the people for the tables related to %s", record_id, exc_info=True)
            allowed = set()
    fk_child_ids = [e for e in fk_child_ids if fk_id(e) in allowed]
    fk_parent_ids = [e for e in fk_parent_ids if fk_id(e) in allowed]

    # Add FK relations to the record (non-destructive - creates a copy)
    enriched_record = dict(record)
    enriched_record["fk_parent_record_ids"] = fk_parent_ids
    enriched_record["fk_child_record_ids"] = fk_child_ids

    if fk_parent_ids or fk_child_ids:
        logger.info(
            "FK enrichment: enriched SQL_TABLE %s with %d parent and %d child FK relations",
            record_name or record_id, len(fk_parent_ids), len(fk_child_ids)
        )

    return enriched_record


# Concurrency for resolving record ids. Each miss is an ACL check, a graph
# read and a blob download; a handful in flight cuts the wall clock of a
# multi-record fetch without hammering the stores.
_RESOLVE_CONCURRENCY = 5

# Why an id produced no content. Deliberately coarse where it has to be:
# "no access" and "does not exist" share one reason, because distinguishing
# them turns this tool into an existence oracle for records the caller may
# not read. The other two leak nothing and are worth telling the model.
UNAVAILABLE = "not_available"
NOT_INDEXED_YET = "not_indexed_yet"
STORAGE_ERROR = "storage_error"
# The record reached this reader only through an answer_only publication (D21): it may shape an answer, never be
# read in full. Telling the model why leaks nothing it was not already shown.
PUBLICATION_ANSWER_ONLY = PublicationAnswerOnly.reason_code
# Being parsed for this read: it was not ready in time, or this call asked for
# more records to be parsed than it may.
PREPARING = "content_being_prepared"
# A folder, release or iteration: it never has text of its own, and its fields, which the read gives, are all of it.
NO_OWN_CONTENT = "no_own_content"


def _no_own_content_kind(graph_record: dict[str, Any]) -> str | None:
    """The kind of a record indexing marks done without storing anything, by the rules indexing uses; else None."""
    if is_folder_record(graph_record):
        return FOLDER
    return FIELDS_ONLY if is_fields_only(graph_record) else None


def storage_failed(result: dict[str, Any], record_id: str) -> bool:
    """The store failed reading the record (the reader logged it where it failed): a route answers an error, never
    "not found" (docs/logging.md, an outage is not an absence)."""
    return (result.get("unavailable_reasons") or {}).get(record_id) == STORAGE_ERROR

# Seconds between looks at a record being parsed: quick at first, then every 3.
_POLL_STEPS = (1, 1, 2, 2)
_POLL_THEN_EVERY = 3
_GONE = "gone"
_FINISH_GRACE_SECONDS = 2.0  # past the wait budget, for reading what became ready


def _carrying_publication(record: dict[str, Any], grant: ReadGrant) -> dict[str, Any]:
    """``record`` naming the `full` publication it is served through, as retrieval's entries do (P2.13), so the
    turn's label names it and a shared view decides it by that publication's audience (H4). Own access names none."""
    if grant.decision == "published_full" and grant.publication_id and not record.get("publicationId"):
        record["publicationId"] = grant.publication_id
        record["publicationMode"] = "full"
    return record


class _RecordResolver:
    """Turns one record id into a record, or into the reason there isn't one.

    Holds the per-call collaborators — the blob client and the frontend URL
    that used to be rebuilt inside the loop for every record.
    """

    def __init__(
        self,
        *,
        virtual_record_id_to_result: dict[str, Any],
        graph_provider: IGraphDBProvider | None,
        blob_store: BlobStorage | None,
        config_service: ConfigurationService | None,
        org_id: str | None,
        user_id: str | None,
        frontend_url: str | None,
        gate: RecordReadGate | None,
        known_own: set[str] | None = None,
        connection_sources: Mapping[str, Iterable[str]] | None = None,
        parse_now: ParseNow | None = None,
        admit_ids: AdmitIds | None = None,
        admit_links: AdmitIds | None = None,
    ) -> None:
        self._map = virtual_record_id_to_result
        self._connection_sources = connection_sources
        self._admit_ids = admit_ids
        self._admit_links = admit_links
        self._gate = gate
        self._known_own = known_own or set()
        self._graph_provider = graph_provider
        self._blob_store = blob_store
        self._config_service = config_service
        self._org_id = org_id
        self._user_id = user_id
        self._frontend_url = frontend_url
        self._endpoints_read = False
        self._excluded: asyncio.Future[frozenset[str]] | None = None
        self._viewer_email: asyncio.Future[str | None] | None = None
        self._decided: dict[str, ReadGrant] | Exception | None = None
        # Records the caller may read that exist but have no indexed content,
        # by id: their status and metadata, so "not indexed" can name them.
        self.not_indexed: dict[str, dict[str, Any]] = {}
        self._parse_now = parse_now
        self._asked = 0
        self._started_ms: int | None = None
        self._parse_outcomes: dict[str, str] = {}
        # Records this call asked indexing to parse, by id: the document as last read.
        self.waiting: dict[str, dict[str, Any]] = {}

    async def decide(self, record_ids: list[str]) -> None:
        """Decides every id of the fetch in one batch (H2), before any is resolved."""
        if self._gate is None or not record_ids:
            return
        known = {rid: ReadGrant("own") for rid in record_ids if rid in self._known_own}
        rest = [rid for rid in record_ids if rid not in known]
        try:
            self._decided = known | (await self._gate.decide_grants(rest) if rest else {})
        except Exception as exc:
            logger.warning("Access check failed for %d record(s)", len(record_ids), exc_info=True)
            # The caller's own records stay decided; the others are asked again one by one, and fail as unread.
            self._decided = known or exc

    async def _grant(self, record_id: str) -> ReadGrant:
        decided = self._decided
        if isinstance(decided, Exception):
            raise decided
        if decided is not None and record_id in decided:
            return decided[record_id]
        assert self._gate is not None
        return (await self._gate.decide_grants([record_id]))[record_id]

    async def _excluded_apps(self) -> frozenset[str]:
        """The Acme Corp demo, when this person switched it off; read once per fetch.

        Records resolve concurrently, so every caller waits on the same lookup
        rather than reading a placeholder while it is still running.
        """
        if self._excluded is None:
            self._excluded = asyncio.ensure_future(self._read_excluded())
        return await self._excluded

    async def _read_excluded(self) -> frozenset[str]:
        if not (self._config_service and self._graph_provider and self._org_id and self._user_id):
            return frozenset()
        try:
            return await excluded_demo_connector_ids(
                self._graph_provider, self._config_service, self._org_id, self._user_id
            )
        except Exception:
            logger.warning("Demo data setting unreadable for %s", self._user_id, exc_info=True)
            return frozenset()

    async def _with_viewer_link(self, graph_record: dict[str, Any]) -> dict[str, Any]:
        """``graph_record`` with a shared mailbox's link opened as this viewer.

        Search fills the viewer's email into a Gmail link before handing records
        on; a record read here comes straight from the graph and still holds the
        placeholder, which reached citations as ``authuser={user.email}``.
        """
        web_url = graph_record.get("webUrl")
        if not web_url or USER_EMAIL_PLACEHOLDER not in web_url:
            return graph_record
        if self._viewer_email is None:
            self._viewer_email = asyncio.ensure_future(self._read_viewer_email())
        resolved = substitute_user_email(web_url, await self._viewer_email, graph_record.get("connectorName"))
        return graph_record if resolved == web_url else {**graph_record, "webUrl": resolved}

    async def _read_viewer_email(self) -> str | None:
        if not (self._graph_provider and self._user_id):
            return None
        try:
            user = await self._graph_provider.get_user_by_user_id(self._user_id, org_id=self._org_id)
        except Exception:
            logger.warning("User unreadable for %s; mail links keep the placeholder", self._user_id, exc_info=True)
            return None
        return user.get("email") if isinstance(user, dict) else None

    async def resolve(self, record_id: str) -> tuple[str, dict[str, Any] | None, str | None]:
        cached = self._from_map(record_id)
        # Every id is checked now, the map's too: more than retrieval writes the map, and an entry
        # outlives a revocation. Without a user to check against, nothing is served.
        if self._gate is None:
            return record_id, None, UNAVAILABLE
        try:
            grant = await self._grant(record_id)
        except Exception:
            if not isinstance(self._decided, Exception):
                logger.warning("Access check failed for %s", record_id, exc_info=True)
            return record_id, None, STORAGE_ERROR
        decision = grant.decision
        if decision == "denied":
            return record_id, None, STORAGE_ERROR if grant.undecided else UNAVAILABLE
        if decision == "published_answer_only":
            logger.warning(
                "publications.raw_read_refused reason=%s surface=fetch_full_record publicationId=%s",
                PUBLICATION_ANSWER_ONLY, grant.publication_id,
            )
            return record_id, None, PUBLICATION_ANSWER_ONLY
        if cached is not None and "record_name" in cached:
            return record_id, await self._enrich(_carrying_publication(cached, grant)), None
        if cached is not None:
            # Raw graph metadata (a pattern match's entry): the content is still in the blob store.
            if not cached.get("virtualRecordId"):
                cached["virtualRecordId"] = cached.get("virtual_record_id")
            try:
                record = await self._download(_carrying_publication(await self._with_viewer_link(cached), grant))
            except Exception:
                logger.warning("Blob read failed for map entry %s", record_id, exc_info=True)
                return record_id, None, STORAGE_ERROR
            if record is None:
                return await self._nothing_stored(record_id, cached)
            return record_id, await self._enrich(record), None

        # By id outside the map: the reader's own record, or one a `full` publication discloses to them (H2).
        if self._graph_provider is None:
            return record_id, None, UNAVAILABLE

        try:
            graph_record = await self._graph_provider.get_document(
                document_key=record_id, collection=CollectionNames.RECORDS.value,
            )
        except Exception:
            logger.warning("Graph read failed for %s", record_id, exc_info=True)
            return record_id, None, STORAGE_ERROR

        if not graph_record:
            return record_id, None, UNAVAILABLE
        graph_record = await self._with_viewer_link(graph_record)
        # Search leaves switched-off demo data out; opening it by id must too.
        if graph_record.get("connectorId") in await self._excluded_apps():
            return record_id, None, UNAVAILABLE
        if not is_readable_record(graph_record):
            return await self._not_readable(record_id, graph_record)
        return await self._read_stored(record_id, graph_record, grant)

    async def _read_stored(
        self, record_id: str, graph_record: dict[str, Any], grant: ReadGrant,
    ) -> tuple[str, dict[str, Any] | None, str | None]:
        try:
            record = await self._download(_carrying_publication(dict(graph_record), grant))
        except Exception:
            logger.warning("Blob read failed for %s", record_id, exc_info=True)
            return record_id, None, STORAGE_ERROR

        if record is None:
            return await self._nothing_stored(record_id, graph_record)
        return record_id, await self._enrich(record), None

    async def _nothing_stored(
        self, record_id: str, graph_record: dict[str, Any],
    ) -> tuple[str, dict[str, Any] | None, str | None]:
        """The answer for an admitted record the store holds no content for: its fields when it never has any."""
        kind = _no_own_content_kind(graph_record)
        if kind is None or self._graph_provider is None:
            return record_id, None, UNAVAILABLE
        return await self._describe(record_id, graph_record, kind, NO_OWN_CONTENT)

    async def _describe(
        self, record_id: str, graph_record: dict[str, Any], status: str, reason: str = NOT_INDEXED_YET,
        **extra: str | int,
    ) -> tuple[str, dict[str, Any] | None, str | None]:
        # Called only with a grant that admits the record (decided again after a parse-now wait), so it reveals nothing.
        context, typed = await self._metadata(record_id, graph_record)
        self.not_indexed[record_id] = {
            # The bare document has no target date or status of a release or iteration: nothing may call that all of it.
            "status": FIELDS_NOT_LOADED if status == FIELDS_ONLY and not typed else status,
            "name": str(graph_record.get("recordName") or ""),
            "context": context,
            **extra,
        }
        return record_id, None, reason

    async def _not_readable(
        self, record_id: str, graph_record: dict[str, Any],
    ) -> tuple[str, dict[str, Any] | None, str | None]:
        # Before any parse is asked for: there is nothing to parse, and indexing refuses the request.
        if (kind := _no_own_content_kind(graph_record)) is not None:
            return await self._describe(record_id, graph_record, kind, NO_OWN_CONTENT)
        status = graph_record.get("indexingStatus") or "unknown"
        if self._parse_now is None:
            return await self._describe(
                record_id, graph_record, CHAT_CONTENT if is_chat_content(graph_record) else status,
            )
        parse, status = await self._parse_now.assess(self._graph_provider, graph_record)
        if not parse:
            return await self._describe(record_id, graph_record, status)
        if record_id in self.waiting:
            return record_id, None, PREPARING
        if self._asked >= max_per_call():
            return await self._describe(record_id, graph_record, status, PREPARING, preparing="deferred")
        # Held before the request is sent, so a repeat of this id in the call is not asked twice.
        self._asked += 1
        if self._started_ms is None:
            self._started_ms = get_epoch_timestamp_in_ms()
        self.waiting[record_id] = graph_record
        if not await self._parse_now.request(record_id, graph_record, self._org_id, self._user_id):
            del self.waiting[record_id]
            return await self._describe(record_id, graph_record, status)
        return record_id, None, PREPARING

    async def wait_for_parse(self, seconds: float) -> None:
        """Look at the records asked for, together, until each is readable or has
        ended, or ``seconds`` have passed since the first look."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        steps = itertools.chain(_POLL_STEPS, itertools.repeat(_POLL_THEN_EVERY))
        while len(self._parse_outcomes) < len(self.waiting) and (left := deadline - loop.time()) > 0:
            await asyncio.sleep(min(next(steps), left))
            open_ids = [rid for rid in self.waiting if rid not in self._parse_outcomes]
            try:
                docs = await asyncio.wait_for(
                    asyncio.gather(*(self._read_marker(r) for r in open_ids)), deadline - loop.time(),
                )
            except TimeoutError:
                break
            for rid, doc in zip(open_ids, docs, strict=True):
                if doc is None:
                    continue
                if not is_live_record(doc):
                    self._parse_outcomes[rid] = _GONE
                    continue
                self.waiting[rid] = doc
                outcome = parse_outcome(doc)
                # A FAILED marker written before the parse waited for was asked (2 s skew allowed) is an earlier run's.
                if outcome == "FAILED" and (doc.get("parseNowAt") or 0) < self._asked_at(rid) - 2000:
                    continue
                if outcome is not None:
                    self._parse_outcomes[rid] = outcome
        # A final outcome frees the dedup claim; on timeout it stays, the parse may still run.
        for rid in self._parse_outcomes:
            await self._parse_now.release(rid, self._org_id)

    def _asked_at(self, record_id: str) -> int:
        """When the parse this read waits for was asked for: by this read, or by an earlier one it joined."""
        return self._parse_now.asked_at.get(record_id) or self._started_ms or 0

    async def _read_marker(self, record_id: str) -> dict[str, Any] | None:
        try:
            return await self._graph_provider.get_document(
                document_key=record_id, collection=CollectionNames.RECORDS.value,
            )
        except Exception:
            logger.warning("Graph read failed while waiting for %s", record_id, exc_info=True)
            return None

    async def finish(self, record_id: str) -> tuple[str, dict[str, Any] | None, str | None]:
        """The resolution of a record asked for, once the wait is over."""
        graph_record = await self._with_viewer_link(self.waiting[record_id])
        outcome = self._parse_outcomes.get(record_id)
        if outcome == _GONE:
            return record_id, None, UNAVAILABLE
        # The wait can outlast a revocation: access is decided again, the caller's own records included, before the
        # record is read or described.
        if self._gate is None:
            return record_id, None, UNAVAILABLE
        try:
            # The read gate's own rule, as before the wait (a caller's publication included), so both always agree.
            grant = (await self._gate.decide_grants([record_id]))[record_id]
        except Exception as exc:
            log_failure(logger, "fetch_record.access_recheck_failed", exc, include_error_text=False, record_id=record_id)
            return record_id, None, STORAGE_ERROR
        if grant.decision == "denied":
            return record_id, None, STORAGE_ERROR if grant.undecided else UNAVAILABLE
        if grant.decision == "published_answer_only":
            return record_id, None, PUBLICATION_ANSWER_ONLY
        if outcome == READY:
            return await self._read_stored(record_id, graph_record, grant)
        if outcome is not None:
            return await self._describe(record_id, graph_record, outcome)
        # How long the parse has run so far, so the model can tell the person something true.
        waited = max(0, (get_epoch_timestamp_in_ms() - self._asked_at(record_id)) // 1000)
        return await self._describe(
            record_id, graph_record, graph_record.get("indexingStatus") or "unknown", PREPARING,
            preparing="waiting", waited=waited,
        )

    async def _metadata(self, record_id: str, graph_record: dict[str, Any]) -> tuple[str, bool]:
        """Name, type, link and dates for a record with no content to read.

        The typed record when it loads, so a ticket or pull request carries its
        own fields (state, number, assignee); the bare document otherwise.
        Also whether it was the typed record.
        """
        try:
            await self._ensure_frontend_url(await self._ensure_blob_store())
        except Exception:
            logger.debug("Could not resolve the frontend URL", exc_info=True)
        await learn_app_types(self._graph_provider, [graph_record.get("connectorId")])
        try:
            typed = await self._graph_provider.get_record_by_id(record_id)
            if isinstance(typed, Record) and typed.id == record_id:
                await prepare_shown_fields([typed])
                return typed.to_llm_context(frontend_url=self._frontend_url), True
        except Exception:
            logger.debug("Typed record unavailable for %s", record_id, exc_info=True)
        return "\n".join(record_metadata_lines({"_key": record_id, **graph_record}, self._frontend_url)), False

    def _from_map(self, record_id: str) -> dict[str, Any] | None:
        for vrid, record in self._map.items():
            if record is not None and record.get("id") == record_id:
                record["virtual_record_id"] = vrid
                return record
        return None

    async def _download(self, graph_record: dict[str, Any]) -> dict[str, Any] | None:
        vrid = graph_record.get("virtualRecordId")
        if not vrid:
            return None
        blob_store = await self._ensure_blob_store()
        await self._ensure_frontend_url(blob_store)
        # May name a shared map entry in place: the limit is the same all turn.
        await attach_connector_instance_names(self._graph_provider, [graph_record], self._connection_sources)
        try:
            await get_record(
                vrid, self._map, blob_store, self._org_id, {vrid: graph_record},
                self._graph_provider, self._frontend_url, user_id=self._user_id,
            )
        except StorageDocumentNotFoundError as exc:
            # The store answered that the mapped document is gone (after the reader's own relookup): the record has
            # no stored content, as when none is mapped. An answer, not an outage, so never a storage error.
            log_failure(logger, "fetch_record.stored_document_missing", exc, level=logging.WARNING,
                        error_class="not_found", include_error_text=False,
                        record_id=graph_record.get("_key") or graph_record.get("id"))
            return None
        record = self._map.get(vrid)
        if record:
            record["virtual_record_id"] = vrid
        return record

    async def _ensure_blob_store(self) -> BlobStorage:
        if self._blob_store is None:
            self._blob_store = BlobStorage(
                logger=logger,
                config_service=self._graph_provider.config_service,
                graph_provider=self._graph_provider,
            )
        return self._blob_store

    async def _ensure_frontend_url(self, blob_store: BlobStorage) -> None:
        if self._frontend_url is not None or self._endpoints_read:
            return
        self._endpoints_read = True
        try:
            endpoints = await blob_store.config_service.get_config(
                config_node_constants.ENDPOINTS.value, default={},
            )
            if isinstance(endpoints, dict):
                self._frontend_url = endpoints.get("frontend", {}).get("publicEndpoint")
        except SecretUnavailable:
            raise
        except Exception:
            logger.debug("Could not read the frontend endpoint", exc_info=True)

    async def _enrich(self, record: dict[str, Any]) -> dict[str, Any]:
        await _apply_live_ticket_context_metadata(
            record,
            config_service=self._config_service,
            graph_provider=self._graph_provider,
            frontend_url=self._frontend_url,
            connection_sources=self._connection_sources,
            org_id=self._org_id or "",
            user_id=self._user_id or "",
            admit_ids=self._admit_ids,
            admit_links=self._admit_links,
        )
        record_type = record.get("record_type") or record.get("recordType")
        if record_type == "SQL_TABLE" and self._graph_provider:
            from app.modules.agents.sql_extension import get_sql_extension

            return await get_sql_extension().enrich_sql_table(
                record, self._graph_provider, user_id=self._user_id or "", org_id=self._org_id or "",
                connection_sources=self._connection_sources, blob_store=self._ensure_blob_store,
                admit_ids=self._admit_ids,
            )
        return record


async def _fetch_multiple_records_impl(
    record_ids: list[str],
    virtual_record_id_to_result: dict[str, Any],
    graph_provider: IGraphDBProvider | None = None,
    blob_store: BlobStorage | None = None,
    org_id: str | None = None,
    user_id: str | None = None,
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    accessible: set[str] | None = None,
    parse_now: ParseNow | None = None,
    caller_user_id: str | None = None,
    gate: RecordReadGate | None = None,
    admit_ids: AdmitIds | None = None,
    admit_links: AdmitIds | None = None,
    asker_uploads: AskerUploads | None = None,
) -> dict[str, Any]:
    """
    Fetch multiple complete records at once.

    ``connection_sources`` is a connected app's limit: the tables and records
    named beside a record (foreign keys, address links) keep to it.
    For SQL_TABLE records, also enriches with FK parent/child record IDs.

    Every id is first checked in one batch with ``RecordReadGate`` (the check
    retrieval applies; ``caller_user_id`` is a service-account agent's caller,
    ``asker_uploads`` names the files read as the person asking it),
    the ids already in the map too. If a record_id is not found in the map, it
    then attempts to:
    1. Fetch the Record from graph_provider to get virtual_record_id
    2. Fetch the record content from blob_store
    3. Enrich with FK relations if SQL_TABLE

    ``parse_now`` asks indexing to parse a readable record that is not indexed and waits
    for it, up to the configured time, shared by all the ids; without it such a record is
    described as not indexed.

    Without `user_id` the check cannot run, so nothing is served. A route
    that already ran the reader's own-access check passes its answer as
    `accessible`: those ids read as the reader's own without a second check,
    and the gate decides only the rest (a publication may disclose them).

    Returns:
    {
      "ok": true,
      "records": [...],
      "record_count": N,
      "not_available": {"id": "This record is not available"},   # fetched or map-keyed but missing
      "invalid_record_ids": {"id": "Invalid record ID"},          # malformed / non-UUID IDs
      "not_indexed_records": {"id": {"status": ..., "context": ...}}  # readable by the caller,
                                                                     # but no indexed content
                                                                     # (status FOLDER or FIELDS_ONLY: it never has any,
                                                                     # and "context" is all it holds;
                                                                     # FIELDS_NOT_LOADED: "context" is not all)
                                                                     # (+ "preparing" if parse-now is under way,
                                                                     # and "waited": seconds since it was asked for)
    }
    """
    started = asyncio.get_running_loop().time()  # the parse wait is what is left of one budget
    found_records = []
    not_available_ids = []
    unavailable_reasons: dict[str, str] = {}

    # Get frontend_url from the first non-None record already in the map
    frontend_url = next(
        (r["frontend_url"] for r in virtual_record_id_to_result.values()
         if r is not None and r.get("frontend_url")),
        None,
    )

    config_service = graph_provider.config_service if graph_provider else None

    if gate is None and graph_provider is not None and org_id and user_id:
        gate = RecordReadGate(
            graph_provider, org_id, user_id, caller_user_id=caller_user_id, asker_uploads=asker_uploads,
        )

    wait_seconds = await parse_now_wait_seconds(parse_now.config_service) if parse_now is not None else 0
    if not wait_seconds:
        parse_now = None

    # Built once, not once per record: this used to be constructed inside the
    # loop, along with a fresh ENDPOINTS read.
    resolver = _RecordResolver(
        virtual_record_id_to_result=virtual_record_id_to_result,
        graph_provider=graph_provider,
        blob_store=blob_store,
        config_service=config_service,
        org_id=org_id,
        user_id=user_id,
        frontend_url=frontend_url,
        gate=gate,
        # Only the reader's own answer: a service-account agent's creator's access never opens a record alone.
        known_own=accessible if caller_user_id is None else None,
        connection_sources=connection_sources,
        parse_now=parse_now,
        admit_ids=admit_ids,
        admit_links=admit_links,
    )
    await resolver.decide(list(dict.fromkeys(record_ids)))

    # Records resolve concurrently -- each miss costs an ACL check, a graph
    # read and a blob download, and ten ids were thirty sequential round
    # trips. The map is shared with retrieval, so nothing writes to it from a
    # worker: results come back in order and are applied on this task.
    semaphore = asyncio.Semaphore(_RESOLVE_CONCURRENCY)

    async def _resolve(record_id: str) -> tuple[str, dict[str, Any] | None, str | None]:
        async with semaphore:
            return await resolver.resolve(record_id)

    resolutions = await asyncio.gather(*(_resolve(rid) for rid in record_ids))
    if resolver.waiting:
        # Every id was asked for above; one wait serves them all.
        await resolver.wait_for_parse(wait_seconds - (asyncio.get_running_loop().time() - started))

        async def _finish(record_id: str) -> tuple[str, dict[str, Any] | None, str | None]:
            async with semaphore:
                return await resolver.finish(record_id)

        # Reading what became ready gets a short grace past the budget, so the call stays near it. Never less than
        # the grace: a slow claim release at the end of the wait must not leave no time to read what became ready.
        left = max(wait_seconds - (asyncio.get_running_loop().time() - started), 0) + _FINISH_GRACE_SECONDS
        try:
            done = await asyncio.wait_for(asyncio.gather(*(_finish(rid) for rid in resolver.waiting)), max(left, 0))
        except TimeoutError:
            done = []
        finished = {r[0]: r for r in done}
        resolutions = [finished.get(r[0], r) for r in resolutions]
    # Additive: callers that know nothing of it still get the reasons above.
    not_indexed = {rid: resolver.not_indexed[rid] for rid in record_ids if rid in resolver.not_indexed}
    if not_indexed and (connection_sources is not None or admit_ids is not None):
        described = [{"id": rid, "context_metadata": entry.get("context")} for rid, entry in not_indexed.items()]
        await keep_record_text_inside_connection(
            described, graph_provider, user_id or "", org_id or "", connection_sources, admit_ids=admit_ids,
        )
        not_indexed = {
            rec["id"]: {**not_indexed[rec["id"]], "context": rec["context_metadata"]} for rec in described
        }

    for record_id, record, reason in resolutions:
        if record is not None:
            found_records.append(record)
        else:
            not_available_ids.append(record_id)
            unavailable_reasons[record_id] = reason or UNAVAILABLE

    result: dict[str, Any] = {}
    result["ok"] = False

    if found_records:
        # What names each record and what it names, with their status: read by
        # id, a record does not pass through the search pipeline that adds them.
        await enrich_read_records_with_address_links(
            found_records, graph_provider, org_id, user_id=user_id, connection_sources=connection_sources,
            admit_ids=admit_links or admit_ids,
        )
        await keep_record_text_inside_connection(
            found_records, graph_provider, user_id or "", org_id or "", connection_sources, admit_ids=admit_ids,
        )
        result["ok"] = True
        result["records"] = found_records
        result["record_count"] = len(found_records)
    else:
        # Keep the per-id detail: "none were found" alone leaves the model
        # unable to tell a typo from a record that is still indexing.
        return {
            "ok": False,
            "error": (
                "No record IDs were provided." if not record_ids
                else "The content of the requested records is being prepared; this is not an error, see each record's note."
                if not_available_ids and all(unavailable_reasons[r] == PREPARING for r in not_available_ids)
                # Each one exists; saying "not available" would say otherwise.
                else "None of the requested records has indexed content to read yet."
                if not_available_ids and set(not_available_ids) <= set(not_indexed)
                else "None of the requested records were available."
            ),
            "not_available_ids": not_available_ids,
            "unavailable_reasons": unavailable_reasons,
            "not_indexed_records": not_indexed,
        }

    result["not_available_ids"] = not_available_ids
    result["unavailable_reasons"] = unavailable_reasons
    result["not_indexed_records"] = not_indexed

    return result


def create_fetch_full_record_tool(
    virtual_record_id_to_result: dict[str, Any],
    org_id: str | None = None,
    graph_provider: IGraphDBProvider | None = None,
    blob_store: BlobStorage | None = None,
    user_id: str | None = None,
    connection_sources: Mapping[str, Iterable[str]] | None = None,
    parse_now: ParseNow | None = None,
    caller_user_id: str | None = None,
    admit_ids: AdmitIds | None = None,
    admit_links: AdmitIds | None = None,
    asker_uploads: AskerUploads | None = None,
) -> Callable:
    """
    Factory function to create the tool with runtime dependencies injected.
    
    Args:
        virtual_record_id_to_result: Mapping of virtual record IDs to record data
        graph_provider: Optional GraphDB service for enriching SQL_TABLE records
                        with FK parent/child relations and resolving record IDs
        blob_store: Optional blob storage for fetching records not in the map
        org_id: Optional organization ID for blob storage lookups
        user_id: The retrieval principal; nothing is served without one —
                 see `_fetch_multiple_records_impl`
        caller_user_id: A service-account agent's caller, whose access bounds
                 its creator's
        asker_uploads: In a service agent's run, which of the ids are the asker's
                 own uploads to the chat, read as the asker
        parse_now: Asks indexing to parse a record that is not indexed and waits
                   for it; None reads what is indexed and nothing more
        admit_links: ``admit_ids`` for the records that only link to one read or
                   that it links to, where they are held to more than those that
                   belong to it; None holds both the same way
    """
    @tool("fetch_full_record", args_schema=FetchFullRecordArgs)
    async def fetch_full_record_tool(record_ids: list[str], reason: str = "Fetching full record content for comprehensive answer") -> dict[str, Any]:
        """Read one or more records end to end. Search gives you a few matching blocks per record; lookup_record/navigate/list_files give you an ID and metadata and no content at all; this gives you everything.

        Call this BEFORE answering whenever what you currently hold is
        incomplete for what the question needs:

        - The answer is a property of the whole document — a summary or
          overview, its risks/gaps/obligations/key points, a review or
          assessment, a comparison of documents, whether it mentions something
          anywhere, anything asking for all of something. A handful of blocks
          CANNOT support that answer, however relevant they look, because the
          parts you were not given are exactly what you would be implying are
          unimportant.
        - You hold no passage at all — the record came from lookup, navigation
          or listing, so you have its ID and metadata and nothing it says.
          Never infer content from a title.

        (Skip only when the exact fact needed — a date, a name, a number, a
        status, one clause — is already visible in a block you hold, or
        metadata alone settles the question outright, e.g. a ticket's status
        or assignee.)

        Those are illustrations, not a checklist — apply the same reasoning to
        whatever was actually asked.

        Pass every record_id you need in ONE call, taken from a candidate list, a
        'Record ID' field, a record_id= or node_id= shown by navigation — never invent IDs.

        For SQL_TABLE records, also returns fk_parent_record_ids and fk_child_record_ids
        which can be used to fetch related tables for nested FK relationships.

        Args:
            record_ids: List of Record IDs to fetch — use the exact Record ID values from the context
            reason: Brief explanation of why the full records are needed

        Returns: Complete content of the records or {"ok": false, "error": "..."}.
        """
        logger.info(
            "fetch_full_record called: record_ids=%s, reason=%r",
            record_ids,
            reason,
        )
        try:
            return await _fetch_multiple_records_impl(
                record_ids,
                virtual_record_id_to_result,
                org_id=org_id,
                graph_provider=graph_provider,
                blob_store=blob_store,
                user_id=user_id,
                connection_sources=connection_sources,
                parse_now=parse_now,
                caller_user_id=caller_user_id,
                admit_ids=admit_ids,
                admit_links=admit_links,
                asker_uploads=asker_uploads,
            )
        except Exception as e:
            # Return error as dict
            return {"ok": False, "error": f"Failed to fetch records: {str(e)}"}

    return fetch_full_record_tool


