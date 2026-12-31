"""Indexing stage. A failure here must not make the record unsearchable.

These functions can raise; ``SinkOrchestrator.extract_named_entities`` and
``persist_named_entities`` are the only callers and turn any exception into a
FAILED extraction or a logged warning. Call them through the orchestrator.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from app.config import file_types
from app.modules.entity_resolution.models import ResolutionMode
from app.modules.indexing.derived_data import text_of
from app.modules.named_entities.coref import link_short_forms
from app.modules.named_entities.domain.config import load_named_entity_config
from app.modules.named_entities.domain.models import NamedEntityExtraction, model_failed
from app.modules.named_entities.extractor import (
    NamedEntityExtractor,
    NamedEntityRequest,
    indexing_llm_or_none,
)
from app.modules.named_entities.graph_writer import (
    NamedEntityGraphWriter,
    PersistRetrySupersededError,
    mention_snapshot,
)
from app.modules.named_entities.merge import anchor_year_less_dates
from app.modules.named_entities.normalizers.dates import NormalizationContext
from app.modules.named_entities.resolution import NamedEntityResolver
from app.modules.named_entities.run_announcement import announce_run
from app.services.messaging.precision_flip import PrecisionFlip
from app.utils.time_conversion import get_epoch_timestamp_in_ms

_MODEL_GAVE_UP = frozenset({"no_progress", "budget_turns", "budget_tokens", "timeout"})

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.models.entities import Record
    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.modules.transformers.transformer import TransformContext
    from app.services.extraction.client import ExtractionClient
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)


def _reference_ms(record: Record) -> int | None:
    return getattr(record, "source_updated_at", None) or getattr(record, "source_created_at", None)


# A re-extraction reads up to this many single-call windows (about 200k
# characters at the default window size). One that still stops short is not
# queued again, so a record too long for it settles instead of looping.
REEXTRACT_MAX_WINDOWS = 50


def needs_reextract(extraction: NamedEntityExtraction) -> bool:
    """A written extraction that left text unread: the call budget ran out, or
    the agent stopped with blocks it had not read. A failed call is not one of
    these: the entities stage retries the whole record (``model_failed``)."""
    stats = extraction.stats
    if extraction.status != "PARTIAL" or stats.windows_run >= REEXTRACT_MAX_WINDOWS or model_failed(extraction):
        return False
    if stats.windows_total > stats.windows_run:
        return True
    return extraction.strategy == "agent"


def _prompt_name(record: object) -> str:
    """The name the extraction prompt sends: the record's own only when no copy can share its content (no md5)."""
    return file_types.prompt_record_name(getattr(record, "record_name", None), getattr(record, "md5_hash", "unknown"))


async def extract_named_entities(
    ctx: TransformContext,
    *,
    config_service: ConfigurationService,
    client: ExtractionClient | None = None,
    enabled: bool,
    reextract: bool = False,
) -> NamedEntityExtraction:
    """``reextract``: the completion of a record's earlier extraction, run locally
    in single calls with ``REEXTRACT_MAX_WINDOWS`` windows."""
    record = ctx.record
    if not enabled:
        return NamedEntityExtraction(status="SKIPPED", termination_reason="empty", strategy="deterministic")
    blocks = getattr(getattr(record, "block_containers", None), "blocks", None) or []
    if not blocks:
        return NamedEntityExtraction(status="SKIPPED", termination_reason="empty", strategy="deterministic")
    config = await load_named_entity_config(config_service)
    budgets = config.budgets
    if reextract:
        budgets = budgets.model_copy(update={"max_llm_windows": REEXTRACT_MAX_WINDOWS})
        client = None
    if client is not None:
        return await client.extract_entities(
            block_container=record.block_containers,
            org_id=record.org_id,
            record_name=_prompt_name(record),
            record_id=record.id,
            record_type=getattr(record.record_type, "value", str(record.record_type)),
            reference_time_ms=_reference_ms(record),
            tz=config.tz,
            enabled_kinds=[kind.value for kind in config.enabled()],
            budgets=budgets.model_dump(),
        )
    llm, transport, provider, model, kinds = await indexing_llm_or_none(
        config_service, config.enabled(), org_id=record.org_id, shard_key=record.id,
    )
    request = NamedEntityRequest(
        blocks=blocks,
        org_id=record.org_id,
        record_name=_prompt_name(record),
        record_type=getattr(record.record_type, "value", "") or "",
        reference_time_ms=_reference_ms(record),
        tz=config.tz,
        enabled=kinds,
        budgets=budgets,
        llm=llm,
        transport=transport,
        provider_name=provider,
        model_name=model,
        # The agent reads in turns and can stop short again; single calls read it all.
        supports_tools=False if reextract else None,
    )
    return await NamedEntityExtractor().extract(request)


def _model_gave_nothing(extraction: NamedEntityExtraction) -> bool:
    """The model failed or gave up without accepting an entity. A model that
    finished, or answered the single call, with nothing is a real empty answer."""
    if extraction.termination_reason == "llm_error":
        return True
    return extraction.stats.accepted == 0 and extraction.termination_reason in _MODEL_GAVE_UP


class EntityIndexWriteFailed(Exception):
    """Some entity points of the record were not written to the vector index."""


