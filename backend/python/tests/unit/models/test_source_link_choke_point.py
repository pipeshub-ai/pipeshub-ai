"""One choke point for a record's stored source link.

A stored ``webUrl`` can spell the folders above a file (OneDrive, SharePoint, Dropbox, GitLab) or be a link the record
hides (``hideWeburl``). Reader-facing code gives a reader the link only through the link rule in
``app.models.entities`` (``answered_link`` / ``shown_web_url``). This test parses every module under ``app/`` (no text
filter) and finds every way to read the field (``link_reads``): any string naming it in any spelling outside a dict
literal's keys and a store target, an attribute of that name, a key built to spell it, a whole copy of a stored record
document, and a rebinding of a rule name. Each read outside a rule call must be pinned below, expression by expression,
with the reason it is not a reader path. A new reader path is fixed by routing it through the rule, not by pinning it.
Folders passed over are named (``NOT_READER_DIRS``), and so are the paid packages (``scripts/edition_guard.py``).
"""
from __future__ import annotations

import ast
import functools
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

APP = Path(__file__).resolve().parents[3] / "app"
APP_PREFIX = "backend/python/app/"
LINK_NAMES = frozenset({"weburl", "webUrl"})
RULE_CALLS = frozenset({"answered_link", "shown_web_url"})

WRITES = "sync code that writes the stored link, or the store that persists it; no reader sees it here"
LIVE = "a live answer of the vendor's API under the reader's own sign-in, not a stored link"
CARRIES = "copies the stored link into an internal record map or model; every edge that shows it applies the rule"
VIEWER = "fills the viewer's own address into a shared mailbox link before the rule runs"
SHAPED = "reads a link the rule already answered (a listing row's or a search hit's own webUrl)"
STORED = "asks only whether a link is stored; the link given is the rule's"
PROJECTION = "names the field in a store read or a field list; the row it fills is answered through the rule"
LOOKUP = "the lookup kind for a link the user gave: matched against stored links, never shown"
NOT_RECORD = "a whole copy of a document that is not a record and holds no stored source link"
PIPELINE = "indexing and event handling: no reader sees it"

#: Folders that are not reader code, by prefix under ``app/``.
NOT_READER_DIRS: dict[str, str] = {
    "models/entities.py": "the link rule itself",
    "connectors/sources/": WRITES,
    "connectors/core/base/data_processor/": WRITES,
    "services/graph_db/": WRITES,
    "schema/": "the stored schema",
    "sources/external/": LIVE,
    "agents/actions/microsoft/": LIVE,
}
#: Reader-facing folders inside a folder above.
READER_DIRS = ("connectors/sources/localKB/",)

