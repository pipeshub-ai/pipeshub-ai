# pyright: ignore-file

"""Salesforce access parity on a generated org (generated_org.py), person by person.

The org is the simulator's `perm` shape: every way Salesforce grants a record (ownership, the role hierarchy,
View/Modify All Data, object-level View All through a permission set, manual shares to users, groups and roles,
owner- and criteria-based sharing rules, account/opportunity/case teams, territories, a sharing set, queues,
portal roles) and the people who must read nothing (inactive, frozen, Chatter Free, the site guest, someone with
no Salesforce account). For each person, the records PipesHub lets them read must be exactly the simulator's
oracle (``GET /_sim/salesforce/expected``). A difference is one of:

  MISSING    a record in scope is not in PipesHub
  STALE      a record out of scope is still readable
  DUPLICATE  two PipesHub records for one Salesforce record
  LEAK       a person reads a record Salesforce does not let them read
  DENIED     a person cannot read a record Salesforce lets them read

  TC-SF-ACC-01  the records in scope, nothing missing, stale or duplicated
  TC-SF-ACC-02  each person's access equals Salesforce's (one test per kind of person)
  TC-SF-ACC-03  a created-date filter keeps exactly the records created in its window, for everyone; cleared,
                everything comes back
  TC-SF-ACC-04  a full resync after a burst of changes (creates, edits, deletes, undeletes, shares and unshares,
                owner transfers, moved deals, group changes, deactivations and freezes) matches again
"""

import logging
import time
from collections import Counter

import pytest
import pytest_asyncio

from connectors.gmail.gmail_users import ensure_active_user  # type: ignore[import-not-found]
from connectors.salesforce.access import (  # type: ignore[import-not-found]
    RECORD_TYPES,
    _doc,
    _ext,
    _id,
    _parent,
    _simulated_only,
)
from connectors.salesforce.constants import SYNC_TIMEOUT_SEC  # type: ignore[import-not-found]
from connectors.salesforce.generated_org import PERSONA_KINDS, personas, spec  # type: ignore[import-not-found]
from helper.graph_provider import GraphProviderProtocol
from helper.graph_provider_utils import wait_for_sync_completion
from pipeshub_client import PipeshubClient

logger = logging.getLogger("salesforce-sim-access")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.salesforce,
    pytest.mark.salesforce_sim,
    pytest.mark.asyncio(loop_scope="session"),
]

PORTAL_TYPES = ("PowerPartner", "PowerCustomerSuccess", "CspLitePortal")
# Differences a known connector behaviour explains (the simulator's harness names them the same way,
# harness/salesforce/scenarios/test_92_generated.py). Each has its own strict xfail below, so a fix shows.
FILE_COPY_PARENT_ONLY = "file_copy_parent_only"
FILE_LINK_VISIBILITY_IGNORED = "file_link_visibility_ignored"
ARCHIVED_TASK_QUERY = "archived_task_query"

_explained: Counter = Counter()


@pytest.fixture(scope="module")
def generated_org(salesforce_source, salesforce_base_org) -> dict:
    _simulated_only(salesforce_source)
    return salesforce_source.load(spec(salesforce_source.admin_email))


@pytest.fixture(scope="module")
def people(salesforce_source, generated_org) -> dict[str, str]:
    found = personas(salesforce_source, salesforce_source.admin_email)
    logger.info("people: %s", found)
    return found


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def salesforce_users(people: dict[str, str], users_client, graph_provider) -> dict[str, str]:
    """Overrides the conftest's: PipesHub accounts for the generated org's people (e-mail -> user id)."""
    return {mail: await ensure_active_user(users_client, graph_provider, mail) for mail in sorted(set(people.values()))}


@pytest.fixture(scope="module")
def org_id(pipeshub_client: PipeshubClient) -> str:
    return pipeshub_client.org_id


async def _present(graph_provider: GraphProviderProtocol, connector_id: str) -> tuple[dict[str, dict], list[str]]:
    """The connector's live records by external id, and the external ids stored more than once."""
    out: dict[str, dict] = {}
    seen: Counter = Counter()
    for record_type in RECORD_TYPES:
        for record in await graph_provider.fetch_records_by_type(connector_id, record_type):
            if not record.get("isDeleted"):
                out[_ext(record)] = record
                seen[_ext(record)] += 1
    return out, sorted(e for e, n in seen.items() if n > 1)


