"""Shared fixtures for the CodeGraph toolset tests.

A tiny in-memory graph: two blocks in two files, one CALLS edge between them,
one CONTAINS edge from a class group to a method.

A second, two-directory corner (`web/ui`, `web/api`) exists for the grouping
tests, which need buckets that differ -- an edge whose ends land in the same
bucket is a self-loop and is dropped.
"""
import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.interface.graph_db_provider import CodeFileInfo

BLOCKS = CollectionNames.BLOCKS.value
CODE_FILES = CollectionNames.CODE_FILES.value
RECORDS = CollectionNames.RECORDS.value
RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value
ORG = "org-1"
USER = "user-1"
CONN = "conn-1"
COMMIT = "0123456789abcdef0123456789abcdef01234567"  # every fake file synced at one commit


def _block(key, record_id, file_path, symbol_id, name, kind="function") -> dict:
    return {
        "_key": key,
        "id": key,
        "orgId": ORG,
        "connectorId": CONN,
        "recordId": record_id,
        "recordGroupId": "repo-1",
        "filePath": file_path,
        "symbolId": symbol_id,
        "qualifiedName": f"{kind}:{name}",
        "name": name,
        "nameFolded": name.lower(),
        "kind": kind,
        "startLine": 1,
        "endLine": 5,
        "isBlockGroup": False,
    }


