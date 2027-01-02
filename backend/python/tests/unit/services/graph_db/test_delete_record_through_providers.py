"""DELETE /api/v1/records/{record_id} driven through the real Neo4j and ArangoDB
providers over a fake driver that answers their statements from one small graph
(``_Graph``). The access check is not stubbed, so the tests pin what it returns
for each kind of stored record, that synced records are refused with no
destructive statement reaching the database, and that knowledge-base uploads are
deleted only for a write role in the caller's org.
"""

import inspect
import re
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

import app.connectors.api.router as router_mod
import app.edition_config  # noqa: F401  (binds the edition seams before the router loads)
from app.config.constants.arangodb import GraphNames
from app.config.constants.neo4j import collection_to_label
from app.connectors.api.router import delete_record
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.schema.arango.graph import EDGE_DEFINITIONS
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.taxonomy import TAXONOMY_EDGE_COLLECTIONS

pytestmark = pytest.mark.usefixtures("hard_delete_by_default")  # these cover the hard delete

ORG_A = "org-A"
ORG_B = "org-B"
RECORD_ID = "rec-1"
USER = {"id": "ukey-a", "_key": "ukey-a", "userId": "user-a", "orgId": ORG_A, "email": "a@example.com"}
KB_APP = {"id": "kb-1", "_key": "kb-1", "name": "Handbook", "orgId": ORG_A, "type": "KB"}


def _record(**fields: Any) -> dict:
    return {
        "recordName": "doc",
        "externalRecordId": "ext-1",
        "recordType": "FILE",
        "orgId": ORG_A,
        "connectorId": "kb-1",
        "virtualRecordId": "vr-1",
        "version": 1,
        **fields,
    }


KB_FILE = _record(origin="UPLOAD", connectorName="KB")
KB_FOLDER = _record(origin="UPLOAD", connectorName="KB", mimeType="application/vnd.folder")
KB_LEGACY_NO_CONNECTOR_NAME = _record(origin="UPLOAD")
ARTIFACT = _record(origin="UPLOAD", connectorName="CODING_SANDBOX", recordType="ARTIFACT", connectorId="coding_sandbox_org-A")
CHAT_ATTACHMENT = _record(origin="UPLOAD", connectorName="ATTACHMENTS", connectorId="attachments_org-A")
DRIVE_FILE = _record(origin="CONNECTOR", connectorName="DRIVE", connectorId="conn-1")
GMAIL_MAIL = _record(origin="CONNECTOR", connectorName="GMAIL", recordType="MAIL", connectorId="conn-1")
OUTLOOK_MAIL = _record(origin="CONNECTOR", connectorName="OUTLOOK", recordType="MAIL", connectorId="conn-1")
OUTLOOK_PERSONAL_MAIL = _record(
    origin="CONNECTOR", connectorName="OUTLOOK PERSONAL", recordType="MAIL", connectorId="conn-1"
)
LOCAL_FS_FILE = _record(origin="CONNECTOR", connectorName="LOCAL_FS", connectorId="conn-1")
CONFLUENCE_PAGE = _record(origin="CONNECTOR", connectorName="CONFLUENCE", recordType="WEBPAGE", connectorId="conn-1")
JIRA_TICKET = _record(origin="CONNECTOR", connectorName="JIRA", recordType="TICKET", connectorId="conn-1")
LEGACY_NO_ORIGIN = _record(connectorName="DRIVE", connectorId="conn-1")
LEGACY_NEITHER = _record(connectorId="conn-1")

KB_ACCESS = [{"type": "KNOWLEDGE_BASE", "source": KB_APP, "folder": None}]
DIRECT_ACCESS = [{"type": "DIRECT", "source": USER, "role": "OWNER"}]
KB_CONTEXT = {"kb_id": "kb-1", "kb_name": "Handbook", "org_id": ORG_A}
CONNECTOR_APP = {"id": "conn-1", "_key": "conn-1", "name": "Drive", "orgId": ORG_A, "type": "DRIVE"}
APPS = {app["id"]: app for app in (CONNECTOR_APP, KB_APP)}
GRANTEES = [USER["id"], ORG_A]
# The edge collection each linked node is reached over.
LINK_EDGES = {**TAXONOMY_EDGE_COLLECTIONS, "departments": "belongsToDepartment"}


