"""Guard: every value written to a record's ``source_attributes`` comes from the attribute kit, or from a writer that
bounds its lists at ``MAX_STORED_VALUES`` or fewer.

The resolver reads a list past that bound, or one holding an item that is not a value of the key's type, as unknown,
while the stores' prune reads the same stored text as a known miss when the asked value is not in it. The kit never
writes such a list (it stores the unreadable marker instead), so the two agree only while nothing else writes one. A
new writer fails here until it is routed through ``AttributeKit.values`` / ``kit.record_values``, or bounds its lists
and is pinned below with the reason.
"""

from __future__ import annotations

import ast
from pathlib import Path

from app.connectors.sources.custom_source import attributes as custom_source_attributes

from app.modules.attributes.claims import MAX_STORED_VALUES

APP = Path(__file__).resolve().parents[4] / "app"

# Where a value is written, by (file under app/, enclosing class.function), and why it is whole and bounded:
# "kit" (AttributeKit.values or kit.record_values), "stored" (what the record already holds, read back unchanged),
# "carried" (what a "kit" writer of the same connector produced, or what is stored, passed on unchanged), "empty"
# (clears), or "bounded" (its own list bound, checked below).
WRITERS: dict[tuple[str, str], str] = {
    ("connectors/sources/atlassian/jira_cloud/connector.py", "JiraConnector._write_values_chunk_one"): "stored",
    ("connectors/sources/atlassian/jira_cloud/connector.py", "JiraConnector._values_page_fetcher.fetch"): "kit",
    ("connectors/sources/atlassian/jira_cloud/connector.py", "JiraConnector._extract_issue_data"): "kit",
    ("connectors/sources/atlassian/jira_cloud/connector.py", "JiraConnector._build_records_for_issue"): "carried",
    ("connectors/sources/atlassian/jira_cloud/connector.py", "JiraConnector._check_and_fetch_updated_issue"): "carried",
    ("connectors/sources/custom_source/writer.py", "Writer._write_item"): "bounded",
    ("connectors/sources/github/label_attributes.py", "LabelAttributes.set_values"): "kit",
    ("connectors/sources/github/label_attributes.py", "LabelAttributes.write_claims"): "stored",
    ("connectors/sources/linear/connector.py", "LinearConnector._put_label_groups"): "kit",
    ("connectors/sources/linear/connector.py", "LinearConnector._store_issue_records"): "stored",
    ("connectors/sources/linear/connector.py", "LinearConnector._check_and_fetch_updated_issue"): "empty",
    ("connectors/sources/microsoft/sharepoint_online/connector.py", "SharePointConnector._create_file_record"): "kit",
    ("connectors/sources/notion/connector.py", "NotionConnector._set_row_values"): "kit",
    ("connectors/sources/notion/connector.py", "NotionConnector._write_row_values"): "stored",
    ("connectors/sources/notion/connector.py", "NotionConnector._write_unchanged_row_values"): "kit",
    ("connectors/sources/notion/connector.py", "NotionConnector._reread_data_source_rows"): "kit",
    ("connectors/sources/salesforce/connector.py", "SalesforceConnector._build_deal_record"): "kit",
    ("connectors/sources/salesforce/connector.py", "SalesforceConnector._build_case_record"): "kit",
    ("connectors/sources/salesforce/connector.py", "SalesforceConnector._build_task_record"): "kit",
    ("connectors/sources/zendesk/connector.py", "ZendeskConnector._set_ticket_values"): "kit",
    ("connectors/sources/zendesk/connector.py", "ZendeskConnector._write_ticket_values"): "stored",
}

# Helpers a "kit" writer calls, each of which must itself call the kit.
KIT_HELPERS: dict[tuple[str, str], str] = {
    ("connectors/sources/atlassian/jira/custom_attributes.py", "issue_attributes"): "record_values",
    ("connectors/sources/github/label_attributes.py", "LabelAttributes.values"): "values",
    ("connectors/sources/microsoft/common/column_sync.py", "LibraryColumnSync.values"): "values",
    ("connectors/sources/salesforce/connector.py", "SalesforceConnector._custom_attributes"): "values",
}

# Files that only carry a stored value between the graph and the model (decode, encode) or name the field.
NOT_WRITERS = frozenset({"models/entities.py", "modules/record_index/backfill.py", "schema/arango/documents.py",
                         "services/graph_db/postgres/record_query.py"})

_FIELD_NAMES = frozenset({"source_attributes", "sourceAttributes"})
# Methods of a dict that put a value in it.
_MAP_WRITES = frozenset({"update", "setdefault", "__setitem__", "__ior__"})


def _is_field(node: ast.AST) -> bool:
    """``x.source_attributes`` or ``row["sourceAttributes"]``: the map itself."""
    return (isinstance(node, ast.Attribute) and node.attr in _FIELD_NAMES) or (
        isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value in _FIELD_NAMES)


def writer_sites(source: str) -> set[str]:
    """``class.function`` of each place in ``source`` that writes a ``source_attributes`` value: an assignment to the
    attribute, the key or an entry of the map, a call that puts values in the map, ``setattr`` by name, a keyword, a
    dict entry, or a ``ChunkRead`` (whose values become the stored map)."""
    found: set[str] = set()
    stack: list[str] = []

    def visit(node: ast.AST) -> None:
        named = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        if named:
            stack.append(node.name)
        where = ".".join(stack)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if _is_field(target) or (isinstance(target, ast.Subscript) and _is_field(target.value)):
                    found.add(where)
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            by_name = name == "setattr" and len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and (
                node.args[1].value in _FIELD_NAMES)
            into_map = isinstance(func, ast.Attribute) and name in _MAP_WRITES and _is_field(func.value)
            if name == "ChunkRead" or by_name or into_map or any(k.arg in _FIELD_NAMES for k in node.keywords):
                found.add(where)
        elif isinstance(node, ast.Dict) and any(
                isinstance(k, ast.Constant) and k.value in _FIELD_NAMES for k in node.keys):
            found.add(where)
        for child in ast.iter_child_nodes(node):
            visit(child)
        if named:
            stack.pop()

    visit(ast.parse(source))
    return found


