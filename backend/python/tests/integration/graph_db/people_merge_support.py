"""The people merge cases, store-agnostic: ``test_merge_people_real_backends.py`` runs them on Neo4j and ArangoDB,
``postgres/test_merge_people.py`` on PostgreSQL.

One org with two Atlassian Cloud connectors (Jira and Confluence) and a Jira Data Center one. Before the merge the
same account has a person node under each Cloud connector's own key; after it, one node under the namespace key.
"""
from __future__ import annotations

from typing import Any

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.people_merge_job import (
    merge_namespace_people,
)
from app.connectors.core.interfaces.connector.identity import ATLASSIAN_CLOUD

NS = ATLASSIAN_CLOUD


def ids(org: str) -> dict[str, str]:
    return {name: f"{org}-{name}" for name in (
        "jira", "conf", "dc", "pJ", "pC", "pN", "pL", "pD", "pG", "pG2", "pOld", "r1", "r2", "r3", "r4", "r5", "r6")}


async def seed(graph: Any, org: str) -> dict[str, str]:  # noqa: ANN401
    k = ids(org)
    await graph.batch_upsert_nodes([{"id": org, "_key": org, "name": "Org", "accountType": "enterprise", "isActive": True}],
                                   C.ORGS.value)
    apps = [(k["jira"], Connectors.JIRA.value), (k["conf"], Connectors.CONFLUENCE.value),
            (k["dc"], Connectors.JIRA_DATA_CENTER.value)]
    await graph.batch_upsert_nodes([
        {"id": a, "_key": a, "orgId": org, "name": t, "type": t, "appGroup": "Atlassian", "scope": "team",
         "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for a, t in apps
    ], C.APPS.value)
    await graph.batch_create_edges([
        {"from_id": org, "from_collection": C.ORGS.value, "to_id": a, "to_collection": C.APPS.value,
         "createdAtTimestamp": 1} for a, _ in apps
    ], C.ORG_APP_RELATION.value)
    people = {
        "pJ": (f"{k['jira']}:acc-1", 10), "pC": (f"{k['conf']}:acc-1", 5),       # one account, a node per connector
        "pN": (f"{NS}:acc-2", 7),                                               # already under the namespace
        "pL": (f"{k['jira']}:557058:abc", 3),                                   # an account id holding a colon
        "pD": (f"{k['dc']}:acc-1", 1),                                          # Data Center: its own key, untouched
        "pG": (f"{k['jira']}:acc-3", 3), "pG2": (f"{k['conf']}:acc-3", 2),      # pG holds a grant
    }
    await graph.batch_upsert_nodes([
        {"id": k[n], "_key": k[n], "orgId": org, "sourceKey": key, "fullName": "Ann", "createdAtTimestamp": created,
         "updatedAtTimestamp": created} for n, (key, created) in people.items()
    ], C.PEOPLE.value)
    await graph.batch_upsert_nodes([
        {"id": k[r], "_key": k[r], "orgId": org, "recordName": r, "recordType": "TICKET", "connectorId": k["jira"],
         "externalRecordId": k[r], "origin": "CONNECTOR", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
         "version": 1, "isDeleted": False} for r in ("r1", "r2", "r3", "r4", "r5", "r6")
    ], C.RECORDS.value)
    await name(graph, [("r1", "pJ", "ASSIGNED_TO"), ("r2", "pC", "AUTHORED_BY"), ("r3", "pJ", "REPORTED_BY"),
                       ("r3", "pC", "REPORTED_BY"), ("r4", "pD", "ASSIGNED_TO"), ("r5", "pL", "ASSIGNED_TO"),
                       ("r6", "pG", "ASSIGNED_TO"), ("r6", "pG2", "REPORTED_BY")], k)
    # A role stored from the person to the record (as MENTIONED_IN mostly is).
    await graph.batch_create_entity_relations([
        {"_from": f"{C.PEOPLE.value}/{k['pJ']}", "_to": f"{C.RECORDS.value}/{k['r2']}", "edgeType": "MENTIONED_IN",
         "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
    ])
    await graph.batch_create_edges([
        {"from_id": k["pG"], "from_collection": C.PEOPLE.value, "to_id": k["r6"], "to_collection": C.RECORDS.value,
         "type": "USER", "role": "READER", "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
    ], C.PERMISSION.value)
    return k


async def name(graph: Any, triples: list[tuple[str, str, str]], k: dict[str, str]) -> None:  # noqa: ANN401
    await graph.batch_create_entity_relations([
        {"_from": f"{C.RECORDS.value}/{k[r]}", "_to": f"{C.PEOPLE.value}/{k[p]}", "edgeType": edge,
         "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for r, p, edge in triples
    ])


async def people(graph: Any, org: str) -> dict[str, str]:  # noqa: ANN401
    """Person id -> source key, every person of the org with one."""
    out, after = {}, ""
    while True:
        page = await graph.get_people_by_source_key_prefixes(org, [""], after_id=after, limit=2)
        out.update({str(r["id"]): str(r["sourceKey"]) for r in page})
        if len(page) < 2:
            return out
        after = str(page[-1]["id"])


async def merge(graph: Any, org: str) -> Any:  # noqa: ANN401
    return await merge_namespace_people(graph, org, NS)


def _account(key: str, k: dict[str, str]) -> str:
    """The account a source key names: Data Center ids are their own identity, apart from Cloud accounts."""
    for prefix, tag in ((f"{NS}:", ""), (f"{k['jira']}:", ""), (f"{k['conf']}:", ""), (f"{k['dc']}:", "dc/")):
        if key.startswith(prefix):
            return tag + key[len(prefix):]
    raise AssertionError(key)


async def _accounts_named(graph: Any, org: str, named: Any, k: dict[str, str]) -> dict[str, set[tuple[str, str]]]:  # noqa: ANN401
    keys = await people(graph, org)
    return {r: {(t, _account(keys[p], k)) for t, p in pairs} for r, pairs in (await named(graph, org)).items()}


async def check_one_node_per_account(graph: Any, org: str, named: Any) -> None:  # noqa: ANN401
    """``named(graph, org)``: record -> {(edge type, person id)}, every entity relation between a record and a person
    of the org, in either direction."""
    k = await seed(graph, org)
    before = await _accounts_named(graph, org, named, k)
    run = await merge(graph, org)
    after_keys = await people(graph, org)
    assert after_keys == {
        k["pC"]: f"{NS}:acc-1", k["pN"]: f"{NS}:acc-2", k["pL"]: f"{NS}:557058:abc", k["pD"]: f"{k['dc']}:acc-1",
        k["pG"]: f"{k['jira']}:acc-3", k["pG2"]: f"{NS}:acc-3",
    }, after_keys
    assert (run.folded, run.complete) == (1, True)
    edges = await named(graph, org)
    assert edges[k["r1"]] == {("ASSIGNED_TO", k["pC"])}
    assert edges[k["r2"]] == {("AUTHORED_BY", k["pC"]), ("MENTIONED_IN", k["pC"])}
    assert edges[k["r3"]] == {("REPORTED_BY", k["pC"])}            # two edges of one role, now one
    assert edges[k["r4"]] == {("ASSIGNED_TO", k["pD"])}
    assert edges[k["r6"]] == {("ASSIGNED_TO", k["pG"]), ("REPORTED_BY", k["pG2"])}
    # Twin: every record names the same accounts in the same roles as before, so no record names a person it did not.
    # A person reaches an asker only through a record that names them, so a merge adds no one to any asker's people.
    assert await _accounts_named(graph, org, named, k) == before


async def check_rerun_and_old_pod(graph: Any, org: str, named: Any) -> None:  # noqa: ANN401
    k = await seed(graph, org)
    await merge(graph, org)
    settled = await people(graph, org)
    again = await merge(graph, org)
    assert (again.groups, again.folded, await people(graph, org)) == (0, 0, settled)
    # A pod of an older build writes the account under the Jira connector's own key again.
    await graph.batch_upsert_nodes([{"id": k["pOld"], "_key": k["pOld"], "orgId": org, "sourceKey": f"{k['jira']}:acc-1",
                                     "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.PEOPLE.value)
    await name(graph, [("r4", "pOld", "REPORTED_BY")], k)
    await merge(graph, org)
    assert await people(graph, org) == settled
    assert ("REPORTED_BY", k["pC"]) in (await named(graph, org))[k["r4"]]


async def check_merge_people_contract(graph: Any, org: str, named: Any) -> None:  # noqa: ANN401
    k = await seed(graph, org)
    # Folding a person that holds a grant, one of another org, a missing id or the survivor itself does nothing.
    folded = await graph.merge_people(org, k["pC"], [k["pG"], k["pC"], "nobody", ""], source_key=f"{NS}:acc-1")
    assert folded == []
    assert k["pG"] in await people(graph, org)
    folded = await graph.merge_people(org, k["pC"], [k["pJ"]], source_key=f"{NS}:acc-1")
    assert folded == [k["pJ"]]
    assert await graph.merge_people(org, k["pC"], [k["pJ"]], source_key=f"{NS}:acc-1") == []
    # A survivor that is not a person of the org folds nothing.
    assert await graph.merge_people(org, "nobody", [k["pN"]], source_key=f"{NS}:acc-2") == []
    assert k["pN"] in await people(graph, org)