class _Graph:
    """What the graph holds in one scenario, read by both fake drivers.

    The caller belongs to ORG_A and may enter the connector conn-1. ``record`` is the
    one stored record, with nothing above it in the hierarchy, so a statement that
    walks up from it finds nothing. ``access`` lists how the caller reaches it: a
    DIRECT path is the caller's own grant on the record, a KNOWLEDGE_BASE path a
    grant on the Collection kb-1 that lets the caller enter it. ``kb_context`` is
    the Collection the record belongs to. ``kb_role`` is the role on the caller's
    own grant on the Collection; None when the grant is their organization's,
    which carries no role.
    """

    def __init__(self, record: dict | None, access: list | None, kb_context: dict | None, kb_role: str | None) -> None:
        self.record, self.kb_context, self.kb_role = record, kb_context, kb_role
        paths = {path["type"]: path for path in access or []}
        self.direct_role = (paths.get("DIRECT") or {}).get("role")
        self.enters_kb = "KNOWLEDGE_BASE" in paths or kb_role is not None

    def gated_apps(self, org_id: str) -> list[str]:
        held = [CONNECTOR_APP["id"]] + ([KB_APP["id"]] if self.enters_kb else [])
        return [app_id for app_id in held if APPS[app_id]["orgId"] == org_id]

    def granted_by(self, grantees: list[str]) -> bool:
        return self.direct_role is not None and USER["id"] in grantees

    def admits(self, org_id: str, gated_apps: list[str], seeded: bool, grantees: list[str]) -> bool:
        """The access rule for a record with no hierarchy parent. ``seeded``: the
        statement found a grant on the record inside its connector."""
        record = self.record
        if not record or record.get("orgId") != org_id:
            return False
        app = APPS.get(record.get("connectorId"))
        if app is None:
            return record.get("origin") not in (None, "CONNECTOR") and self.granted_by(grantees)
        if app["id"] not in gated_apps:
            return False
        belongs = app["type"] == "KB" and (self.kb_context or {}).get("kb_id") == app["id"]
        return belongs or seeded

    def paths(self, user_apps: list[str]) -> list[dict]:
        """The caller's own grants, as the details statement names them."""
        record = self.record or {}
        found: list[dict] = []
        if self.direct_role is not None and (
            record.get("origin") != "CONNECTOR" or record.get("connectorId") in user_apps
        ):
            found.append({"type": "DIRECT", "source": USER, "role": self.direct_role})
        if self.kb_context and self.kb_role is not None:
            found.append({"type": "KNOWLEDGE_BASE", "source": KB_APP, "role": self.kb_role, "folder": None})
        return found

    def deletable_root(self, record_ids: list[str], connector_id: str) -> dict | None:
        record = self.record
        if record and RECORD_ID in record_ids and record.get("connectorId") == connector_id:
            return record
        return None

    def uploads_under(self, roots: list[str], connector_id: str, upload: str) -> list[dict]:
        record = self.deletable_root(roots, connector_id)
        if not record or record.get("origin") != upload:
            return []
        return [{"origin": upload, "externalRecordId": record.get("externalRecordId"), "isFile": None}]


class _Driver:
    def __init__(self, record: dict | None, access: list | None, kb_context: dict | None, kb_role: str | None) -> None:
        self.graph = _Graph(record, access, kb_context, kb_role)
        self.attachments: dict[str, dict] = {}
        # attachment id -> the record its ATTACHMENT edge comes from (RECORD_ID unless set)
        self.attachment_parents: dict[str, str] = {}
        self.fail_reading: str | None = None
        self.fail_deleting: str | None = None
        # Each statement commits on its own, as with NEO4J_EXPLICIT_TRANSACTIONS off.
        self.deleted: set[str] = set()
        self.transactions: list[tuple[str, str]] = []
        self.record_role: str | None = None
        self.statements: list[tuple[str, dict]] = []
        # (record id, taxonomy collection, node id): the record's belongsTo* edges.
        self.links: list[tuple[str, str, str]] = []

    def opens_explicit_transaction(self, explicit: bool | None) -> bool:
        return False

    async def begin_transaction(self, read: list[str], write: list[str], explicit: bool | None = None) -> str:
        self.transactions.append(("begin", "txn-1"))
        return "txn-1"

    async def commit_transaction(self, txn_id: str) -> None:
        self.transactions.append(("commit", txn_id))

    async def abort_transaction(self, txn_id: str) -> None:
        self.transactions.append(("abort", txn_id))