async def _reads(graph_provider, present: dict[str, dict], user_id: str, org_id: str) -> set[str]:
    by_id = {_id(r): ext for ext, r in present.items()}
    allowed = await graph_provider.filter_accessible_record_ids(list(by_id), user_id, org_id)
    return {by_id[i] for i in allowed if i in by_id}


def _archived_tasks(source) -> set[str]:
    """Tasks Salesforce has archived (closed, over a year old): only queryAll returns them."""
    return {r["Id"] for r in source.soql("SELECT Id FROM Task WHERE IsArchived = true", all_rows=True)}


def _portal_emails(source) -> set[str]:
    return {(u.get("Email") or "").lower() for u in source.soql("SELECT Email, UserType FROM User")
            if u.get("UserType") in PORTAL_TYPES}


def _internal_only_links(source, docs: set[str]) -> set[tuple[str, str]]:
    """(document, record) pairs whose link hides the file from external users (Visibility InternalUsers)."""
    out: set[tuple[str, str]] = set()
    ids = sorted(docs)
    for i in range(0, len(ids), 100):
        quoted = ",".join(f"'{d}'" for d in ids[i:i + 100])
        for row in source.soql("SELECT ContentDocumentId, LinkedEntityId, Visibility FROM ContentDocumentLink "
                               f"WHERE ContentDocumentId IN ({quoted})"):
            if row.get("Visibility") == "InternalUsers":
                out.add((row["ContentDocumentId"], row["LinkedEntityId"]))
    return out


async def _person_diff(source, graph_provider, connector_id: str, email: str, user_id: str, org_id: str,
                       filters: dict | None = None) -> tuple[dict[str, list[str]], Counter]:
    """LEAK / DENIED for one person (files compared per document, as in DESIGN.md), and the differences a
    known connector behaviour explains, by name."""
    present, _ = await _present(graph_provider, connector_id)
    expected = source.sim.expected(email, filters)
    have = await _reads(graph_provider, present, user_id, org_id)
    want = {e for e, t in expected.items() if t != "FILE"}
    got = {e for e in have if present.get(e, {}).get("recordType") != "FILE"}
    want_docs = {_doc(e) for e, t in expected.items() if t == "FILE"}
    got_docs = {_doc(e) for e in have if present.get(e, {}).get("recordType") == "FILE"}
    archived = _archived_tasks(source)
    explained: Counter = Counter()
    out: dict[str, list[str]] = {"LEAK": [f"{present[e].get('recordType')} {e}" for e in sorted(got - want)],
                                 "DENIED": []}
    for ext in sorted(want - got):
        if ext in archived and ext not in present:
            explained[ARCHIVED_TASK_QUERY] += 1
        else:
            out["DENIED"].append(f"{expected[ext]} {ext}")
    copies: dict[str, set[str]] = {}
    for ext, record in present.items():
        if record.get("recordType") == "FILE":
            copies.setdefault(_doc(ext), set()).add(_parent(record) or ext.split("-", 1)[-1])
    expected_parents: dict[str, set[str]] = {}
    for ext, kind in expected.items():
        if kind == "FILE":
            expected_parents.setdefault(_doc(ext), set()).add(ext.split("-", 1)[-1])
    for doc in sorted(want_docs - got_docs):
        if expected_parents.get(doc) and expected_parents[doc] <= archived:
            explained[ARCHIVED_TASK_QUERY] += 1  # its only records are archived tasks, missing with them
        elif not (copies.get(doc, set()) & want):
            # The connector gives each copy only its record's readers; Salesforce also shows the file to its
            # owner, whoever it is shared with and readers of any linked record.
            explained[FILE_COPY_PARENT_ONLY] += 1
        else:
            out["DENIED"].append(f"FILE {doc}")
    leaked_docs = got_docs - want_docs
    if leaked_docs and email in _portal_emails(source):
        hidden = _internal_only_links(source, leaked_docs)
        for doc in sorted(leaked_docs):
            # A link marked InternalUsers still lends its record's external readers the file.
            if any((doc, parent) in hidden for parent in copies.get(doc, set()) & got):
                explained[FILE_LINK_VISIBILITY_IGNORED] += 1
            else:
                out["LEAK"].append(f"FILE {doc}")
    else:
        out["LEAK"] += [f"FILE {doc}" for doc in sorted(leaked_docs)]
    return out, explained