class FakeGraphProvider:
    """Implements only what the CodeGraph ops call."""

    def __init__(self, *, allow_user=USER, deny_records=(), file_roles=None, commits=None) -> None:
        self.app_types = {CONN: "Local Repository", "conn-jira": "Jira"}
        self.allow_user = allow_user
        self.deny_records = set(deny_records)
        # `fileRole` per record, as `codeFiles` stores it; absent means source.
        self.file_roles: dict[str, str] = dict(file_roles or {})
        # `commitSha` per record, as the git connectors store it; None is a file with
        # no commit (uploaded to a knowledge base).
        self.commits: dict[str, str | None] = dict(commits or {})
        self.blocks = {
            "k_caller": _block("k_caller", "rec-a", "src/a.py", "src_a_caller", "caller"),
            "k_target": _block("k_target", "rec-b", "src/b.py", "src_b_target", "target"),
            "k_class": _block("k_class", "rec-b", "src/b.py", "src_b_thing", "Thing", "class"),
            "k_method": _block("k_method", "rec-b", "src/b.py", "src_b_thing_run", "run", "method"),
            "k_panel": _block("k_panel", "rec-c", "web/ui/panel.ts", "web_ui_panel_render",
                              "renderPanel"),
            # Named to collide with `k_method` so free-text ranking has to choose.
            "k_panel_imports": _block("k_panel_imports", "rec-c", "web/ui/panel.ts",
                                      "web_ui_panel_imports", "run", "imports"),
            "k_client": _block("k_client", "rec-d", "web/api/client.ts", "web_api_client_fetch",
                               "fetchTarget"),
        }
        self.blocks["k_class"]["isBlockGroup"] = True
        # A path belongs to the file, so the graph keeps it on `codeFiles` --
        # one row per record -- not on each of that file's ~30 blocks.
        self.code_files: dict[str, str] = {}
        for doc in self.blocks.values():
            path = doc.pop("filePath", None)
            if path:
                self.code_files.setdefault(doc["recordId"], path)
        self.edges = [
            {"_from": f"{BLOCKS}/k_caller", "_to": f"{BLOCKS}/k_target", "relationshipType": "CALLS"},
            {"_from": f"{BLOCKS}/k_class", "_to": f"{BLOCKS}/k_method", "relationshipType": "CONTAINS"},
            {"_from": f"{BLOCKS}/k_target", "_to": f"{BLOCKS}/k_class", "relationshipType": "INHERITS"},
            # The imports block owns the edge, and it points at a whole record.
            {"_from": f"{BLOCKS}/k_panel_imports", "_to": f"{RECORDS}/rec-d",
             "relationshipType": "IMPORTS_FROM"},
            {"_from": f"{BLOCKS}/k_panel", "_to": f"{BLOCKS}/k_client",
             "relationshipType": "CALLS"},
        ]
        # The owning `records` rows carry the connector; `codeFiles` does not,
        # so the listing re-applies repo scope and access from here.
        self.records = {
            rid: {"_key": rid, "orgId": ORG, "connectorId": CONN, "virtualRecordId": f"v-{rid[-1]}",
                  "recordGroupId": "repo-1"}
            for rid in ("rec-a", "rec-b", "rec-c", "rec-d")
        }
        self.record_groups = {"repo-1": {"_key": "repo-1", "orgId": ORG, "connectorId": CONN,
                                         "groupName": "acme/shop"}}

    def add_text_file(self, record_id: str, path: str, *, virtual_record_id: str | None = None) -> None:
        """A file the connector indexed as text: a record named by its path and no `codeFiles` node."""
        self.records[record_id] = {
            "_key": record_id, "orgId": ORG, "connectorId": CONN, "virtualRecordId": virtual_record_id or f"v-{record_id}",
            "recordGroupId": "repo-1", "externalRecordId": path, "recordType": "FILE",
            "connectorName": "LOCAL REPOSITORY", "indexingStatus": "COMPLETED",
        }

    async def get_record_by_external_id(self, connector_id, external_id, transaction=None, visibility=None, *, raise_on_error=False) -> object | None:
        """As the providers do it: the connector's live record with this external id, or None."""
        from types import SimpleNamespace

        for doc in self.records.values():
            if doc.get("connectorId") == connector_id and doc.get("externalRecordId") == external_id:
                return SimpleNamespace(id=doc["_key"], org_id=doc["orgId"], record_type=SimpleNamespace(value=doc["recordType"]))
        return None

    def commit_of(self, record_id: str) -> str | None:
        return self.commits.get(record_id, COMMIT)

    def _code_file_docs(self) -> list[dict]:
        return [
            {"_key": record_id, "id": record_id, "orgId": ORG, "filePath": path,
             "commitSha": self.commit_of(record_id),
             **({"fileRole": self.file_roles[record_id]} if record_id in self.file_roles else {})}
            for record_id, path in self.code_files.items()
        ]

    async def get_sync_point(self, key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        return None     # no scope marker: a path is looked up across the org

    async def get_nodes_by_filters(self, collection, filters, return_fields=None, transaction=None, raise_on_error=False) -> list[dict]:
        if collection == CODE_FILES:
            return [d for d in self._code_file_docs()
                    if all(d.get(k) == v for k, v in filters.items())]
        if collection == RECORDS:
            return [d for d in self.records.values() if all(d.get(k) == v for k, v in filters.items())]
        if collection != BLOCKS:
            return []
        return [d for d in self.blocks.values()
                if all(d.get(k) == v for k, v in filters.items())]

    async def get_file_paths_for_records(self, org_id, record_ids, transaction=None, raise_on_error=False) -> dict:
        wanted = set(record_ids)
        return {
            r: CodeFileInfo(file_path=p, referenced_names=(), commit_sha=self.commit_of(r))
            for r, p in self.code_files.items() if r in wanted
        }

    async def get_nodes_by_field_in(self, collection, field_name, field_values,
                                    return_fields=None, transaction=None, raise_on_error=False) -> list[dict]:
        wanted = set(field_values)
        if collection == RECORDS:
            docs = self.records.values()
        elif collection == CODE_FILES:
            docs = self._code_file_docs()
        elif collection == RECORD_GROUPS:
            # Each group is a code repo unless it says otherwise, as a git connector's code group is.
            docs = [{"externalGroupId": f"{d['_key']}-code-repository", **d} for d in self.record_groups.values()]
        else:
            docs = self.blocks.values()
        return [d for d in docs if d.get(field_name) in wanted]

    async def get_user_connector_instances(self, collection, user_id, org_id, team_scope, personal_scope,
                                           *, raise_on_error=False) -> list[dict]:
        """The caller's code connector, so a `repo` name resolves through the repo access check."""
        return [{"_key": CONN, "name": "Local Repository", "type": "LOCAL REPOSITORY"}] if user_id == self.allow_user else []

    async def sample_record_ids_in_group(self, record_group_id, connector_id, org_id, record_type, limit) -> list[str]:
        return [rid for rid, r in self.records.items() if r.get("recordGroupId") == record_group_id][:limit]

    async def has_nodes_by_filters(self, collection, filters=None, in_filters=None, transaction=None) -> bool:
        docs = self.records.values() if collection == RECORDS else self.blocks.values()
        return any(all(d.get(k) == v for k, v in (filters or {}).items())
                   and all(d.get(k) in vs for k, vs in (in_filters or {}).items()) for d in docs)

    async def get_document(self, document_key, collection, raise_on_error=False) -> dict | None:
        if collection == "apps":            # the record's app, whose type the link rule reads
            return {"_key": document_key, "type": self.app_types[document_key]} if document_key in self.app_types else None
        return self.records.get(document_key)

    async def get_documents_paginated(self, collection, skip=0, limit=50, filters=None,
                                      sort_field=None, transaction=None, *,
                                      raise_on_error=False, after_key=None,
                                      return_fields=None) -> list[dict]:
        if collection not in (BLOCKS, RECORDS):
            return []
        source = self.blocks if collection == BLOCKS else self.records
        rows = sorted((d for d in source.values()
                       if all(d.get(k) == v for k, v in (filters or {}).items())
                       and (after_key is None or d["_key"] > after_key)),
                      key=lambda d: d["_key"])
        return rows[skip:skip + limit]

    async def find_blocks_by_external_ref_prefix(self, org_id, connector_id, prefixes, limit,
                                                 record_group_ids=None, transaction=None, *,
                                                 raise_on_error=False, after_key=None) -> list[dict]:
        """As the providers do it: the connector's blocks (in *record_group_ids*, if given) with a ref
        starting with any prefix, by _key."""
        self.external_groups = [*getattr(self, "external_groups", []), record_group_ids]
        return sorted((d for d in self.blocks.values()
                       if d.get("orgId") == org_id and d.get("connectorId") == connector_id
                       and (record_group_ids is None or d.get("recordGroupId") in record_group_ids)
                       and (after_key is None or d["_key"] > after_key)
                       and any(r.startswith(p) for r in d.get("externalRefs") or () for p in prefixes)),
                      key=lambda d: d["_key"])[:limit]

    async def find_uncalled_blocks(self, org_id, connector_id, record_ids, kinds, relations, limit,
                                   after_key=None, uncounted_caller_records=None, transaction=None, *,
                                   raise_on_error=False) -> tuple[list[dict], str | None]:
        """As the providers do it: blocks of *kinds* in *record_ids* with no inbound edge of *relations* from a
        node outside *uncounted_caller_records*."""
        uncounted = set(uncounted_caller_records or ())

        def record_of(node: str) -> str:
            collection, _, key = node.partition("/")
            return self.blocks[key]["recordId"] if collection == BLOCKS and key in self.blocks else key

        targets = {e["_to"] for e in self.edges
                   if e.get("relationshipType") in relations and record_of(e["_from"]) not in uncounted}
        wanted = set(record_ids)
        rows = sorted((d for d in self.blocks.values()
                       if d.get("orgId") == org_id and d.get("connectorId") == connector_id
                       and d.get("kind") in kinds and d.get("recordId") in wanted
                       and (after_key is None or d["_key"] > after_key)
                       and f"{BLOCKS}/{d['_key']}" not in targets), key=lambda d: d["_key"])[:limit]
        return rows, (rows[-1]["_key"] if len(rows) == limit else None)

    async def search_nodes_by_field_terms(
        self, collection, field_name, terms, filters=None, limit=400,
        transaction=None, raise_on_error=False
    ) -> list[dict]:
        """Substring matching, like the provider's non-full-text fallback.

        On the base fake because both `query.py` and `get_neighbour`'s name-only
        anchor resolve symbols through it.
        """
        return [
            doc for doc in self.blocks.values()
            if doc.get(field_name)
            and any(term.lower() in doc[field_name].lower() for term in terms)
            and all(doc.get(key) == value for key, value in (filters or {}).items())
        ][:limit]

    async def filter_accessible_record_ids(self, record_ids, user_id, org_id, *,
                                           transaction=None) -> set[str]:
        if user_id != self.allow_user:
            return set()
        return {r for r in record_ids if r in self.records and r not in self.deny_records}

    async def check_record_access_with_details(self, user_id, org_id, record_id) -> dict | None:
        if user_id != self.allow_user or record_id in self.deny_records:
            return None
        return {"record": {"_key": record_id}}

    async def get_neighbors_by_relationship_types(self, node_key, node_collection,
                                                  relationship_types, direction,
                                                  limit=25, transaction=None) -> list[dict]:
        anchor = f"{node_collection}/{node_key}"
        anchor_f, other_f = ("_from", "_to") if direction == "outbound" else ("_to", "_from")
        out = []
        for edge in self.edges:
            if edge.get(anchor_f) != anchor:
                continue
            if edge.get("relationshipType") not in relationship_types:
                continue
            collection, _, key = edge[other_f].partition("/")
            out.append({"collection": collection, "key": key,
                        "relationshipType": edge["relationshipType"]})
        return out[:limit]

    async def get_neighbors_for_nodes_by_relationship_types(self, node_keys, node_collection,
                                                            relationship_types, direction,
                                                            limit=5000, transaction=None, raise_on_error=False, after=None) -> list[dict]:
        anchors = {f"{node_collection}/{k}" for k in node_keys}
        out = []
        for n, edge in enumerate(self.edges):
            if edge.get("relationshipType") not in relationship_types:
                continue
            for anchor_f, other_f, label in (("_from", "_to", "outbound"),
                                             ("_to", "_from", "inbound")):
                if direction not in (label, "any"):
                    continue
                if edge.get(anchor_f) not in anchors:
                    continue
                collection, _, key = edge[other_f].partition("/")
                _, _, anchor_key = edge[anchor_f].partition("/")
                out.append({"anchorKey": anchor_key, "collection": collection, "key": key,
                            "direction": label, "relationshipType": edge["relationshipType"],
                            "_edge": n, **({"binding": edge["binding"]} if edge.get("binding") else {})})
        if after is None:
            for row in out:
                row.pop("_edge")
            return out[:limit]
        # The real stores' paging contract: ascending cursor, strictly after `after`.
        for row in out:
            # The edge's own number ends the key, as the stores' edge keys do, so parallel edges never tie.
            row["cursor"] = "\x01".join((row["anchorKey"], row["direction"], row["collection"], row["key"],
                                         row["relationshipType"], f"{row.pop('_edge'):08d}"))
        return sorted((r for r in out if r["cursor"] > after), key=lambda r: r["cursor"])[:limit]


class FakeBlobStore:
    def __init__(self, records=None) -> None:
        self.records = records if records is not None else {
            "v-b": {
                "block_containers": {
                    "blocks": [{
                        "index": 0,
                        "code_metadata": {"symbol_id": "src_b_target"},
                        "data": {"text": "def target():\n    return 1\n", "subtokens": "target"},
                    }],
                    "block_groups": [],
                }
            }
        }

    async def get_record_from_storage(self, virtual_record_id, org_id, lookup_result=None) -> dict | None:
        return self.records.get(virtual_record_id)


@pytest.fixture
def graph() -> FakeGraphProvider:
    return FakeGraphProvider()


@pytest.fixture
def blob() -> FakeBlobStore:
    return FakeBlobStore()


class QueryGraphProvider(FakeGraphProvider):
    """Adds the query operations used by `query.py`."""

    async def get_accessible_virtual_record_ids(self, user_id, org_id, filters=None,
                                                time_range=None, raise_on_error=False) -> dict[str, str]:
        if user_id != self.allow_user:
            return {}
        return {f"v-{r}": r for r in self.records if r not in self.deny_records}

    def _rollup(self, prefix, relations, direction, limit) -> list[dict]:
        """What the DB-side rollup returns: one row per file edge, keyed by the
        record at each end so the caller can drop what it may not read and
        resolve the paths in one batch."""
        by_id = {f"{BLOCKS}/{k}": d for k, d in self.blocks.items()}
        rows = []
        for edge in self.edges:
            if edge["relationshipType"] not in relations:
                continue
            for anchor_f, other_f, label in (("_from", "_to", "outbound"),
                                             ("_to", "_from", "inbound")):
                if direction not in (label, "any"):
                    continue
                block = by_id.get(edge[anchor_f])
                if not block:
                    continue
                src_path = self.code_files.get(block["recordId"]) or ""
                if not src_path.startswith(prefix):
                    continue
                other = edge[other_f]
                target = by_id.get(other)
                collection, _, key = other.partition("/")
                rows.append({
                    "srcRecord": block["recordId"],
                    "rel": edge["relationshipType"], "dir": label,
                    "dstRecord": target["recordId"] if target else key,
                    "n": 1,
                })
        return rows[:limit]

    async def get_nodes_by_field_prefix(
        self, collection, field_name, prefix, filters=None, limit=400,
        transaction=None, raise_on_error=False, return_fields=None
    ) -> list[dict]:
        docs = self._code_file_docs() if collection == CODE_FILES else self.blocks.values()
        return [
            doc for doc in docs
            if (doc.get(field_name) or "").startswith(prefix)
            and all(doc.get(key) == value for key, value in (filters or {}).items())
        ][:limit]

    async def get_edge_rollup_by_file_prefix(
        self, org_id, file_path_prefix, relationship_types, direction,
        connector_id, limit=100000, transaction=None,
    ) -> list[dict]:
        return self._rollup(
            file_path_prefix, relationship_types, direction, limit
        )


@pytest.fixture
def query_graph() -> QueryGraphProvider:
    return QueryGraphProvider()