class _Neo4jDriver(_Driver):
    async def execute_query(
        self, query: str, parameters: dict | None = None, txn_id: str | None = None, **_: object,
    ) -> list:
        params = parameters or {}
        self.statements.append((query, params))
        graph = self.graph
        if "AS nodeLabels" in query:
            # A deleted record has no edges left to read.
            return [
                {"recordId": rec, "entityId": node, "nodeLabels": [collection_to_label(collection)], "name": node}
                for rec, collection, node in self.links
                if rec in params.get("keys", []) and rec not in self.deleted
                and collection_to_label(collection) in params.get("labels", [])
            ]
        if "DETACH DELETE" in query:
            keys = set(params.get("record_ids") or []) | {params.get("record_key")} - {None}
            if self.fail_deleting in keys:
                raise RuntimeError("lock wait timeout")
            self.deleted |= keys
            if RECORD_ID in keys:
                graph.record = None
            return []
        if "relationshipType = 'ATTACHMENT'" in query:
            # Filters only on what the query names, as the database would.
            by_parent = "(:Record {id: $record_id})-[e:NODE_RELATION]->(a:Record)" in query
            by_org = "a.orgId = $org_id" in query
            return [
                {"id": key} for key, a in self.attachments.items()
                if (not by_parent or self.attachment_parents.get(key, RECORD_ID) == params.get("record_id"))
                and (not by_org or a.get("orgId") == params.get("org_id"))
            ]
        if params.get("key") in self.attachments and "DELETE" not in query:
            if params["key"] == self.fail_reading:
                raise RuntimeError("connection reset")
            return [{"n": {"id": params["key"], **self.attachments[params["key"]]}}] if "n:Record" in query else []
        if "MATCH (u:User {userId: $user_id})" in query:
            return [{"u": dict(USER)}]
        if "RETURN granteeIds AS grantees, gatedApps" in query:
            return [{"grantees": list(GRANTEES), "gatedApps": graph.gated_apps(params["org_id"])}]
        if "kh_linked AS grantees" in query:
            return [{"grantees": list(GRANTEES)}]
        if "AS items" in query:
            lists, record = params["kh_lists"], graph.record or {}
            seeded = graph.granted_by(lists["kh_grantees"]) and record.get("connectorId") == params["kh_conn"]
            if RECORD_ID not in lists["kh_ids"] or not graph.admits(
                params["org_id"], lists["gatedAppIds"], seeded, lists["granteeIds"],
            ):
                return [{"items": []}]
            return [{"items": [{
                "id": RECORD_ID, "vrid": record.get("virtualRecordId"), "connectorId": record.get("connectorId"),
                "indexingStatus": record.get("indexingStatus"), "isInternal": False,
            }]}]
        if "RETURN allAccess" in query:
            paths = graph.paths(params["kh_lists"]["user_apps_ids"])
            return [{"allAccess": paths}] if paths else []
        if "AS metadata" in query:
            return [{"metadata": {"departments": [], "categories": [], "topics": [], "languages": []}}]
        if "AS kb_context" in query:
            return [{"kb_context": graph.kb_context}] if graph.kb_context else []
        if "RETURN role AS role" in query:
            return [{"role": graph.kb_role}] if graph.kb_role else []
        if "AS isFile" in query:
            return graph.uploads_under(params["roots"], params["connector_id"], params["upload"])
        if "AS inventory" in query:
            root = graph.deletable_root(params["record_ids"], params["connector_id"])
            # The walk takes a record's attachments with it.
            attached = [{"record": {"id": key, **a}, "type_doc": None} for key, a in self.attachments.items()]
            return [{"inventory": {
                "valid_root_keys": [RECORD_ID] if root else [],
                "records_with_type": [{"record": {"id": RECORD_ID, **root}, "type_doc": None}, *attached] if root else [],
            }}]
        label = re.search(r"MATCH \(n:(\w+) \{id: \$key\}\)", query)
        if label and "DELETE" not in query and label.group(1) == "Record" and graph.record is not None:
            return [{"n": {"id": RECORD_ID, **graph.record}}]
        return []

    @property
    def destructive(self) -> list[str]:
        return [q for q, _ in self.statements if re.search(r"\bDELETE\b", q)]


class _ArangoDriver(_Driver):
    async def get_document(self, collection: str, key: str, txn_id: str | None = None, **_: Any) -> dict | None:
        if collection == "records" and self.graph.record is not None:
            return {"_key": RECORD_ID, "_id": f"records/{RECORD_ID}", **self.graph.record}
        return None

    async def execute_aql(self, query: str, bind_vars: dict | None = None, txn_id: str | None = None, **_: Any) -> list:
        bind = bind_vars or {}
        self.statements.append((query, bind))
        graph = self.graph
        record = graph.record or {}
        if "extractedNames: link.extractedNames" in query:
            return [
                {"recordId": rec, "collection": collection, "entityId": node, "name": node}
                for rec, collection, node in self.links
                if rec in bind.get("keys", [])
                and LINK_EDGES[collection] not in self.edge_collections_cleared
                and collection in bind.get("collections", [])
            ]
        if "directAccessPermissionEdge" in query:
            return [graph.paths(bind["user_apps_ids"]) or None]
        if "FILTER user.userId == @user_id" in query:
            return [dict(USER)]
        if "linked_grants" in query:
            granted = graph.granted_by(GRANTEES) and record.get("connectorId") is not None
            return [{
                "grantees": list(GRANTEES),
                "gatedApps": graph.gated_apps(bind["org_id"]),
                "grants": [{"id": RECORD_ID, "connectorId": record["connectorId"]}] if granted else [],
            }]
        if "kh_targets" in query:
            if RECORD_ID not in bind["kh_ids"] or record.get("orgId") != bind["org_id"]:
                return []
            ok = graph.admits(
                bind["org_id"], bind["gated_app_ids"], RECORD_ID in bind["granted"], bind["grantee_ids"],
            )
            walk = not ok and record.get("connectorId") in APPS and record["connectorId"] in bind["gated_app_ids"]
            if not (ok or walk):
                return []
            return [{
                "id": RECORD_ID, "vrid": record.get("virtualRecordId"), "connectorId": record.get("connectorId"),
                "indexingStatus": record.get("indexingStatus"), "isInternal": False, "ok": ok, "walk": walk,
            }]
        if "LET departments" in query:
            return [{"departments": [], "categories": [], "topics": [], "languages": []}]
        if "kb_candidate" in query:
            return [graph.kb_context]
        if "all_roles" in query:
            return [graph.kb_role]
        if "isFile: t.isFile" in query:
            return graph.uploads_under(bind["roots"], bind["connector_id"], bind["upload"])
        if "valid_root_keys" in query:
            root = graph.deletable_root(bind["record_ids"], bind["connector_id"])
            stored = {"_key": RECORD_ID, "_id": f"records/{RECORD_ID}", **root} if root else None
            return [{
                "valid_root_keys": [RECORD_ID] if root else [],
                "records_with_type": [{"record": stored, "type_target": None}] if root else [],
                "guard_edges": [],
            }]
        if "REMOVE doc IN @@records" in query and graph.record is not None and RECORD_ID in bind["keys"]:
            graph.record = None
            return [1]
        if "RETURN edge.role" in query:
            return [self.record_role] if self.record_role else []
        return []

    async def has_collection(self, name: str, **_: object) -> bool:
        return True

    async def collection_exists(self, name: str, **_: object) -> bool:
        return True

    async def ensure_persistent_index(self, collection: str, fields: list[str], **_: object) -> bool:
        return True

    async def ensure_ttl_index(self, collection_name: str, field: str, expire_after_s: int, **_: object) -> None:
        return None

    async def get_graph(self, graph_name: str) -> dict | None:
        # GET /_api/gharial/{graph} as ArangoDB answers it (and None for 404, as the client maps it).
        if graph_name != GraphNames.KNOWLEDGE_GRAPH.value:
            return None
        return {
            "error": False,
            "code": 200,
            "graph": {
                "_key": graph_name,
                "_id": f"_graphs/{graph_name}",
                "_rev": "_jT3hU2a---",
                "name": graph_name,
                "edgeDefinitions": [
                    {
                        "collection": ed["edge_collection"],
                        "from": ed["from_vertex_collections"],
                        "to": ed["to_vertex_collections"],
                    }
                    for ed in EDGE_DEFINITIONS
                ],
                "orphanCollections": [],
            },
        }

    @property
    def destructive(self) -> list[str]:
        return [q for q, _ in self.statements if re.search(r"\bREMOVE\b", q)]

    @property
    def edge_collections_cleared(self) -> set[str]:
        return {
            bind["@edge_collection"]
            for q, bind in self.statements
            if "@edge_collection" in bind and re.search(r"\bREMOVE\b", q)
        }