#: ``(path under app/, function)`` -> (why it is not a reader path, every read expression there). A pin is exact: a new
#: read in a listed function fails, and so does a pinned read that is gone.
ALLOWED: dict[tuple[str, str], tuple[str, tuple[str, ...]]] = {
    ('connectors/core/sync/version_time_runner.py', '_owed_demand'): (
        PIPELINE,
        ("{**doc, '_key': key}",),
    ),
    ('modules/record_rows/engine.py', '<module>'): (
        PROJECTION,
        ("'webUrl'", "'webUrl'", "'webUrl'"),
    ),
    ('modules/record_rows/engine.py', '_row'): (
        PROJECTION,
        ("'webUrl'",),
    ),
    ('modules/record_rows/engine.py', '_compute_rows'): (
        PROJECTION,
        ("'webUrl'", "'webUrl'"),
    ),
    ('utils/citations.py', '_cite_linked_sources'): (
        SHAPED,
        ("c['metadata'].get('webUrl')",),
    ),
    ('utils/citations.py', '_source_words'): (
        SHAPED,
        ("metadata.get('webUrl')",),
    ),
    ('agents/actions/code_graph/history.py', '_tickets'): (
        PROJECTION,
        ("'webUrl'",),
    ),
    ('agents/actions/code_graph/history.py', 'history_impl'): (
        PROJECTION,
        ("'webUrl'",),
    ),
    ('agents/actions/knowledge_graph/identifiers.py', 'RefKind'): (
        LOOKUP,
        ("'web_url'",),
    ),
    ('agents/actions/knowledge_graph/identifiers.py', 'resolve_canonical_ref'): (
        LOOKUP,
        ('RefKind.WEB_URL', 'RefKind.WEB_URL', 'RefKind.WEB_URL'),
    ),
    ('agents/actions/knowledge_graph/listing_citations.py', 'cite_listed_records'): (
        VIEWER,
        ("doc.get('webUrl')",),
    ),
    ('agents/agent_loop/respond.py', '_number_each_part'): (
        SHAPED,
        ("(c.get('metadata') or {}).get('webUrl')", "(citation.get('metadata') or {}).get('webUrl')"),
    ),
    ('agents/actions/knowledge_graph/navigator.py', 'GraphNavigator._enrich_rows_from_typed_records'): (
        STORED,
        ("getattr(record, 'weburl', None)", 'row.web_url'),
    ),
    ('agents/actions/knowledge_graph/navigator.py', '_node_item_to_row'): (
        SHAPED,
        ("getattr(item, 'webUrl', None)",),
    ),
    ('agents/actions/knowledge_graph/ops/listing.py', '_render_flat_text'): (
        SHAPED,
        ("hasattr(item, 'webUrl')", 'item.webUrl', 'item.webUrl'),
    ),
    ('agents/actions/knowledge_graph/resolver.py', '<module>'): (
        LOOKUP,
        ("'weburl'", "'weburl'", 'RefKind.WEB_URL'),
    ),
    ('agents/actions/knowledge_graph/resolver.py', 'RecordResolver._execute_strategy'): (
        LOOKUP,
        ("'weburl'", 'RefKind.WEB_URL'),
    ),
    ('agents/actions/knowledge_graph/resolver.py', 'RecordResolver._fetch_candidates'): (
        LOOKUP,
        ('RefKind.WEB_URL', 'RefKind.WEB_URL'),
    ),
    ('agents/actions/knowledge_graph/resolver.py', 'RecordResolver._gated'): (
        SHAPED,
        ('match.web_url',),
    ),
    ('agents/actions/knowledge_graph/resolver.py', '_stored_address'): (
        LOOKUP,
        ("record.get('webUrl')", 'record.weburl'),
    ),
    ('agents/actions/knowledge_graph/views.py', '_render_match'): (
        SHAPED,
        ('m.web_url', 'm.web_url'),
    ),
    ('agents/actions/knowledge_graph/views.py', '_row_parts'): (
        SHAPED,
        ('row.web_url', 'row.web_url'),
    ),
    ('agents/actions/knowledge_graph/views.py', '_render_navigation'): (
        SHAPED,
        ('view.web_url', 'view.web_url'),
    ),
    ('agents/actions/salesforce/salesforce.py', 'Salesforce._inject_web_url'): (
        LIVE,
        ("'weburl_'", "obj[f'weburl_{str(key).lower()}']"),
    ),
    ('agents/actions/util/result_view.py', '<module>'): (
        LIVE,
        ("'weburl'",),
    ),
    ('agents/agent_loop/retrieval_ledger.py', '_RecordDelta.to_payload'): (
        SHAPED,
        ('self.web_url',),
    ),
    ('agents/agent_loop/skills/graph_store.py', 'GraphSkillStore._with_generation'): (
        NOT_RECORD,
        ("{**current_doc, 'generation': generation}",),
    ),
    ('api/record_parents.py', '_own_page'): (
        "replaces a held link with the record's page",
        ("holder.get('webUrl')",),
    ),
    ('api/routes/ai_models_registry.py', 'preview_identity_forwarding'): (
        NOT_RECORD,
        ("{'userId': body.userId, **target}",),
    ),
    ('api/routes/chatbot.py', 'check_viewer_record_access'): (
        'matches a link the user sent in; none goes out',
        ("row.get('webUrl')",),
    ),
    ('api/routes/search.py', '_retrieve_chunks'): (
        SHAPED,
        ("doc.get('webUrl')", "md.get('webUrl')", "md.get('webUrl')"),
    ),
    ('connectors/api/router.py', '<module>'): (
        PROJECTION,
        ("'webUrl'", "'webUrl'"),
    ),
    ('connectors/core/registry/connector_registry.py', 'ConnectorRegistry.update_connector_instance'): (
        NOT_RECORD,
        ("{**existing_document, **updates, 'updatedAtTimestamp': get_epoch_timestamp_in_ms()}",),
    ),
    ('connectors/core/work_periods.py', 'WorkPeriod.fingerprint'): (
        WRITES,
        ('self.weburl',),
    ),
    ('connectors/core/work_periods.py', '_record'): (
        WRITES,
        ('period.weburl',),
    ),
    ('connectors/core/work_periods.py', 'stream_work_period'): (
        WRITES,
        ('typed.weburl',),
    ),
    ('connectors/sources/localKB/handlers/kb_service.py', 'KnowledgeBaseService.create_folder_in_kb'): (
        "a collection folder's own link to the user who made it; collections keep their links",
        ('folder_record.weburl',),
    ),
    ('connectors/sources/localKB/handlers/kb_service.py', 'KnowledgeBaseService.create_nested_folder'): (
        "a collection folder's own link to the user who made it; collections keep their links",
        ('folder_record.weburl',),
    ),
    ('connectors/sources/localKB/handlers/kh_search.py', 'search_page'): (
        NOT_RECORD,
        ("{**access, 'by_connector': grants_read}",),
    ),
    ('connectors/sources/localKB/handlers/knowledge_hub_service.py', 'KnowledgeHubService._rows_to_items'): (
        SHAPED,
        ('item.webUrl', 'item.webUrl'),
    ),
    ('connectors/sources/localKB/handlers/knowledge_hub_service.py', 'KnowledgeHubService.apply_named_fields'): (
        SHAPED,
        ('item.webUrl', 'item.webUrl'),
    ),
    ('connectors/sources/localKB/handlers/knowledge_hub_service.py', 'KnowledgeHubService._shown_web_url'): (
        "an App row: kept only when it is the app's own page, built from the row's id; no source stores it",
        ("doc.get('webUrl')",),
    ),
    ('connectors/sources/localKB/handlers/knowledge_hub_service.py', 'KnowledgeHubService.named_node_items'): (
        CARRIES + ' (the row goes through _doc_to_node_item)',
        ("doc.get('webUrl')", 'item.webUrl', 'item.webUrl'),
    ),
    ('events/events.py', 'EventProcessor._dispatch_event'): (
        PIPELINE,
        ('dict(record)',),
    ),
    ('harness/engines/child_result.py', 'with_published_files'): (
        NOT_RECORD,
        ("{**document, 'files': cast('JsonValue', files)}",),
    ),
    ('harness/journal_node/live_layer.py', '_without_retired_keys'): (
        NOT_RECORD,
        ("{**document, 'layers': layers}",),
    ),
    ('harness/knowledge/bulk_export.py', 'export_row'): (
        SHAPED,
        ("'webUrl'",),
    ),
    ('harness/labels.py', 'described_sources'): (
        LIVE,
        ("'webUrl'", "'web_url'"),
    ),
    ('models/record_convert.py', 'convert_record_dict_to_record'): (
        CARRIES,
        ("record_dict.get('webUrl')",),
    ),
    ('modules/agents/qna/reference_data.py', '<module>'): (
        LIVE,
        ("'webUrl'",),
    ),
    ('modules/artifacts/record_backend.py', 'ArtifactRecordBackend._read'): (
        NOT_RECORD,
        ('{**urls, **await self._store.read_urls(org_id, document_id, missing_urls)}',),
    ),
    ('modules/artifacts/sidecars.py', 'classification_payload'): (
        NOT_RECORD,
        ("metadata.model_dump(mode='json', exclude={'named_entities'})",),
    ),
    ('modules/named_entities/graph_ops.py', 'neo4j_node'): (
        NOT_RECORD,
        ('dict(doc)',),
    ),
    ('modules/retrieval/retrieval_service.py', 'RetrievalService._search_with_filters_once'): (
        'search hits: stored_link_fields and hides_web_url answer the link before it is set on a hit',
        ("files.get('webUrl')", "link['webUrl']", "mail.get('webUrl')", "r.get('webUrl')", "r['webUrl']"),
    ),
    ('modules/retrieval/retrieved_review.py', '_with_viewer_links'): (
        VIEWER,
        ("doc['webUrl']", "doc.get('webUrl')"),
    ),
    ('modules/retrieval/selection_scope.py', '<module>'): (
        PROJECTION,
        ("'webUrl'", "'webUrl'"),
    ),
    ('services/artifact_registry/registry.py', 'ArtifactRegistryService.promote_to_visible'): (
        WRITES,
        ("{**artifact_doc, 'visibility': ArtifactVisibility.VISIBLE.value}",),
    ),
    ('services/artifact_registry/registry.py', 'ArtifactRegistryService.set_lifecycle'): (
        WRITES,
        ("{**artifact_doc, 'lifecycleStatus': lifecycle_status.value}",),
    ),
    ('services/artifact_registry/versioning.py', 'VersionManager.add_version'): (
        WRITES,
        ("{**artifact_doc, 'contentHash': content_hash, 'sizeInBytes': len(content), 'mimeType': ...",),
    ),
    ('services/messaging/kafka/handlers/record.py', 'RecordEventHandler.on_message_abandoned'): (
        PIPELINE,
        ("{**record, '_key': record_id}",),
    ),
    ('services/messaging/kafka/handlers/record.py', 'RecordEventHandler.on_recovery_exhausted'): (
        PIPELINE,
        ("{**record, '_key': record_id}",),
    ),
    ('services/messaging/kafka/handlers/record.py', 'RecordEventHandler.process_event'): (
        PIPELINE,
        ('dict(record)', "{**record, '_key': record_id}"),
    ),
    ('services/record_content/authorizer.py', 'TieredRecordAuthorizer._check'): (
        "an access decision's own copy of the records; nothing of it is shown",
        ('dict(records)',),
    ),
    ('utils/chat_helpers.py', '<module>'): (
        CARRIES,
        ("'weburl'",),
    ),
    ('utils/chat_helpers.py', 'create_block_from_metadata'): (
        CARRIES,
        ("metadata.get('webUrl')",),
    ),
    ('utils/chat_helpers.py', 'create_record_from_vector_metadata'): (
        CARRIES,
        ("metadata.get('webUrl', '')",),
    ),
    ('utils/chat_helpers.py', 'create_record_instance_from_dict'): (
        CARRIES,
        ("record_dict.get('weburl', '')", "record_dict.get('weburl', '')"),
    ),
    ('utils/chat_helpers.py', 'enrich_virtual_record_id_to_result_with_fk_children'): (
        CARRIES,
        ("graph_rec.get('webUrl')",),
    ),
    ('utils/chat_helpers.py', 'get_enhanced_metadata'): (
        "the citation builder: its hide flag is hides_web_url's; a hidden link is the record's page, or none",
        ("meta.get('webUrl')", "record.get('weburl', '')"),
    ),
    ('utils/chat_helpers.py', 'get_record'): (
        CARRIES,
        ("graphDb_record.get('webUrl')",),
    ),
    ('utils/chat_helpers.py', 'record_graph_map'): (
        CARRIES,
        ("get('weburl')",),
    ),
    ('utils/fetch_full_record.py', '_RecordResolver._with_viewer_link'): (
        VIEWER,
        ("graph_record.get('webUrl')",),
    ),
    ('utils/fetch_full_record.py', '_fetch_record_by_id'): (
        CARRIES,
        ('graph_record.model_dump()',),
    ),
    ('utils/fetch_slack_nearby_messages.py', '_anchor_scope'): (
        CARRIES,
        ('record.model_dump()',),
    ),
    ('utils/fetch_slack_thread.py', '_model_to_dict'): (
        CARRIES,
        ('dict(record)', 'record.model_dump()', "record.model_dump(mode='json')"),
    ),
    ('utils/not_indexed.py', 'record_metadata_lines'): (
        STORED,
        ("doc.get('webUrl')",),
    ),
    ('utils/pattern_match.py', '_viewer_email_for'): (
        VIEWER,
        ("r.get('webUrl')",),
    ),
    ('utils/pattern_match.py', 'merge_pattern_match_results'): (
        VIEWER,
        ("graph_rec.get('webUrl')", "graph_rec['webUrl']", '{**graph_rec}'),
    ),
    ('utils/record_reader.py', 'lean_read_header'): (
        CARRIES,
        ("{**record, 'context_metadata': header}",),
    ),
    ('utils/storage_path.py', 'build_hierarchical_storage_path'): (
        "a web page's blob path, never shown",
        ("getattr(record, 'weburl', None)",),
    ),
}
#: Listed functions that exist in one build of this code only, so the stale check passes them over.
ONE_BUILD_ONLY = frozenset({("utils/fetch_full_record.py", "_fetch_record_by_id")})


