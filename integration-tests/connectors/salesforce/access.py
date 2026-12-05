"""What the Salesforce suites compare: the connector's records in PipesHub and who PipesHub lets
read them, against the simulator's oracle (see DESIGN.md)."""

import asyncio
import logging
from typing import Awaitable, Callable

import pytest

from connectors.salesforce.constants import SYNC_TIMEOUT_SEC  # type: ignore[import-not-found]
from helper.graph_provider import GraphProviderProtocol
from helper.graph_provider_utils import async_poll_until, wait_for_sync_completion
from pipeshub_client import PipeshubClient

logger = logging.getLogger("salesforce-it")

RECORD_TYPES = ("DEAL", "CASE", "TASK", "PRODUCT", "FILE")
# Salesforce's getDeleted ignores seconds: a deletion is listed from the next whole minute.
SYNC_ATTEMPTS = 5
SYNC_GAP_SEC = 20


def _ext(record: dict) -> str:
    return record.get("externalRecordId") or record.get("external_record_id") or ""


def _group(record: dict) -> str:
    return record.get("externalGroupId") or record.get("external_record_group_id") or ""


def _parent(record: dict) -> str:
    return record.get("externalParentId") or record.get("parent_external_record_id") or ""


def _id(record: dict) -> str:
    return record.get("id") or record.get("_key") or ""


def _simulated_only(salesforce_source) -> None:
    if not salesforce_source.simulated:
        pytest.skip("changes the org: runs against the simulator only (the live org is read only)")


async def _records(graph_provider: GraphProviderProtocol, connector_id: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for record_type in RECORD_TYPES:
        for record in await graph_provider.fetch_records_by_type(connector_id, record_type):
            if not record.get("isDeleted"):
                out[_ext(record)] = record
    return out


async def _readable(graph_provider, connector_id: str, user_id: str, org_id: str) -> set[str]:
    """External ids of the connector's records PipesHub lets the user read."""
    records = await _records(graph_provider, connector_id)
    by_id = {_id(r): ext for ext, r in records.items()}
    allowed = await graph_provider.filter_accessible_record_ids(list(by_id), user_id, org_id)
    return {by_id[i] for i in allowed if i in by_id}


def _doc(ext: str) -> str:
    """The document of a file copy (``<document>-<record>``)."""
    return ext.split("-", 1)[0]


async def _access_diff(source, graph_provider, connector_id: str, users: dict[str, str], org_id: str,
                       filters: dict | None = None) -> list[str]:
    """Every difference between PipesHub and Salesforce: records in scope missing or out of
    scope still present, and per user records read that should not be, or not read that should.

    A file is one record per record it is attached to, readable by that record's readers. Who
    may read the file is compared per document: a user reads some copy exactly when Salesforce
    lets them read the file. A copy readable by someone who cannot read its record is a leak."""
    sim = source.sim
    problems: list[str] = []
    everything = sim.expected(source.admin_email, filters)
    present = await _records(graph_provider, connector_id)
    for ext, record_type in everything.items():
        if ext not in present:
            problems.append(f"missing {record_type} {ext}")
    readable = {mail: await _readable(graph_provider, connector_id, user_id, org_id) for mail, user_id in users.items()}
    # A full sync unlinks what it no longer sees (no access edge is left); the node may stay.
    reachable = set().union(*readable.values()) if readable else set()
    for ext, record in present.items():
        if ext not in everything and ext in reachable:
            who = sorted(m for m, r in readable.items() if ext in r)
            problems.append(f"out of scope but readable by {who}: {record.get('recordType')} {record.get('recordName')}")
    for mail, user_id in users.items():
        expected = sim.expected(mail, filters)
        have = readable[mail]
        want = {e for e, t in expected.items() if t != "FILE"}
        got = {e for e in have if present.get(e, {}).get("recordType") != "FILE"}
        for ext in sorted(got - want):
            problems.append(f"{mail} reads {present.get(ext, {}).get('recordName', ext)} but may not")
        for ext in sorted(want - got):
            problems.append(f"{mail} cannot read {expected.get(ext)} {ext} but may")
        want_docs = {_doc(e) for e, t in expected.items() if t == "FILE"}
        got_docs = {_doc(e) for e in have if present.get(e, {}).get("recordType") == "FILE"}
        for doc in sorted(got_docs - want_docs):
            problems.append(f"{mail} reads file {doc} but may not")
        for doc in sorted(want_docs - got_docs):
            problems.append(f"{mail} cannot read file {doc} but may")
        for ext in have:
            record = present.get(ext, {})
            parent = _parent(record)
            if record.get("recordType") == "FILE" and parent in present and parent not in have:
                problems.append(f"{mail} reads {record.get('recordName')} on a record they cannot read")
    return problems


async def _sync_until(pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
                      connector_id: str, condition: Callable[[], Awaitable[bool]], what: str,
                      *, full: bool = False) -> None:
    """Incremental (or full) syncs, minutes apart as in the product, until ``condition`` holds."""
    for attempt in range(SYNC_ATTEMPTS):
        pipeshub_client.resync_connector(connector_id, full_sync=full, connector_name="Salesforce")
        await wait_for_sync_completion(pipeshub_client, graph_provider, connector_id, timeout=SYNC_TIMEOUT_SEC)
        try:
            await async_poll_until(condition, timeout=20, interval=5, description=what)
            return
        except TimeoutError:
            logger.info("%s not yet seen after sync %d", what, attempt + 1)
            await asyncio.sleep(SYNC_GAP_SEC)
    raise AssertionError(f"{what} not seen after {SYNC_ATTEMPTS} syncs")