def _neo4j(record: dict | None, access: list | None, kb_context: dict | None, kb_role: str | None) -> tuple[Any, Any]:
    provider = Neo4jProvider(MagicMock(), MagicMock())
    driver = _Neo4jDriver(record, access, kb_context, kb_role)
    provider.client = driver
    provider.get_user_by_user_id = AsyncMock(return_value=dict(USER))
    return provider, driver


def _arango(record: dict | None, access: list | None, kb_context: dict | None, kb_role: str | None) -> tuple[Any, Any]:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    driver = _ArangoDriver(record, access, kb_context, kb_role)
    provider.http_client = driver
    provider._get_user_app_ids = AsyncMock(return_value=["conn-1"])
    return provider, driver


BACKENDS = [pytest.param(_neo4j, id="neo4j"), pytest.param(_arango, id="arango")]
Backend = Callable[[dict | None, list | None, dict | None, str | None], tuple[Any, Any]]


def _request(user_id: str = "user-a", org_id: str = ORG_A) -> MagicMock:
    user = {"userId": user_id, "orgId": org_id}
    req = MagicMock()
    req.state.user.get = lambda k, default=None: user.get(k, default)
    req.app.container.logger.return_value = MagicMock()
    # Platform settings never saved (soft delete off). A config service that cannot be read refuses the delete.
    req.app.container.config_service.return_value.get_config = AsyncMock(return_value={})
    return req


async def _delete(provider: Any, kafka: AsyncMock, org_id: str = ORG_A) -> dict:
    return await delete_record(RECORD_ID, _request(org_id=org_id), provider, kafka)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "record",
    [KB_FILE, KB_FOLDER, KB_LEGACY_NO_CONNECTOR_NAME, ARTIFACT, CHAT_ATTACHMENT, DRIVE_FILE, GMAIL_MAIL,
     JIRA_TICKET, LEGACY_NO_ORIGIN, LEGACY_NEITHER],
    ids=["kb-file", "kb-folder", "kb-legacy-no-connector-name", "artifact", "chat-attachment", "drive",
         "gmail", "jira", "legacy-no-origin", "legacy-neither"],
)
async def test_access_result_carries_the_stored_origin_and_connector_name(backend: Any, record: dict) -> None:
    # A Collection's record is reached through the Collection; a grant on the record alone does not open it.
    if record["connectorId"] == KB_APP["id"]:
        provider, _ = backend(record, KB_ACCESS, KB_CONTEXT, "READER")
    else:
        provider, _ = backend(record, DIRECT_ACCESS, None, None)

    result = await provider.check_record_access_with_details(user_id="user-a", org_id=ORG_A, record_id=RECORD_ID)

    assert isinstance(result, dict)
    returned = result["record"]
    assert returned.get("origin") == record.get("origin")
    assert returned.get("connectorName") == record.get("connectorName")
    assert returned.get("orgId") == ORG_A
    assert returned.get("id") == RECORD_ID