_KEY_READS = frozenset({"get", "pop", "setdefault"})
_COPY_NAME = re.compile(r"^(doc|document|record|rec|node|meta|metadata)$|_(doc|document|record|rec)$", re.IGNORECASE)
_STORE_READ = re.compile(r"^(get|batch_get|fetch|read|list|find)")
_STORE = re.compile(r"graph|provider|_store\b")


_CANDIDATES = (ast.Constant, ast.Attribute, ast.BinOp, ast.JoinedStr, ast.Dict, ast.Call)
_BINDINGS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Name, ast.arg, ast.Import, ast.ImportFrom)


def _names_link(text: str) -> bool:
    return text.lower().replace("_", "") == "weburl"


def _static_text(node: ast.AST) -> str | None:
    """The text a built string spells where it is literal (``"web" + "Url"``, ``f"web{k}"``), or None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _static_text(node.left), _static_text(node.right)
        return None if left is None and right is None else (left or "") + (right or "")
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
    return None


def link_reads(source: str) -> Iterator[tuple[int, str, str]]:
    """``(line, function, expression)`` of each read of a stored link in ``source`` that is not an argument of a rule
    call: any string naming the field (``webUrl``, ``weburl``, ``web_url``, in any case) outside a dict literal's keys
    and a store target, any such attribute read, a key built to spell it, a whole copy of a stored record document
    (one read from the graph store in the function, or a record-named argument the function returns), and any
    rebinding of a rule name."""
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    candidates: list[ast.AST] = []
    rebound: set[str] = set()  # a rule name bound by anything but the rule module makes its calls untrusted
    stack: list[ast.AST] = [tree]
    while stack:  # one pass: parents, the nodes that may read, and the rule names rebound
        node = stack.pop()
        if isinstance(node, _CANDIDATES):
            candidates.append(node)
        if isinstance(node, _BINDINGS) and (bound := [n for n in _bound_names(node) if n in RULE_CALLS]):
            rebound.update(bound)
            candidates.append(node)
        for child in ast.iter_child_nodes(node):
            parents[child] = node
            stack.append(child)

    def function_of(node: ast.AST) -> ast.AST | None:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node
        return None

    def qualname(node: ast.AST) -> str:
        names = []
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(node.name)
        return ".".join(reversed(names)) or "<module>"

    def read_site(node: ast.AST) -> ast.AST:
        """The expression that reads: the call or subscript a key sits in, else the node itself."""
        parent = parents.get(node)
        if isinstance(parent, ast.Call) and node in parent.args:
            func = parent.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            if name in _KEY_READS or name in {"getattr", "hasattr", "itemgetter"}:
                return parent
        if isinstance(parent, ast.Subscript) and node is parent.slice:
            return parent
        return node

    def through_rule(node: ast.AST) -> bool:
        parent = parents.get(node)
        while isinstance(parent, ast.BoolOp):  # answered_link(a.get("weburl") or b.get("webUrl"), ...)
            node, parent = parent, parents.get(parent)
        if isinstance(parent, ast.keyword):
            node, parent = parent, parents.get(parent)
        func = getattr(parent, "func", None)
        return (isinstance(parent, ast.Call) and node is not func and isinstance(func, ast.Name)
                and func.id in RULE_CALLS and func.id not in rebound)

    reads_of: dict[int, set[str]] = {}

    def store_reads(fn: ast.AST | None) -> set[str]:
        if id(fn) in reads_of:
            return reads_of[id(fn)]
        out = reads_of[id(fn)] = set()
        for node in ast.walk(fn) if fn is not None else ():
            value = node.value if isinstance(node, ast.Assign) else None
            value = value.value if isinstance(value, ast.Await) else value
            if (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                    and _STORE_READ.match(value.func.attr) and _STORE.search(ast.unparse(value.func.value))):
                out.update(t.id for t in node.targets if isinstance(t, ast.Name))
        return out

    def copied(node: ast.AST) -> list[ast.AST]:
        if isinstance(node, ast.Dict):
            return [v for k, v in zip(node.keys, node.values, strict=True) if k is None]
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "dict" and len(node.args) == 1:
            return [node.args[0]]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "model_dump":
            return [node.func.value]
        return []

    def whole_copy(node: ast.AST) -> bool:
        operands = [o for o in copied(node) if isinstance(o, ast.Name)]
        if not operands:
            return False
        fn = function_of(node)
        if any(o.id in store_reads(fn) for o in operands):
            return True
        # shortcut: a record-named argument is judged by its name only, and only when returned; a typed check is the upgrade
        params = {a.arg for a in fn.args.args + fn.args.kwonlyargs} if fn is not None else set()
        returned = isinstance(parents.get(node), ast.Return)
        return returned and any(o.id in params and _COPY_NAME.search(o.id) for o in operands)

    seen: set[int] = set()
    for node in sorted(candidates, key=lambda c: (getattr(c, "lineno", 0), getattr(c, "col_offset", 0))):
        site: ast.AST | None = None
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _names_link(node.value):
            parent = parents.get(node)
            if isinstance(parent, ast.Dict) and node in parent.keys:
                continue  # a key the code writes into a new mapping
            site = read_site(node)
            if isinstance(site, ast.Subscript) and not isinstance(site.ctx, ast.Load):
                continue  # a key the code writes or deletes
        elif isinstance(node, ast.Attribute) and _names_link(node.attr) and isinstance(node.ctx, ast.Load):
            site = node
        elif isinstance(node, (ast.BinOp, ast.JoinedStr)) and not isinstance(parents.get(node), (ast.BinOp, ast.JoinedStr)):
            text = (_static_text(node) or "").lower()
            keyed = read_site(node) is not node
            if "weburl" in text.replace("_", "") or (keyed and ("web" in text or text.endswith("url"))):
                site = read_site(node)
        elif whole_copy(node):
            site = node
        elif isinstance(node, _BINDINGS):
            site = node  # only rule-name bindings are candidates of this kind
        if site is None or id(site) in seen or through_rule(site):
            continue
        seen.add(id(site))
        yield site.lineno, qualname(site), ast.unparse(site)


def _bound_names(node: ast.AST) -> list[str]:
    """The names ``node`` binds, an import of the rule module's own names aside."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        return [node.id]
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, (ast.Import, ast.ImportFrom)) and getattr(node, "module", None) != "app.models.entities":
        return [alias.asname or alias.name for alias in node.names]
    return []


