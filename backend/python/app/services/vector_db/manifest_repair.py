"""Admin command: restore the embedding model of a collection whose manifest entry names none.

    python -m app.services.vector_db.manifest_repair [--collection NAME]
    python -m app.services.vector_db.manifest_repair --collection NAME --apply --model MODEL [--force]

Without ``--apply`` it only reads. For each collection whose entry names no model it shows what every source says:
the entry itself, the whole-map value an earlier release wrote, the model the collection's epoch is bound to, the
configured embedder, the dimensions, how many sampled points carry the ``embedKey`` that model would write (supporting
evidence only: older points carry none), and the probe of the stored vectors with the configured embedder (re-embed a
random sample of chunks and compare). Sources are candidates, never proof: only the probe decides.

``--apply --model MODEL`` writes MODEL as the entry's model, only when MODEL is the configured embedding model (the
only one this command can embed with: configure another first), the entry still names none, the probe passes and the
epoch binds no other model. ``--force`` writes it over an inconclusive probe and the epoch check, and logs that it did;
it still refuses a probe that failed (the vectors are another model's) and a dimension that is not the collection's.
Unlike the start-up heal, this scans the whole collection. Exit code 1 when nothing was written for a refusal.

The query service runs the same probe at start-up and restores the entry by itself on a pass
(``CollectionRegistry.heal_unnamed_entries``); this command is for what that left refused.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, TextIO

from app.config.constants.service import config_node_constants
from app.services.vector_db.collection_manifest import MANIFEST_CONFIG_KEY
from app.services.vector_db.collection_registry import lost_label
from app.services.vector_db.embed_probe import Verdict
from app.services.vector_db.embedder_fingerprint import same_embedder
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from langchain_core.embeddings import Embeddings

    from app.services.vector_db.collection_manifest import ManagedCollection
    from app.services.vector_db.collection_registry import CollectionRegistry

EXIT_REFUSED = 1
# Waits before the start-up heal tries again what a failed read skipped.
HEAL_RETRY_WAITS = (30.0, 120.0)
_JOB = "vector_manifest_repair"


@dataclass(frozen=True)
class Configured:
    """The embedder search and indexing use now, named as the write path names it."""

    embedder: Embeddings
    provider: str | None
    model: str
    multimodal: bool


async def configured_embedder(config_service) -> Configured:  # noqa: ANN001
    """The default embedding entry, else the first, else the built-in model: the one indexing and search build."""
    from app.utils.llm import build_embeddings

    ai_models = await config_service.get_config(config_node_constants.AI_MODELS.value, use_cache=False, raise_on_error=True)
    entries = [c for c in ((ai_models or {}).get("embedding") or []) if isinstance(c, dict)]
    chosen = next((c for c in entries if c.get("isDefault")), entries[0]) if entries else None
    embedder = await build_embeddings(config_service, chosen)
    model = (
        getattr(embedder, "model_name", None) or getattr(embedder, "model", None) or getattr(embedder, "model_id", None)
    )
    return Configured(embedder, chosen.get("provider") if chosen else None, str(model or "unknown"),
                      bool(chosen and chosen.get("isMultimodal")))


async def heal_at_startup(registry: CollectionRegistry, config_service, graph_provider, logger) -> list[str]:  # noqa: ANN001
    """The query service's start-up heal; never raises. Returns the collections it named.

    A heal a failed read skipped (the local embedding server still loading, a store not answering yet) is tried again,
    at most ``len(HEAL_RETRY_WAITS)`` more times and only for what was skipped, so a refused entry is not probed
    again in the same start. Cancelling the task stops it during a wait."""
    from app.core.org_jobs import all_org_ids
    from app.utils.error_class import log_failure

    healed: list[str] = []
    only: set[str] | None = None
    for wait in (0.0, *HEAL_RETRY_WAITS):
        await asyncio.sleep(wait)
        try:
            org_ids = await all_org_ids(graph_provider, "vector_manifest_heal")
            configured = await configured_embedder(config_service)
        except Exception as e:
            log_failure(logger, "vector.manifest_heal.skipped", e, include_error_text=False)
            continue
        report = await registry.heal_unnamed_entries(
            configured.embedder, configured.model, org_ids=org_ids, multimodal=configured.multimodal, only=only,
        )
        healed += report.healed
        if not report.unreadable:
            if not report.skipped:
                break
            only = set(report.skipped)
    return healed


async def repair(
    registry: CollectionRegistry,
    configured: Configured,
    org_ids: list[str],
    *,
    collection: str | None,
    model: str | None,
    force: bool,
    sparse: bool,
    logger: logging.Logger,
    out: TextIO,
) -> int:
    """Show every source for each collection whose entry names no model; with ``model``, write it when allowed."""
    store = registry.manifest_store
    managed = await store.list(fresh=True, raise_if_unreadable=True)
    targets = [e for e in managed if lost_label(e) and collection in (None, e.name)]
    if collection is not None and not targets:
        named = next((e for e in managed if e.name == collection), None)
        if named is None:
            said = "no entry"
        elif named.embedding_model:
            said = f"names {named.embedding_model}; nothing to restore"
        else:
            said = f"a {named.collection_type} collection, whose model is not kept in its entry; nothing to restore"
        out.write(f"{collection}: {said}\n")
        return EXIT_REFUSED if model else 0
    if not targets:
        out.write("No collection entry is missing its embedding model.\n")
        return 0
    if model and len(targets) > 1:
        out.write("--apply needs --collection: more than one entry names no model.\n")
        return EXIT_REFUSED
    legacy = await store.config_service.get_config(MANIFEST_CONFIG_KEY, default={}, use_cache=False, raise_on_error=True)
    code = 0
    for entry in targets:
        found = await registry.assess_unnamed_entry(
            entry.name, configured.embedder, configured.model, org_ids=org_ids, multimodal=configured.multimodal
        )
        _show(entry, legacy, found, configured, sparse=sparse, out=out)
        if model and not await _apply(registry, entry, found, configured, model, force=force, logger=logger, out=out):
            code = EXIT_REFUSED
    return code


def _show(entry: ManagedCollection, legacy: object, found, configured: Configured, *, sparse: bool, out: TextIO) -> None:  # noqa: ANN001
    from app.modules.transformers.vectorstore import embed_key

    old = legacy.get(entry.name) if isinstance(legacy, dict) else None
    old_model = old.get("embedding_model") if isinstance(old, dict) else None
    probe = found.probe
    lines = [
        f"{entry.name}",
        f"  own entry:          names no model, dimension {entry.embedding_dimension}",
        f"  older whole-map:    {old_model or 'names no model'}",
        f"  epoch bound to:     {found.epoch_model or 'no model'}",
        f"  configured:         {configured.model} (dimension {probe.dimension if probe and probe.dimension else 'unknown'})",
    ]
    if probe is None:
        lines.append("  probe:              the collection does not exist")
    else:
        numbers = f"median {probe.median} p5 {probe.p5} min {probe.minimum}" if probe.median is not None else probe.reason
        capped = " (scan capped: a part of the collection only)" if probe.scan_capped else ""
        lines.append(f"  probe (configured): {probe.verdict.value}, {probe.sampled} of {probe.scanned} points, {numbers}{capped}")
        if probe.verdict is Verdict.FAIL:
            lines.append(
                f"  -> the vectors are not of {configured.model}: configure the model that built them (one of the sources"
                " above) as the embedding model and run this again, or reindex the knowledge base."
            )
        sampled_keys = sum(probe.embed_keys.values())
        for name in dict.fromkeys(m for m in (old_model, found.epoch_model, configured.model) if m):
            key = embed_key(configured.provider, name, entry.embedding_dimension, multimodal=configured.multimodal, sparse=sparse)
            lines.append(f"  embedKey {name}: {probe.embed_keys.get(key, 0)} of {sampled_keys} sampled keys")
    out.write("\n".join(lines) + "\n")


async def _apply(
    registry: CollectionRegistry, entry: ManagedCollection, found, configured: Configured, model: str,  # noqa: ANN001
    *, force: bool, logger: logging.Logger, out: TextIO,
) -> bool:
    def refuse(reason: str, detail: str) -> bool:
        out.write(f"  not written: {detail}\n")
        log_event(logger, "vector.manifest_repair.refused", level=logging.WARNING, collection=entry.name, model=model,
                  reason=reason)
        return False

    if not same_embedder(model, configured.model):
        return refuse("model_not_configured", f"the configured embedding model is {configured.model}; configure {model} first")
    dimension = len((await configured.embedder.aembed_documents(["dimension"]))[0])
    if dimension != entry.embedding_dimension:
        return refuse("dimension_differs", f"{model} makes {dimension}, the collection holds {entry.embedding_dimension}")
    probe = found.probe
    if probe is None:
        return refuse("collection_missing", "the collection does not exist")
    # --force overrides an inconclusive probe and the epoch check, never vectors the probe showed are another model's.
    if probe.verdict is Verdict.FAIL:
        return refuse("probe_failed", f"the stored vectors are not of {model}")
    if not force:
        if probe.scan_capped:
            return refuse("scan_capped", "the scan stopped at its bound, so the probe saw a part of the collection only")
        if found.epoch_conflict:
            return refuse("epoch_binds_another_model", f"the epoch is bound to {found.epoch_model}")
        if probe.verdict is not Verdict.PASS:
            return refuse("probe_not_passed", "the probe did not pass; --force writes it anyway")
    reason = await registry.restore_model(entry, configured.model, check_epoch=not force)
    if reason is not None:
        return refuse(reason, {"entry_changed": "the entry changed since it was read (another writer named it)",
                               "epoch_binds_another_model": "the epoch is now bound to another model"}.get(reason, reason))
    log_event(logger, "vector.manifest_repair.applied", level=logging.WARNING if force else logging.INFO,
              collection=entry.name, model=configured.model, forced=force,
              verdict=probe.verdict.value)
    out.write(f"  written: {entry.name} names {configured.model}" + (" (forced)" if force else "") + "\n")
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="manifest_repair", description=__doc__.split("\n\n")[0])
    parser.add_argument("--collection")
    parser.add_argument("--apply", action="store_true", help="write --model as the entry's model")
    parser.add_argument("--model")
    parser.add_argument("--force", action="store_true", help="write over an inconclusive probe and the epoch check (logged)")
    return parser


async def _main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.apply != bool(args.model) or (args.force and not args.apply):
        sys.stderr.write("--apply and --model go together, and --force needs both.\n")
        return 2
    from app.containers.query import QueryAppContainer
    from app.core.org_jobs import all_org_ids
    from app.services.model_identity.principal import service_principal
    from app.services.model_identity.runtime import call_scope
    from app.services.model_identity.workload import Workload

    container = QueryAppContainer.init("manifest_repair")
    config_service = container.config_service()
    graph_provider = await container.graph_provider()
    try:
        registry = await container.collection_registry()
        vector_db = await container.vector_db_service()
        org_ids = await all_org_ids(graph_provider, _JOB)
        async with call_scope(service_principal(_JOB), Workload.SYSTEM, config_service=config_service, container=container):
            return await repair(
                registry, await configured_embedder(config_service), org_ids,
                collection=args.collection, model=args.model if args.apply else None, force=args.force,
                sparse=vector_db.get_capabilities().supports_sparse_vectors, logger=container.logger(), out=sys.stdout,
            )
    finally:
        await graph_provider.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