@pytest.mark.asyncio
async def test_neo4j_access_paths_statement_has_one_plan_for_any_number_of_apps() -> None:
    """Neo4j keys a cached plan on the text and on the size class of each top-level string and list. The statement
    takes seconds to plan, so users with one app and with several must share its plan."""
    plan_keys, apps = [], []
    for access in (DIRECT_ACCESS, DIRECT_ACCESS + KB_ACCESS):
        provider, driver = _neo4j(DRIVE_FILE, access, None, None)
        result = await provider.check_record_access_with_details("user-a", ORG_A, RECORD_ID)
        assert result is not None
        assert result["permissions"][0]["accessType"] == "DIRECT"
        # The planning (``EXPLAIN``) of a cold statement comes before the read itself.
        [(query, params)] = [(q, p) for q, p in driver.statements if "RETURN allAccess" in q and "EXPLAIN " not in q]
        assert query.count("$kh_lists.user_apps_ids") == 2, "both tests of the record's connector read the user's apps"
        assert "$user_apps_ids" not in query
        plan_keys.append((query, {name: Neo4jProvider._kh_size_class(value) for name, value in params.items()}))
        apps.append(sorted(params["kh_lists"]["user_apps_ids"]))

    assert apps == [["conn-1"], ["conn-1", "kb-1"]]
    assert plan_keys[0] == plan_keys[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_access_result_is_none_without_an_access_path_or_without_the_record(backend: Any) -> None:
    provider, _ = backend(KB_FILE, None, None, None)
    assert await provider.check_record_access_with_details("user-a", ORG_A, RECORD_ID) is None

    provider, _ = backend(None, DIRECT_ACCESS, None, None)
    assert await provider.check_record_access_with_details("user-a", ORG_A, RECORD_ID) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_grant_on_a_record_does_not_open_a_collection_the_caller_cannot_enter(
    backend: Callable[..., tuple[Any, Any]],
) -> None:
    provider, driver = backend(KB_FILE, DIRECT_ACCESS, KB_CONTEXT, None)
    assert await provider.check_record_access_with_details("user-a", ORG_A, RECORD_ID) is None

    with pytest.raises(HTTPException) as exc:
        await _delete(provider, AsyncMock())

    assert exc.value.status_code == 404
    assert driver.destructive == []


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "record",
    [DRIVE_FILE, GMAIL_MAIL, OUTLOOK_MAIL, LOCAL_FS_FILE, CONFLUENCE_PAGE, JIRA_TICKET, LEGACY_NO_ORIGIN, LEGACY_NEITHER],
    ids=["drive", "gmail", "outlook", "local-fs", "confluence", "jira", "legacy-no-origin", "legacy-neither"],
)
@pytest.mark.parametrize("role", ["OWNER", "WRITER", "READER"])
async def test_synced_record_is_refused_whatever_the_callers_role(backend: Any, record: dict, role: str) -> None:
    provider, driver = backend(record, [{"type": "DIRECT", "source": USER, "role": role}], None, None)
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await _delete(provider, kafka)

    assert exc.value.status_code == 403
    assert "source app" in exc.value.detail
    assert driver.destructive == []
    kafka.publish_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "record", [KB_FILE, KB_FOLDER, KB_LEGACY_NO_CONNECTOR_NAME], ids=["kb-file", "kb-folder", "kb-legacy"]
)
@pytest.mark.parametrize("kb_role", ["OWNER", "WRITER"])
async def test_kb_upload_is_deleted_for_a_writer(backend: Any, record: dict, kb_role: str) -> None:
    provider, driver = backend(record, KB_ACCESS, KB_CONTEXT, kb_role)
    kafka = AsyncMock()

    result = await _delete(provider, kafka)

    assert result["success"] is True
    assert driver.destructive, "nothing was deleted from the graph"
    assert driver.graph.record is None, "the record is still in the graph"
    kafka.publish_event.assert_awaited_once()
    topic, event = kafka.publish_event.await_args.args
    assert topic == "record-events"
    assert event["eventType"] == "deleteRecord"
    assert event["payload"]["recordId"] == RECORD_ID
    assert event["payload"]["virtualRecordId"] == "vr-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_kb_upload_delete_names_the_taxonomy_entities_it_linked_to(backend: Backend) -> None:
    """Read before the edges go: the fakes answer a deleted record with no links,
    so a read after the delete would publish none."""
    provider, driver = backend(KB_FILE, KB_ACCESS, KB_CONTEXT, "WRITER")
    driver.links = [
        (RECORD_ID, "topics", "t1"),
        (RECORD_ID, "categories", "c1"),
        (RECORD_ID, "subcategories2", "s2"),
        (RECORD_ID, "languages", "l1"),
        (RECORD_ID, "departments", "d1"),
    ]
    kafka = AsyncMock()

    await _delete(provider, kafka)

    _, event = kafka.publish_event.await_args.args
    assert event["payload"]["taxonomyRefs"] == [
        {"id": "t1", "type": "topic"},
        {"id": "c1", "type": "category"},
        {"id": "s2", "type": "subcategory"},
        {"id": "l1", "type": "language"},
        {"id": "d1", "type": "department"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_kb_upload_without_taxonomy_publishes_no_refs(backend: Backend) -> None:
    provider, _ = backend(KB_FILE, KB_ACCESS, KB_CONTEXT, "WRITER")
    kafka = AsyncMock()

    await _delete(provider, kafka)

    _, event = kafka.publish_event.await_args.args
    assert "taxonomyRefs" not in event["payload"]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_failed_link_read_still_deletes_and_publishes(backend: Backend) -> None:
    """The refs are a cleanup hint; without them the points stay as before."""
    provider, driver = backend(KB_FILE, KB_ACCESS, KB_CONTEXT, "WRITER")
    driver.links = [(RECORD_ID, "topics", "t1")]
    kafka = AsyncMock()

    with patch.object(provider, "get_record_taxonomy_links", AsyncMock(side_effect=RuntimeError("graph busy"))):
        result = await _delete(provider, kafka)

    assert result["success"] is True
    assert driver.destructive
    _, event = kafka.publish_event.await_args.args
    assert event["payload"]["recordId"] == RECORD_ID
    assert "taxonomyRefs" not in event["payload"]


@pytest.mark.asyncio
async def test_arango_kb_upload_delete_clears_every_edge_collection_of_the_graph() -> None:
    """Enrichment links a record to taxonomy nodes the fixed KB edge list never named."""
    provider, driver = _arango(KB_FILE, KB_ACCESS, KB_CONTEXT, "WRITER")

    await _delete(provider, AsyncMock())

    assert {ed["edge_collection"] for ed in EDGE_DEFINITIONS} <= driver.edge_collections_cleared


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "kb_role", ["READER", "COMMENTER", None, "reader", "writer", "ORGANIZER", "FILEORGANIZER", ""]
)
async def test_kb_upload_is_refused_without_a_write_role(backend: Any, kb_role: str | None) -> None:
    """ORGANIZER and FILEORGANIZER are retired: a stored grant that carries one reads as READER."""
    provider, driver = backend(KB_FILE, KB_ACCESS, KB_CONTEXT, kb_role)
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await _delete(provider, kafka)

    assert exc.value.status_code == 403
    assert driver.destructive == []
    assert driver.graph.record is not None
    kafka.publish_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("record", [ARTIFACT, CHAT_ATTACHMENT], ids=["artifact", "chat-attachment"])
async def test_upload_outside_a_kb_is_404_and_left_in_place(backend: Any, record: dict) -> None:
    """Artifacts and chat attachments pass the route rule (origin UPLOAD) and stop at the KB lookup."""
    provider, driver = backend(record, DIRECT_ACCESS, None, "OWNER")
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await _delete(provider, kafka)

    assert exc.value.status_code == 404
    assert "Knowledge base context not found" in exc.value.detail
    assert driver.destructive == []
    kafka.publish_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_kb_delete_invalidates_the_kb_records_cache(backend: Callable[..., tuple[Any, Any]]) -> None:
    provider, _ = backend(KB_FILE, KB_ACCESS, KB_CONTEXT, "OWNER")

    with patch.object(router_mod, "notify_kb_records_changed", new_callable=AsyncMock) as notify:
        await _delete(provider, AsyncMock())

    notify.assert_awaited_once_with("kb-1", ORG_A)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("record", [KB_FILE, DRIVE_FILE], ids=["kb", "drive"])
async def test_other_orgs_record_without_an_access_path_is_404(backend: Any, record: dict) -> None:
    provider, driver = backend({**record, "orgId": ORG_B}, None, KB_CONTEXT, "OWNER")
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await _delete(provider, kafka)

    assert exc.value.status_code == 404
    assert exc.value.detail == "You do not have access to this record"
    assert driver.destructive == []


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_other_orgs_kb_record_is_404_even_when_an_access_path_exists(backend: Any) -> None:
    """Org scoping must not rest on the access check alone: the provider re-checks orgId."""
    provider, driver = backend({**KB_FILE, "orgId": ORG_B}, KB_ACCESS, KB_CONTEXT, "OWNER")
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await _delete(provider, kafka)

    assert exc.value.status_code == 404
    assert driver.destructive == []
    kafka.publish_event.assert_not_awaited()

    refused = await provider.delete_record(RECORD_ID, "user-a", ORG_A)
    assert (refused["success"], refused["code"]) == (False, 404)
    assert driver.destructive == []


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_missing_record_and_foreign_record_are_indistinguishable(backend: Any) -> None:
    missing, _ = backend(None, None, None, None)
    foreign, _ = backend({**KB_FILE, "orgId": ORG_B}, None, None, None)

    outcomes = []
    for provider in (missing, foreign):
        with pytest.raises(HTTPException) as exc:
            await _delete(provider, AsyncMock())
        outcomes.append((exc.value.status_code, exc.value.detail))

    assert outcomes[0] == outcomes[1]
    assert outcomes[0][0] == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_kb_record_without_org_id_is_not_deletable(backend: Any) -> None:
    record = {k: v for k, v in KB_FILE.items() if k != "orgId"}
    provider, driver = backend(record, KB_ACCESS, KB_CONTEXT, "OWNER")

    with pytest.raises(HTTPException) as exc:
        await _delete(provider, AsyncMock())

    assert exc.value.status_code == 404
    assert driver.destructive == []

    refused = await provider.delete_record(RECORD_ID, "user-a", ORG_A)
    assert (refused["success"], refused["code"]) == (False, 404)
    assert driver.destructive == []


def _typed(record: dict) -> MagicMock:
    typed = MagicMock()
    typed.id = RECORD_ID
    typed.org_id = record.get("orgId")
    return typed


@pytest.mark.asyncio
async def test_neo4j_sync_delete_by_external_id_still_removes_a_synced_record() -> None:
    provider, driver = _neo4j(OUTLOOK_MAIL, None, None, None)
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(OUTLOOK_MAIL))

    await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a")

    assert any("DETACH DELETE" in q for q in driver.destructive)