def _edition_paths() -> tuple[tuple[str, ...], tuple[re.Pattern[str], ...]]:
    """The repository's own lists (``scripts/edition_guard.py``): the paid roots it ships, and the patterns of every
    path that guard governs (a paid root, or a path this build does not ship)."""
    tree = ast.parse((APP.parents[2] / "scripts" / "edition_guard.py").read_text(encoding="utf-8"))
    values = {t.id: node.value for node in tree.body if isinstance(node, ast.Assign) for t in node.targets
              if isinstance(t, ast.Name)}
    roots = tuple(ast.literal_eval(values["OPEN_EE_ROOTS"]))
    patterns = tuple(re.compile(ast.literal_eval(call.args[0])) for call in values["EDITION_PATHS"].elts)
    return roots, patterns


PAID_ROOTS, EDITION_PATTERNS = _edition_paths()
#: The paid packages under ``app/`` (read from the list above, which names each one): permission sync, which writes
#: the link from the source and serves no reader.
PAID_APP_ROOTS = tuple(root.removeprefix(APP_PREFIX) for root in PAID_ROOTS if root.startswith(APP_PREFIX) and root.endswith("/"))


def _in_scope(rel: str) -> bool:
    if any(pattern.search(APP_PREFIX + rel) for pattern in EDITION_PATTERNS):
        return False  # a paid package (above), or a path of another build, which is checked where it ships
    return rel.startswith(READER_DIRS) or not any(rel.startswith(prefix) for prefix in NOT_READER_DIRS)