def _function(path: Path, qualname: str) -> ast.AST:
    node: ast.AST = ast.parse(path.read_text())
    for part in qualname.split("."):
        node = next(n for n in ast.iter_child_nodes(node)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == part)
    return node


def _calls(node: ast.AST, name: str) -> bool:
    # Every kit entry point and kit helper takes the record it reads; a dict's ``values()`` takes nothing, so a call
    # with no arguments is a dict read, never the kit, whatever its name.
    return any(isinstance(n, ast.Call) and (n.args or n.keywords) and (
        (isinstance(n.func, ast.Attribute) and n.func.attr == name) or (isinstance(n.func, ast.Name) and n.func.id == name))
        for n in ast.walk(node))


def test_every_writer_of_source_attributes_is_pinned_with_how_its_lists_are_bounded() -> None:
    sites: set[tuple[str, str]] = set()
    for path in APP.rglob("*.py"):
        rel = path.relative_to(APP).as_posix()
        if rel in NOT_WRITERS:
            continue
        text = path.read_text()
        if not any(n in text for n in (*_FIELD_NAMES, "ChunkRead")):
            continue
        sites |= {(rel, where) for where in writer_sites(text) if where}
    new = sorted(sites - WRITERS.keys())
    assert not new, (f"{new} write source_attributes: store values through AttributeKit.values (kit.record_values), "
                     f"or bound every list at {MAX_STORED_VALUES} or fewer, then pin the site in WRITERS")
    assert not sorted(WRITERS.keys() - sites), "a pinned writer is gone: remove it from WRITERS"


def _reaches_kit(body: ast.AST) -> bool:
    return _calls(body, "values") or _calls(body, "record_values") or any(
        _calls(body, qualname.rsplit(".", 1)[-1]) for _, qualname in KIT_HELPERS)


def test_a_kit_writer_reaches_the_kit() -> None:
    for (rel, qualname), how in WRITERS.items():
        if how != "kit":
            continue
        assert _reaches_kit(_function(APP / rel, qualname)), (rel, qualname)
    for (rel, qualname), call in KIT_HELPERS.items():
        assert _calls(_function(APP / rel, qualname), call), (rel, qualname)


def test_the_custom_source_bounds_its_lists_within_the_stored_bound() -> None:
    assert custom_source_attributes._MAX_LIST <= MAX_STORED_VALUES


def test_the_scan_finds_a_writer_of_a_raw_list() -> None:
    planted = (
        "class Raw:\n"
        "    def put(self, ticket, labels):\n"
        "        ticket.source_attributes = {'site/labels': labels}\n"
        "    def build(self, labels):\n"
        "        return TicketRecord(source_attributes={'site/labels': labels})\n"
        "    def chunk(self, r, labels):\n"
        "        return ChunkRead(r.id, {'site/labels': labels}, 1, 0)\n"
        "    def doc(self, labels):\n"
        "        return {'sourceAttributes': labels}\n"
    )
    assert writer_sites(planted) == {"Raw.put", "Raw.build", "Raw.chunk", "Raw.doc"}


def test_the_scan_finds_a_write_through_the_map() -> None:
    planted = (
        "class Raw:\n"
        "    def key(self, ticket, labels):\n"
        "        ticket.source_attributes['site/labels'] = labels\n"
        "    def row_key(self, row, labels):\n"
        "        row['sourceAttributes']['site/labels'] = labels\n"
        "    def merge(self, ticket, values):\n"
        "        ticket.source_attributes.update(values)\n"
        "    def merge_op(self, ticket, values):\n"
        "        ticket.source_attributes |= values\n"
        "    def default(self, row, labels):\n"
        "        row['sourceAttributes'].setdefault('site/labels', labels)\n"
        "    def by_name(self, ticket, values):\n"
        "        setattr(ticket, 'source_attributes', values)\n"
        "    def reads(self, ticket):\n"
        "        return ticket.source_attributes.get('site/labels'), ticket.source_attributes['site/labels']\n"
    )
    assert writer_sites(planted) == {"Raw.key", "Raw.row_key", "Raw.merge", "Raw.merge_op", "Raw.default", "Raw.by_name"}


def _method(source: str) -> ast.AST:
    return ast.parse(source).body[0]


def test_a_writer_that_calls_the_kit_reaches_it() -> None:
    assert _reaches_kit(_method(
        "def put(self, ticket, page):\n"
        "    ticket.source_attributes = self._property_kit().values(page, self._defs.fetched)\n"))
    assert _reaches_kit(_method(
        "def put(self, ticket, fields):\n"
        "    ticket.source_attributes = attribute_kit.record_values(SOURCE, fields, self._defs)\n"))


def test_a_dict_read_is_not_a_kit_call() -> None:
    assert not _reaches_kit(_method(
        "def put(self, ticket, fields):\n"
        "    ticket.source_attributes = {'site/labels': list(fields.values())}\n"))
    assert not _reaches_kit(_method(
        "def put(self, ticket, fields):\n"
        "    ticket.source_attributes = {'site/labels': [v for v in self._by_id.values()]}\n"))