def _attachment(connector_name: str = "OUTLOOK", **fields: str | None) -> dict:
    return _record(origin="CONNECTOR", connectorName=connector_name, connectorId="conn-1", **fields)


def _deleted_keys(driver: _Neo4jDriver) -> set[str]:
    return driver.deleted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mail", [OUTLOOK_MAIL, OUTLOOK_PERSONAL_MAIL, GMAIL_MAIL], ids=["outlook", "outlook-personal", "gmail"]
)
async def test_neo4j_mail_delete_removes_its_attachments_with_their_cleanup(mail: dict) -> None:
    provider, driver = _neo4j(mail, None, None, None)
    connector = mail["connectorName"]
    driver.attachments = {
        "att-1": _attachment(
            connector, recordName="tickets.pdf", virtualRecordId="vr-att-1", summaryDocumentId="sum-att-1"
        ),
        "att-2": _attachment(connector, recordName="logo.png", virtualRecordId=None),
    }
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(mail))

    result = await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a")

    assert result["success"] is True
    assert _deleted_keys(driver) == {RECORD_ID, "att-1", "att-2"}
    assert result["attachments_deleted"] == 2
    payloads = result["eventData"]["payloads"]
    assert [p["virtualRecordId"] for p in payloads] == ["vr-1", "vr-att-1"]
    assert payloads[1]["recordId"] == "att-1"
    assert payloads[1]["summaryDocumentId"] == "sum-att-1"
    assert payloads[1]["connectorName"] == connector