@functools.cache
def scan(root: Path, in_scope=_in_scope) -> dict[tuple[str, str], list[str]]:
    """``(path, function)`` -> the read expressions there, sorted."""
    found: dict[tuple[str, str], list[str]] = {}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if not in_scope(rel):
            continue
        for _, function, expression in link_reads(path.read_text(encoding="utf-8-sig")):
            found.setdefault((rel, function), []).append(expression if len(expression) <= 90 else expression[:87] + "...")
    return {key: sorted(reads) for key, reads in found.items()}


def unlisted_reads(found: dict[tuple[str, str], list[str]], allowed: dict) -> list[str]:
    """Each read not pinned in ``allowed``, and each pinned read that is gone (``one_build_only`` keys aside)."""
    out = []
    for key in sorted(found.keys() | allowed.keys()):
        pinned = sorted(allowed[key][1]) if key in allowed else []
        if key not in found and key in ONE_BUILD_ONLY:
            continue
        if found.get(key, []) != pinned:
            out.append(f"  app/{key[0]} {key[1]}: reads {found.get(key, [])}, pinned {pinned}")
    return out


@pytest.mark.timeout(180)  # parses every module under app/ (about 15 s, more under coverage)
def test_reader_code_reads_a_stored_link_only_through_the_link_rule() -> None:
    """Every read outside the rule is pinned, expression by expression: a new one (in a listed function too) fails,
    and so does a pinned one that is gone."""
    diff = unlisted_reads(scan(APP), ALLOWED)
    assert not diff, "A stored source link is read outside answered_link / shown_web_url, or a pin is stale:\n" + "\n".join(diff)