async def persist_named_entities(
    ctx: TransformContext,
    extraction: NamedEntityExtraction,
    *,
    graph_provider: IGraphDBProvider,
    graph_data_store: GraphDataStore,
    entity_vector_store: EntityVectorStore | None = None,
    enabled: bool,
    llm: BaseChatModel | None = None,
    retry_due: int | None = None,
    snapshot_out: dict | None = None,
) -> str:
    """Write the record's entities. Returns ``written``, ``kept`` (the last good
    entities stay), ``disabled``, ``superseded`` (a retry found a newer write
    already in place) or ``failed``: a failed write is the caller's to retry.
    ``retry_due`` marks a retry's write: it lands only while that retry is pending. With ``snapshot_out``,
    the mentions written are also filed there (``mention_snapshot``) for the stage output."""
    record = ctx.record
    writer = NamedEntityGraphWriter(graph_provider, graph_data_store, logger)
    if not enabled:
        # The flag is off by default; skip the write for records that never had entities.
        if retry_due is not None or await graph_provider.get_named_entities_for_record(record.id):
            try:
                await writer.clear_for_record(record.id, retry_due=retry_due)
            except PersistRetrySupersededError:
                return "superseded"
        return "disabled"
    started = time.perf_counter()
    outcome = "written"
    result = "written"
    try:
        if extraction.status == "FAILED" or (
            _model_gave_nothing(extraction)
            and await graph_provider.get_named_entities_for_record(record.id)
        ):
            # A transient failure must not erase the entities from the last good run.
            # When the model stopped without accepting anything only the deterministic
            # kinds are left, and writing them would drop every semantic edge the record had.
            outcome = "failed"
            return "kept"
        resolver = NamedEntityResolver(graph_provider, llm=llm, mode=ResolutionMode.SHADOW)
        # A kept extraction from before a fold rule folds now, so writing it again
        # (a reprojection, a persist retry) learns the short forms as aliases.
        entities = link_short_forms([entity.model_copy(deep=True) for entity in extraction.entities])
        anchoring = _year_anchor(record, extraction)
        if anchoring is not None:
            year_less = sum(1 for e in entities if getattr(e.value, "ambiguous", False))
            entities = anchor_year_less_dates(entities, anchoring)
            if year_less:
                logger.info(
                    "named_entities record=%s year_less_dates=%d still_year_less=%d", getattr(record, "id", ""),
                    year_less, sum(1 for e in entities if getattr(e.value, "ambiguous", False)),
                )
        resolved = await resolver.resolve(record.org_id, entities)
        embeddable = await writer.write(
            record.org_id, record.id, resolved, retry_due=retry_due,
            connector_id=getattr(record, "connector_id", None), record_group_id=getattr(record, "record_group_id", None),
            text=text_of(getattr(record, "connector_name", None), getattr(record, "external_revision_id", None)),
        )
        if snapshot_out is not None:
            snapshot_out.update(mention_snapshot(record.org_id, resolved, get_epoch_timestamp_in_ms()))
        if entity_vector_store and embeddable:
            from app.modules.transformers.entity_vectorstore import EntityWriteOutcome

            written = await entity_vector_store.upsert_entities_batch(embeddable)
            if isinstance(written, EntityWriteOutcome) and written.failed:
                # Entities that did not reach the index are not a finished write: the caller retries it.
                raise EntityIndexWriteFailed(f"{written.failed} of {len(embeddable)} entity points were not written")
    except PersistRetrySupersededError:
        outcome = result = "superseded"
    except PrecisionFlip:
        raise  # the index holds another weight precision: the stage waits, it did not fail
    except Exception as exc:
        outcome = result = "failed"
        logger.warning(
            "named_entities persist failed record=%s entities=%d error=%s",
            getattr(record, "id", ""),
            len(extraction.entities),
            type(exc).__name__,
        )
    finally:
        elapsed = time.perf_counter() - started
        announce_run(extraction, outcome=outcome, seconds=elapsed)
        log_run(record, extraction, outcome=outcome, seconds=elapsed)
    return result


def log_run(record: Record, extraction: NamedEntityExtraction, *, outcome: str, seconds: float) -> None:
    """One line per record. Counts only: no surfaces, names or values."""
    by_kind: dict[str, int] = {}
    for entity in extraction.entities:
        by_kind[entity.kind.value] = by_kind.get(entity.kind.value, 0) + 1
    stats = extraction.stats
    logger.info(
        "named_entities record=%s outcome=%s status=%s strategy=%s reason=%s entities=%d "
        "kinds=%s deterministic=%d accepted=%d rejected=%d rejected_reasons=%s dropped=%d turns=%d tool_calls=%d "
        "extract_ms=%d persist_seconds=%.2f",
        getattr(record, "id", ""),
        outcome,
        extraction.status,
        extraction.strategy,
        extraction.termination_reason,
        len(extraction.entities),
        ",".join(f"{kind}:{n}" for kind, n in sorted(by_kind.items())),
        stats.deterministic,
        stats.accepted,
        stats.rejected,
        ",".join(f"{reason}:{n}" for reason, n in sorted(stats.rejected_reasons.items())) or "-",
        stats.dropped_cap,
        stats.turns,
        stats.tool_calls,
        stats.extract_ms,
        seconds,
    )


def _year_anchor(record: Record, extraction: NamedEntityExtraction) -> NormalizationContext | None:
    """How to give dates written without a year a year: the one nearest the record's
    creation (when such text is written). Only times an edit never moves: the source's
    creation, else when the record was first stored. Its last update would move an
    unchanged "Sep 10" to the next year on a later edit. None for an upload: its
    creation time is when it was uploaded, not when its text was written."""
    from app.models.source_dates import is_kb_upload

    reference = getattr(record, "source_created_at", None) or getattr(record, "created_at", None)
    if not reference or is_kb_upload(getattr(record, "connector_name", None), getattr(record, "origin", None)):
        return None
    return NormalizationContext(reference_time_ms=reference, tz=extraction.tz or "UTC", anchor_years=True)


def normalization_context(record: Record, tz: str) -> NormalizationContext:
    return NormalizationContext(reference_time_ms=_reference_ms(record), tz=tz or "UTC")