@pytest.mark.asyncio
async def test_neo4j_mail_delete_leaves_another_mails_attachment() -> None:
    provider, driver = _neo4j(OUTLOOK_MAIL, None, None, None)
    driver.attachments = {
        "att-1": _attachment(virtualRecordId="vr-att-1"),
        "att-sibling": _attachment(virtualRecordId="vr-att-sibling"),
    }
    driver.attachment_parents = {"att-sibling": "other-mail"}
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(OUTLOOK_MAIL))

    result = await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a")

    assert _deleted_keys(driver) == {RECORD_ID, "att-1"}
    assert [p["virtualRecordId"] for p in result["eventData"]["payloads"]] == ["vr-1", "vr-att-1"]


@pytest.mark.asyncio
async def test_neo4j_mail_delete_leaves_an_attachment_from_another_org() -> None:
    provider, driver = _neo4j(OUTLOOK_MAIL, None, None, None)
    driver.attachments = {"att-b": _attachment(orgId=ORG_B, virtualRecordId="vr-att-b")}
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(OUTLOOK_MAIL))

    result = await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a")

    assert _deleted_keys(driver) == {RECORD_ID}
    assert [p["virtualRecordId"] for p in result["eventData"]["payloads"]] == ["vr-1"]


@pytest.mark.asyncio
async def test_neo4j_mail_delete_deletes_nothing_when_an_attachment_cannot_be_read() -> None:
    provider, driver = _neo4j(OUTLOOK_MAIL, None, None, None)
    driver.attachments = {"att-1": _attachment(virtualRecordId="vr-att-1")}
    driver.fail_reading = "att-1"
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(OUTLOOK_MAIL))

    with pytest.raises(Exception, match="Deletion failed"):
        await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a")

    assert driver.destructive == []


def _two_attachments_the_second_failing(driver: _Neo4jDriver) -> None:
    driver.attachments = {
        "att-1": _attachment(virtualRecordId="vr-att-1"),
        "att-2": _attachment(virtualRecordId="vr-att-2"),
    }
    driver.fail_deleting = "att-2"


@pytest.mark.asyncio
async def test_neo4j_mail_delete_that_fails_part_way_deletes_nothing_and_raises() -> None:
    provider, driver = _neo4j(OUTLOOK_MAIL, None, None, None)
    _two_attachments_the_second_failing(driver)
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(OUTLOOK_MAIL))

    with pytest.raises(Exception, match="Deletion failed"):
        await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a", transaction="txn-1")

    assert driver.deleted == set()