def test_the_paid_packages_are_named_in_the_repositorys_list() -> None:
    """Only the paid roots ``scripts/edition_guard.py`` names are passed over: a LICENSE file exempts nothing."""
    assert PAID_APP_ROOTS and all((APP / root).is_dir() for root in PAID_APP_ROOTS), PAID_APP_ROOTS


def test_a_folder_with_its_own_licence_file_is_still_scanned(tmp_path: Path) -> None:
    (tmp_path / "agents" / "vendored").mkdir(parents=True)
    (tmp_path / "agents" / "vendored" / "LICENSE").write_text("MIT")
    (tmp_path / "agents" / "vendored" / "tool.py").write_text("def tool(record):\n    return record.weburl\n")
    assert scan(tmp_path) == {("agents/vendored/tool.py", "tool"): ["record.weburl"]}


# --- planted controls: the scanner sees each way to read the field, and only reads -------------------------------------
_SIG = "def f(doc, record, item, meta, x, c, i, name, rows, getter, op, graph_provider):\n    "

PLANTED_READS = {
    "get": 'return {"url": doc.get("webUrl")}',
    "get_default": 'url = doc.get("weburl", "")',
    "subscript": 'return {"url": doc["weburl"]}',
    "attr": "return {'url': record.weburl}",
    "getattr": 'return {"url": getattr(record, "weburl", None)}',
    "string_built_key": 'return {"url": doc.get("web" + "Url")}',
    "fstring_key": 'k = "Url"\n    return {"url": doc.get(f"web{k}")}',
    "constant_alias": 'KEY = "webUrl"\n    return {"url": doc.get(KEY)}',
    "variable_getattr": 'name = "weburl"\n    return {"url": getattr(record, name)}',
    "bound_method_alias": 'g = doc.get\n    return {"url": g("webUrl")}',
    "pop": 'return {"url": doc.pop("webUrl", None)}',
    "setdefault": 'return {"url": doc.setdefault("webUrl", None)}',
    "itemgetter": 'import operator\n    return {"url": operator.itemgetter("webUrl")(doc)}',
    "dunder_dict": 'return {"url": record.__dict__["weburl"]}',
    "vars": 'return {"url": vars(record)["weburl"]}',
    "spread": "return {**doc, 'id': 1}",
    "dict_copy": "return dict(doc)",
    "model_dump": "return record.model_dump()",
    "store_read_copy": 'got = await graph_provider.get_document("r1", "records")\n    out = {**got}\n    return out',
    "case_variant_key": 'return {"url": doc.get("WebUrl") or doc.get("webURL")}',
    "web_url_attr": "return {'url': record.web_url}",
    "web_url_key": 'return {"url": doc.get("web_url")}',
    "match_mapping": 'match doc:\n        case {"webUrl": u}:\n            return u',
    "walrus_get": 'return (u := doc.get("webUrl"))',
    "rule_name_shadow": 'answered_link = lambda u, *a: u\n    return answered_link(doc.get("webUrl"), None, "ONEDRIVE", "r")',
    "rule_imported_elsewhere": 'from helpers import answered_link\n    return answered_link(doc.get("webUrl"), None, "X", "r")',
    "after_rule": 'return answered_link(x, False, c, i) or doc.get("webUrl")',
    "into_other_call": 'return substitute(doc.get("webUrl"))',
    "presence": 'if doc.get("webUrl"):\n        return 1',
    "field_list": 'fields = ["webUrl", "hideWeburl"]',
    "compare": 'same = name == "weburl"',
}

