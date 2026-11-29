"""Export a sample of indexed records' blocks for the point-policy eval. Read-only.

Reads each record's stored blocks the way the indexer's backfills do (``record_artifact_reader`` over
``BlobStorage``: the processed record kept in blob storage, no source fetch, no parse, no model call) and
writes one ``<virtual record id>.json`` per record (the stored-record document, which ``sample.py`` reads).
It writes nothing to any store.

It needs the deployment's configuration (KV store, graph and storage settings), so run it where the
indexing service runs, for example inside its container, with an output directory mounted there:

  python -m tests.evals.point_policy.export_sample --org-id ORG --sample 100 --out /tmp/policy-sample
  python -m tests.evals.point_policy.export_sample --org-id ORG --ids ids.txt --out /tmp/policy-sample

``--sample N`` draws N records at random (seeded) from the org's COMPLETED records, reading only their keys
and ids; ``--ids`` takes virtual record ids, one per line.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

_PAGE = 1000
_FIELDS = ["_key", "virtualRecordId", "orgId", "indexingStatus"]


async def _sample_ids(graph: object, org_id: str, count: int, seed: int) -> list[str]:
    from app.config.constants.arangodb import CollectionNames, ProgressStatus

    ids: list[str] = []
    after = None
    while True:
        rows = await graph.get_documents_paginated(
            collection=CollectionNames.RECORDS.value, limit=_PAGE, sort_field="_key", after_key=after,
            filters={"orgId": org_id, "indexingStatus": ProgressStatus.COMPLETED.value},
            return_fields=_FIELDS, raise_on_error=True,
        ) or []
        ids.extend(r["virtualRecordId"] for r in rows if r.get("virtualRecordId"))
        if len(rows) < _PAGE:
            break
        after = rows[-1]["_key"]
    unique = sorted(set(ids))
    return sorted(random.Random(seed).sample(unique, min(count, len(unique))))


async def export(argv: Sequence[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m tests.evals.point_policy.export_sample", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--org-id", required=True)
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--sample", type=int, metavar="N")
    which.add_argument("--ids", type=Path, help="file of virtual record ids, one per line")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--seed", type=int, default=7)
    args = p.parse_args(argv)

    from app.config.configuration_service import ConfigurationService
    from app.config.providers.encrypted_store import EncryptedKeyValueStore
    from app.core.org_context import for_org
    from app.modules.artifacts.reader import record_artifact_reader
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.graph_db.graph_db_provider_factory import GraphDBProviderFactory

    logger = logging.getLogger("point_policy_export")
    config = ConfigurationService(logger=logger, key_value_store=EncryptedKeyValueStore(logger=logger))
    graph = await GraphDBProviderFactory.create_provider(logger, config)
    reader = record_artifact_reader(BlobStorage(logger, config, graph))
    args.out.mkdir(parents=True, exist_ok=True)
    written, missing = 0, 0
    with for_org(args.org_id, job="point_policy_export"):
        if args.ids:
            vrids = [line.strip() for line in args.ids.read_text().splitlines() if line.strip()]
        else:
            vrids = await _sample_ids(graph, args.org_id, args.sample, args.seed)
        lookups = await reader.lookup_many(vrids) if vrids else {}
        for vrid in vrids:
            stored = await reader.read_record(vrid, args.org_id, lookup=lookups.get(vrid))
            containers = (stored or {}).get("block_containers")
            if not containers:
                missing += 1
                continue
            doc = {"virtual_record_id": vrid, "block_containers": containers}
            (args.out / f"{vrid}.json").write_text(json.dumps(doc, default=str), encoding="utf-8")
            written += 1
    print(json.dumps({"written": written, "missing_blocks": missing, "out": str(args.out)}))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(export(sys.argv[1:])))