@pytest.mark.asyncio
async def test_neo4j_mail_delete_without_a_transaction_that_fails_part_way_deletes_nothing() -> None:
    provider, driver = _neo4j(OUTLOOK_MAIL, None, None, None)
    _two_attachments_the_second_failing(driver)

    result = await provider.delete_record(RECORD_ID, "user-a", ORG_A)

    assert result["success"] is False
    assert driver.deleted == set()


@pytest.mark.asyncio
async def test_connector_mail_delete_that_fails_part_way_rolls_back_and_publishes_nothing() -> None:
    provider, driver = _neo4j(OUTLOOK_MAIL, None, None, None)
    _two_attachments_the_second_failing(driver)
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(OUTLOOK_MAIL))
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value={})  # platform settings never saved: soft delete off
    processor = DataSourceEntitiesProcessor(MagicMock(), GraphDataStore(MagicMock(), provider), config_service)
    processor.messaging_producer = AsyncMock()

    with pytest.raises(Exception, match="Deletion failed"):
        await processor.delete_record_by_external_id("conn-1", "ext-1", "user-a")

    # The lookup's transaction and the look for what is in the trash commit; the delete's is the one that aborts.
    assert driver.transactions == [
        ("begin", "txn-1"), ("commit", "txn-1"), ("begin", "txn-1"), ("commit", "txn-1"), ("begin", "txn-1"), ("abort", "txn-1"),
    ]
    assert driver.deleted == set()
    processor.messaging_producer.send_message.assert_not_awaited()
    processor.messaging_producer.send_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_neo4j_kb_delete_refused_for_a_reader_leaves_attachments_in_place() -> None:
    provider, driver = _neo4j(KB_FILE, None, KB_CONTEXT, "READER")
    driver.attachments = {"att-1": _attachment(virtualRecordId="vr-att-1")}

    result = await provider.delete_record(RECORD_ID, "user-a", ORG_A)

    assert result["code"] == 403
    assert driver.destructive == []
    assert not any("ATTACHMENT" in q for q, _ in driver.statements)


@pytest.mark.asyncio
async def test_arango_sync_delete_by_external_id_reaches_the_outlook_branch() -> None:
    provider, _ = _arango(OUTLOOK_MAIL, None, None, None)
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(OUTLOOK_MAIL))
    provider.delete_outlook_record = AsyncMock(return_value={"success": True})

    await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a")

    provider.delete_outlook_record.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mail", [OUTLOOK_MAIL, OUTLOOK_PERSONAL_MAIL], ids=["outlook", "outlook-personal"])
async def test_arango_sync_delete_by_external_id_removes_the_mailbox_owners_mail(mail: dict) -> None:
    provider, driver = _arango(mail, None, None, None)
    driver.record_role = "OWNER"
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(mail))

    result = await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a")

    assert result["success"] is True
    assert result["connector"] == mail["connectorName"]
    assert result["eventData"]["payload"]["connectorName"] == mail["connectorName"]
    assert result["eventData"]["payload"]["virtualRecordId"] == "vr-1"
    assert driver.destructive


@pytest.mark.asyncio
async def test_arango_sync_delete_of_an_outlook_personal_mail_still_needs_the_mailbox_owner() -> None:
    provider, driver = _arango(OUTLOOK_PERSONAL_MAIL, None, None, None)
    driver.record_role = "READER"
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(OUTLOOK_PERSONAL_MAIL))

    with pytest.raises(Exception, match="Only mailbox owner can delete emails"):
        await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a")

    assert driver.destructive == []


@pytest.mark.asyncio
async def test_arango_sync_delete_of_a_record_without_org_raises_instead_of_passing_silently() -> None:
    record = {k: v for k, v in OUTLOOK_MAIL.items() if k != "orgId"}
    provider, _ = _arango(record, None, None, None)
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(record))
    provider.delete_outlook_record = AsyncMock(return_value={"success": True})

    with pytest.raises(Exception, match="Record not found"):
        await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a")

    provider.delete_outlook_record.assert_not_awaited()


@pytest.mark.parametrize("provider_cls", [Neo4jProvider, ArangoHTTPProvider])
def test_delete_record_takes_org_id_before_transaction(provider_cls: type) -> None:
    params = inspect.signature(provider_cls.delete_record).parameters.values()
    # The soft-delete options are keyword-only, so they cannot shift these.
    assert [p.name for p in params if p.kind is not inspect.Parameter.KEYWORD_ONLY] == [
        "self", "record_id", "user_id", "org_id", "transaction",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("soft_delete", [False, True], ids=["trash-off", "trash-on"])
async def test_arango_sync_delete_of_an_outlook_personal_mail_reaches_the_outlook_branch(soft_delete: bool) -> None:
    mail = {**OUTLOOK_MAIL, "connectorName": "OUTLOOK PERSONAL"}
    provider, _ = _arango(mail, None, None, None)
    provider.get_record_by_external_id = AsyncMock(return_value=_typed(mail))
    provider.delete_outlook_record = AsyncMock(return_value={"success": True})

    await provider.delete_record_by_external_id("conn-1", "ext-1", "user-a", soft_delete=soft_delete)

    provider.delete_outlook_record.assert_awaited_once()