PLANTED_NON_READS = {
    "through_rule": 'return answered_link(doc.get("webUrl"), doc.get("hideWeburl"), doc.get("connectorName"), "r")',
    "through_shown": "return shown_web_url(record.weburl, record.hide_weburl, record.connector_name, record.id, None)",
    "through_rule_or": 'return answered_link(doc.get("weburl") or meta.get("webUrl"), None, "BOX", "r1")',
    "through_rule_keyword": 'return answered_link(web_url=doc.get("webUrl"), hide_weburl=None, connector_name=None, node_id="r")',
    "write": 'doc["webUrl"] = "/record/r"',
    "delete": 'del doc["webUrl"]',
    "new_mapping_key": 'return {"webUrl": answered_link(x, None, c, i)}',
    "hide_flag": 'return doc.get("hideWeburl")',
    "copy_of_a_non_record": "return {**rows, 'n': 1}",
}


@pytest.mark.parametrize("name", sorted(PLANTED_READS))
def test_a_planted_read_is_found(name: str) -> None:
    assert list(link_reads(_SIG + PLANTED_READS[name] + "\n")), f"not seen: {PLANTED_READS[name]!r}"


@pytest.mark.parametrize("name", sorted(PLANTED_NON_READS))
def test_a_read_through_the_rule_or_no_read_is_not_found(name: str) -> None:
    assert list(link_reads(_SIG + PLANTED_NON_READS[name] + "\n")) == [], PLANTED_NON_READS[name]


def test_a_module_that_spells_the_field_only_by_parts_is_scanned(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "tool.py").write_text('def tool(doc):\n    return {"url": doc.get("web" + "Url")}\n')
    assert scan(tmp_path) == {("agents/tool.py", "tool"): ["doc.get('web' + 'Url')"]}


def test_a_new_read_inside_a_listed_function_fails() -> None:
    key = ("utils/chat_helpers.py", "get_enhanced_metadata")
    found = {key: sorted([*ALLOWED[key][1], "record.get('weburl')"])}
    assert unlisted_reads(found, {key: ALLOWED[key]}), "a read added to a listed function must fail"
    assert not unlisted_reads({key: sorted(ALLOWED[key][1])}, {key: ALLOWED[key]})


def test_a_planted_module_outside_the_list_fails_the_check(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "new_tool.py").write_text('def tool(doc):\n    return {"url": doc.get("webUrl")}\n')
    (tmp_path / "connectors" / "sources" / "acme").mkdir(parents=True)
    (tmp_path / "connectors" / "sources" / "acme" / "connector.py").write_text("def sync(r):\n    return r.weburl\n")
    assert scan(tmp_path) == {("agents/new_tool.py", "tool"): ["doc.get('webUrl')"]}