async def _scope_diff(source, graph_provider, connector_id: str, readers: dict[str, set[str]] | None = None,
                      filters: dict | None = None) -> tuple[dict[str, list[str]], Counter]:
    """MISSING / STALE / DUPLICATE for the connector, and the differences a known cause explains."""
    present, duplicated = await _present(graph_provider, connector_id)
    everything = source.sim.expected(source.admin_email, filters)
    missing = sorted(e for e in everything if e not in present)
    explained: Counter = Counter()
    unexplained_missing = []
    if missing:
        archived = _archived_tasks(source)
        for e in missing:
            if e in archived or (everything[e] == "FILE" and e.split("-", 1)[-1] in archived):
                explained[ARCHIVED_TASK_QUERY] += 1
            else:
                unexplained_missing.append(f"{everything[e]} {e}")
    reachable = set().union(*readers.values()) if readers else set()
    stale = [f"{r.get('recordType')} {e}" for e, r in present.items() if e not in everything and e in reachable]
    return {"MISSING": unexplained_missing, "STALE": stale, "DUPLICATE": duplicated}, explained


class TestSalesforceGeneratedOrgAccess:

    @pytest.mark.order(1)
    async def test_tc_sf_acc_01_records_in_scope(self, salesforce_source, salesforce_connector, salesforce_users,
                                                 graph_provider, org_id):
        present, _ = await _present(graph_provider, salesforce_connector)
        readers = {m: await _reads(graph_provider, present, uid, org_id) for m, uid in salesforce_users.items()}
        problems, explained = await _scope_diff(salesforce_source, graph_provider, salesforce_connector, readers)
        _explained.update(explained)
        logger.info("records: %s; explained: %s", dict(Counter(r.get("recordType") for r in present.values())),
                    dict(explained))
        assert not any(problems.values()), {k: v[:10] for k, v in problems.items() if v}

    @pytest.mark.order(2)
    @pytest.mark.parametrize("kind", PERSONA_KINDS)
    async def test_tc_sf_acc_02_person_reads_what_salesforce_lets_them(
            self, kind, people, salesforce_source, salesforce_connector, salesforce_users, graph_provider, org_id):
        if kind not in people:
            pytest.skip(f"this org has no {kind} person")
        mail = people[kind]
        problems, explained = await _person_diff(salesforce_source, graph_provider, salesforce_connector, mail,
                                                 salesforce_users[mail], org_id)
        _explained.update(explained)
        want = len(salesforce_source.sim.expected(mail))
        logger.info("%s (%s): oracle %d, LEAK %d, DENIED %d, explained %s", kind, mail, want,
                    len(problems["LEAK"]), len(problems["DENIED"]), dict(explained))
        assert not any(problems.values()), {k: v[:10] for k, v in problems.items() if v}

    @pytest.mark.order(3)
    @pytest.mark.xfail(strict=True, reason=(
        "Known connector behaviour: each FILE copy gets only its own record's readers, so a person Salesforce "
        "shows the file to (its owner, a share, a reader of another linked record) cannot read it in PipesHub "
        "(salesforce/connector.py, _sync_files: one record per ContentDocumentLink)."))
    async def test_tc_sf_acc_02b_files_follow_salesforce_file_sharing(self, salesforce_connector):
        assert not _explained[FILE_COPY_PARENT_ONLY], dict(_explained)

    @pytest.mark.order(3)
    @pytest.mark.xfail(strict=True, reason=(
        "KNOWN BUG: the connector never reads ContentDocumentLink.Visibility (salesforce/connector.py selects "
        "ContentDocumentId, LinkedEntityId and LinkedEntity.Type only), so a file on an InternalUsers link is "
        "readable by the record's portal (external) readers."))
    async def test_tc_sf_acc_02c_no_internal_only_file_reaches_portal_users(self, salesforce_connector):
        assert not _explained[FILE_LINK_VISIBILITY_IGNORED], dict(_explained)

    @pytest.mark.order(3)
    @pytest.mark.xfail(strict=True, reason=(
        "KNOWN BUG: tasks are read with /query (salesforce/connector.py _get_updated_task), which leaves out "
        "archived tasks (closed, over a year old; only /queryAll returns them), so they and their files are "
        "missing for everyone."))
    async def test_tc_sf_acc_02d_archived_tasks_are_synced(self, salesforce_connector):
        assert not _explained[ARCHIVED_TASK_QUERY], dict(_explained)

    @pytest.mark.order(4)
    async def test_tc_sf_acc_03_created_date_filter(self, people, salesforce_source, salesforce_connector,
                                                    salesforce_users, pipeshub_client, graph_provider, org_id):
        start = int(time.time() * 1000) - 180 * 86_400_000
        created = {"created": {"operator": "is_after", "type": "datetime", "value": {"start": start, "end": None}}}
        sample = [people[k] for k in ("admin_view_modify_all", "manager", "rep", "partner_portal", "no_role")
                  if k in people]
        was_active = bool(pipeshub_client.get_connector(salesforce_connector).get("isActive"))
        try:
            pipeshub_client.update_connector_filters_sync_safe(salesforce_connector,
                                                               filters={"sync": {"values": created}})
            await wait_for_sync_completion(pipeshub_client, graph_provider, salesforce_connector, timeout=SYNC_TIMEOUT_SEC)
            everything = salesforce_source.sim.expected(salesforce_source.admin_email, created)
            assert 0 < len(everything) < len(salesforce_source.sim.expected(salesforce_source.admin_email)), \
                "the window must keep some records and leave some out"
            present, _ = await _present(graph_provider, salesforce_connector)
            readers = {m: await _reads(graph_provider, present, salesforce_users[m], org_id) for m in sample}
            problems, _ = await _scope_diff(salesforce_source, graph_provider, salesforce_connector, readers, created)
            for mail in sample:
                diff, _ = await _person_diff(salesforce_source, graph_provider, salesforce_connector, mail,
                                             salesforce_users[mail], org_id, created)
                problems.update({f"{mail} {k}": v for k, v in diff.items() if v})
            assert not any(problems.values()), {k: v[:10] for k, v in problems.items() if v}
        finally:
            try:
                pipeshub_client.update_connector_filters_sync_safe(salesforce_connector,
                                                                   filters={"sync": {"values": {}}})
            finally:
                if was_active and not pipeshub_client.get_connector(salesforce_connector).get("isActive"):
                    pipeshub_client.toggle_sync(salesforce_connector, enable=True)
                await wait_for_sync_completion(pipeshub_client, graph_provider, salesforce_connector, timeout=SYNC_TIMEOUT_SEC)
        for mail in sample:
            diff, _ = await _person_diff(salesforce_source, graph_provider, salesforce_connector, mail,
                                         salesforce_users[mail], org_id)
            assert not any(diff.values()), (mail, {k: v[:10] for k, v in diff.items() if v})

    @pytest.mark.order(5)
    async def test_tc_sf_acc_04_full_resync_after_a_burst_of_changes(
            self, people, salesforce_source, salesforce_connector, salesforce_users, pipeshub_client,
            graph_provider, org_id):
        changes = salesforce_source.sim._call("POST", "/_sim/salesforce/clock/advance", {"epochs": 1, "seconds": 60})
        logger.info("changes applied: %s", changes)
        pipeshub_client.resync_connector(salesforce_connector, full_sync=True, connector_name="Salesforce")
        await wait_for_sync_completion(pipeshub_client, graph_provider, salesforce_connector, timeout=SYNC_TIMEOUT_SEC)
        present, _ = await _present(graph_provider, salesforce_connector)
        readers = {m: await _reads(graph_provider, present, uid, org_id) for m, uid in salesforce_users.items()}
        problems, _ = await _scope_diff(salesforce_source, graph_provider, salesforce_connector, readers)
        for kind, mail in sorted(people.items()):
            diff, _ = await _person_diff(salesforce_source, graph_provider, salesforce_connector, mail,
                                         salesforce_users[mail], org_id)
            problems.update({f"{kind} {k}": v for k, v in diff.items() if v})
        assert not any(problems.values()), {k: v[:10] for k, v in problems.items() if v}
