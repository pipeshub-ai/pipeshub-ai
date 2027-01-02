"""The record query reads field locations and record-type sets from one registry
each, and names no connector in its own code.

The source checks fail when someone writes a field-to-property map or a record
type list by hand under ``record_query/``, or branches on a connector name there;
the registries are where those go (``docs/record-query.md``).
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.core.org_context import for_org
from app.models.entities import RecordType
from app.modules.retrieval import entity_permissions, record_types
from app.modules.retrieval.entity_permissions import (
    AdmittedIds,
    EntityAccessError,
    admit,
)
from app.modules.retrieval.record_fields import (
    FIELDS,
    INTERNAL_FIELDS,
    ROW_SECTIONS,
    Store,
)
from app.modules.retrieval.record_query import engine, evaluate, inside
from app.modules.retrieval.record_query.evaluate import field_value, stored_value
from app.modules.retrieval.record_query.folded import RowFields
from app.modules.retrieval.record_types import (
    CONTENT_TYPES,
    DEAL_TYPES,
    FILE_TYPES,
    PROJECT_TYPES,
    RECORD_TYPES,
    TICKET_TYPES,
    WORK_ITEM_TYPES,
    Family,
)
from app.services.graph_db.common import record_query_fragments as fragments
from app.services.graph_db.common.record_visibility import (
    aql_live_record,
    cypher_live_record,
    sql_live_record,
)
from tests.support.record_row_reads import row_reads

_APP = Path(__file__).resolve().parents[4] / "app"
_RECORD_QUERY = _APP / "modules" / "retrieval" / "record_query"
_RECORD_FIELDS = _APP / "modules" / "retrieval" / "record_fields.py"
_PROVIDERS = (
    _APP / "services" / "graph_db" / "neo4j" / "neo4j_provider.py",
    _APP / "services" / "graph_db" / "arango" / "arango_http_provider.py",
)

# --- record-type registry -------------------------------------------------------------------------------------------


def test_record_type_sets_are_the_ones_the_query_has_always_used() -> None:
    assert TICKET_TYPES == {"TICKET", "CASE"}
    assert PROJECT_TYPES == {"PROJECT", "RELEASE", "ITERATION"}
    assert DEAL_TYPES == {"DEAL"}
    assert FILE_TYPES == {"FILE"}
    assert WORK_ITEM_TYPES == TICKET_TYPES | PROJECT_TYPES | {"PULL_REQUEST"}
    assert CONTENT_TYPES == {
        "FILE", "WEBPAGE", "LINK", "CODE_FILE", "DATABASE", "DATASOURCE", "CONFLUENCE_PAGE", "CONFLUENCE_BLOGPOST",
        "SHAREPOINT_PAGE", "SHAREPOINT_LIST", "SHAREPOINT_LIST_ITEM", "SHAREPOINT_DOCUMENT_LIBRARY",
    }


def test_every_registered_type_is_a_stored_record_type_in_one_family() -> None:
    stored = {t.value for t in RecordType}
    assert set(RECORD_TYPES) <= stored
    assert record_types.types_in(Family.WORK) | CONTENT_TYPES == set(RECORD_TYPES)
    assert not record_types.types_in(Family.WORK) & CONTENT_TYPES


def test_fields_and_the_folder_walk_read_the_registry_sets() -> None:
    assert FIELDS["status"].record_types is TICKET_TYPES
    assert FIELDS["health"].record_types is PROJECT_TYPES
    assert FIELDS["amount"].record_types is DEAL_TYPES
    assert FIELDS["extension"].record_types is FILE_TYPES
    assert FIELDS["state_category"].record_types is WORK_ITEM_TYPES
    assert inside.CONTENT_RECORD_TYPES is CONTENT_TYPES


def _type_names_in_literals(source: str) -> list[tuple[int, list[str]]]:
    """Collection literals that spell record types: two or more type-name strings, or any ``RecordType.X``."""
    names = {t.value for t in RecordType}
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.Set, ast.List, ast.Tuple)):
            continue
        strings = [e.value for e in node.elts if isinstance(e, ast.Constant) and e.value in names]
        members = [e.attr for e in node.elts
                   if isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name) and e.value.id == "RecordType"]
        if len(strings) >= 2 or members:
            found.append((node.lineno, strings + members))
    return sorted(found)


def _record_query_sources() -> list[Path]:
    return [*sorted(_RECORD_QUERY.glob("*.py")), _RECORD_FIELDS]


@pytest.mark.parametrize("path", _record_query_sources(), ids=lambda p: p.name)
def test_no_hand_written_record_type_list(path: Path) -> None:
    assert _type_names_in_literals(path.read_text()) == []


def test_the_type_list_check_catches_a_planted_list() -> None:
    planted = 'WORK = frozenset({"TICKET", "CASE"})\nCONTENT = (RecordType.FILE,)\n'
    assert [line for line, _ in _type_names_in_literals(planted)] == [1, 2]


# --- field registry: where a row holds each field -------------------------------------------------------------------


def _stored_fields() -> list[str]:
    return [f.name for f in (*FIELDS.values(), *INTERNAL_FIELDS.values())
            if f.store is Store.RECORD or f.store in ROW_SECTIONS]


# Read from more than one stored property, or not as stored (``evaluate._COMPOSED_MAIL``); tested with the mail fields.
_COMPOSED = frozenset({"recipient_address", "has_attachment", "thread"})
# Read from the channel's pins beside the record's range, never from a property of its own (test_record_query_chat_pinned).
_FROM_CHANNEL_PINS = frozenset({"pinned"})
# A flag read inverted: is_folder is TRUE where the file node stores isFile false.
_INVERTED = frozenset({"is_folder"})


@pytest.mark.parametrize("name", [n for n in _stored_fields() if n not in _COMPOSED | _FROM_CHANNEL_PINS])
def test_field_value_reads_the_row_where_the_registry_says(name: str) -> None:
    spec = FIELDS.get(name) or INTERNAL_FIELDS[name]
    # A flag reads only a stored boolean, as TRUE or FALSE.
    value = ["a", "", None] if spec.multi else True if spec.flag else 7
    row = {spec.row_name: value} if spec.store is Store.RECORD else {ROW_SECTIONS[spec.store]: {spec.row_name: value}}
    if spec.record_types is not None:
        row["recordType"] = sorted(spec.record_types)[0]
    assert stored_value(row, spec) == value
    if name != "close_date":  # read as a calendar date, below
        flag = "FALSE" if name in _INVERTED else "TRUE"
        assert field_value(row, name) == (["a"] if spec.multi else flag if spec.flag else 7)
    assert field_value({}, name) is None


def test_the_fields_read_apart_are_those_the_evaluator_composes() -> None:
    from app.modules.retrieval.record_query import evaluate

    assert set(evaluate._COMPOSED_MAIL) == _COMPOSED


def test_a_close_date_is_read_as_its_day() -> None:
    assert field_value({"deal": {"closeDate": "2026-03-04"}}, "close_date") == 1772582400000
    assert field_value({"deal": {"closeDate": "not a date"}}, "close_date") is None


def test_a_blank_milestone_is_no_value() -> None:
    assert field_value({"ticket": {"milestone": ""}}, "milestone") is None


@pytest.mark.parametrize("name", ["person", "organization", "linked_to", "no_such_field"])
def test_a_field_no_row_part_holds_is_a_key_error(name: str) -> None:
    with pytest.raises(KeyError):
        field_value({}, name)


@pytest.mark.parametrize("provider", _PROVIDERS, ids=lambda p: p.name)
@pytest.mark.parametrize("name", [n for n in _stored_fields() if n not in _FROM_CHANNEL_PINS])
def test_providers_build_the_row_key_the_registry_names(provider: Path, name: str) -> None:
    # The registry is the only map from field to row key, so a provider that renamed a key would read as no value.
    spec = FIELDS.get(name) or INTERNAL_FIELDS[name]
    pattern = rf'(?<![\w.])"?{re.escape(spec.row_name)}"?\s*:\s*\w+\.{re.escape(spec.property)}\b'
    assert re.search(pattern, row_reads()[provider.name]), f"{provider.name} builds no {spec.row_name}: <node>.{spec.property}"


_RECEIVER_STORE = {"row": Store.RECORD, "ticket": Store.TICKET, "project": Store.PROJECT, "deal": Store.DEAL}


def _hand_reads(source: str, function: str) -> list[str]:
    """``<part>.get("<row key>")`` reads of a registry field inside ``function``, and dict literals mapping field
    names to row keys anywhere in ``source``: both say where a field lives without the registry."""
    by_store: dict[Store, set[str]] = {}
    for f in (*FIELDS.values(), *INTERNAL_FIELDS.values()):
        if f.row_name is not None:
            by_store.setdefault(f.store, set()).add(f.row_name)
    found = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys = [k.value for k in node.keys if isinstance(k, ast.Constant) and k.value in FIELDS]
            if len(keys) >= 2 and all(isinstance(v, ast.Constant) for v in node.values):
                found.append(f"map {keys}")
    target = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function)
    for node in ast.walk(target):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name) and node.args and isinstance(node.args[0], ast.Constant)):
            store = _RECEIVER_STORE.get(node.func.value.id)
            if store is not None and node.args[0].value in by_store.get(store, ()):
                found.append(f"{node.func.value.id}.get({node.args[0].value!r})")
    return found


@pytest.mark.parametrize(("module", "function"), [(evaluate, "field_value"), (engine, "row_view")],
                         ids=["evaluate.field_value", "engine.row_view"])
def test_the_evaluator_and_the_row_view_read_fields_through_the_registry(module: object, function: str) -> None:
    assert _hand_reads(Path(module.__file__).read_text(), function) == []


def test_the_hand_read_check_catches_a_planted_map_and_read() -> None:
    planted = ('KEYS = {"health": "health", "progress": "progress"}\n'
               'def row_view(row, ticket):\n    return ticket.get("storyPoints"), row.get("createdAt")\n')
    assert _hand_reads(planted, "row_view") == [
        "map ['health', 'progress']", "ticket.get('storyPoints')", "row.get('createdAt')",
    ]


# --- no connector names in the engine -------------------------------------------------------------------------------

# Values of the connector enum that are ordinary words in answer text, or not a source at all.
_NOT_CONNECTOR_WORDS = frozenset({
    "UNKNOWN", "CALENDAR", "WEB", "DEMO", "KB", "ATTACHMENTS", "CODING_SANDBOX", "DATABASE_SANDBOX",
    "IMAGE_GENERATION",
})
_CONNECTOR_NAMES = sorted({c.value for c in Connectors} - _NOT_CONNECTOR_WORDS, key=len, reverse=True)
_CONNECTOR_WORD = re.compile(
    r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(n) for n in _CONNECTOR_NAMES) + r")(?![A-Za-z0-9_])", re.IGNORECASE,
)


def _connector_names(source: str) -> list[tuple[int, str]]:
    """Connector names in string literals (docstrings aside) and ``Connectors.X`` references."""
    tree = ast.parse(source)
    docstrings = {
        id(n.body[0].value) for n in ast.walk(tree)
        if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)
    }
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            found += [(node.lineno, m.group(0)) for m in _CONNECTOR_WORD.finditer(node.value)]
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "Connectors":
            found.append((node.lineno, f"Connectors.{node.attr}"))
    return sorted(found)


@pytest.mark.parametrize("path", sorted(_RECORD_QUERY.glob("*.py")), ids=lambda p: p.name)
def test_the_record_query_names_no_connector(path: Path) -> None:
    # A connector's difference is declared by the connector or registered, never branched on by name here.
    assert _connector_names(path.read_text()) == []


def test_the_connector_check_catches_a_planted_name() -> None:
    planted = ('"""Docs may mention Jira."""\n'
               'def f(row):\n'
               '    if row["connectorName"] == "JIRA":\n'
               '        return f"from Linear {row}"\n'
               '    return row["connectorName"] is Connectors.ZENDESK\n')
    assert _connector_names(planted) == [(3, "JIRA"), (4, "Linear"), (5, "Connectors.ZENDESK")]


def test_ordinary_words_are_not_connector_names() -> None:
    assert _connector_names('x = "unknown (not classified yet)"\ny = "CALENDAR"\n') == []


# --- permissions: facts are read only with the access check's proof --------------------------------------------------

_ACCESS_MODULE = Path("app/modules/retrieval/entity_permissions.py")
# Jobs with no asker that may read record facts; each stores or checks access another way.
_SYSTEM_JOB_CALLERS = frozenset({Path("app/modules/record_index/backfill.py")})
# Provider methods that return record facts; each takes ``admitted`` and no bare ids.
_FACT_METHODS = frozenset({"get_record_query_rows", "count_record_query_rows"})
_FACT_CALLER_DIRS = (Path("app/modules/retrieval/record_query"), Path("app/agents/actions/knowledge_graph"))
_GRANT_TERMS = ("PERMISSION", "INHERIT_PERMISSIONS", "grantedIds", "kh_")
_FRAGMENTS = _APP / "services" / "graph_db" / "common" / "record_query_fragments.py"


def _called_name(node: ast.Call) -> str | None:
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _permission_breaks(source: str, path: Path) -> list[str]:
    """Mints of the proof outside the access module, system-job proofs outside the allowlist, and fact reads
    without the proof under the record query and the knowledge-graph tools."""
    found = []
    fact_caller = any(path.is_relative_to(d) for d in _FACT_CALLER_DIRS) or path in _SYSTEM_JOB_CALLERS
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = _called_name(node)
        if name == "AdmittedIds" and path != _ACCESS_MODULE:
            found.append(f"{node.lineno}: AdmittedIds built outside the access module")
        elif name == "for_system_job" and path not in _SYSTEM_JOB_CALLERS | {_ACCESS_MODULE}:
            found.append(f"{node.lineno}: for_system_job outside the allowlist")
        elif name in _FACT_METHODS and fact_caller and not any(k.arg == "admitted" for k in node.keywords):
            found.append(f"{node.lineno}: {name} without admitted")
    return found


def _app_sources() -> list[Path]:
    root = _APP.parent
    return sorted(p.relative_to(root) for p in _APP.rglob("*.py"))


def test_record_facts_are_read_only_with_the_access_check_proof() -> None:
    root = _APP.parent
    breaks = {}
    for p in _app_sources():
        text = (root / p).read_text(encoding="utf-8-sig")
        # Only a file that names one of them can break the rule; parsing the rest is wasted time.
        if any(n in text for n in ("AdmittedIds", "for_system_job", *_FACT_METHODS)) and (
                b := _permission_breaks(text, p)):
            breaks[str(p)] = b
    assert breaks == {}


def test_the_permission_check_catches_planted_breaks() -> None:
    planted = ("proof = AdmittedIds('o', 'u', ('r1',))\n"
               "job = AdmittedIds.for_system_job('o', ['r1'])\n"
               "rows = await graph.get_record_query_rows('o', record_ids=['r1'], pushdown={})\n"
               "ok = await graph.get_record_query_rows('o', admitted=proof, pushdown={})\n")
    assert _permission_breaks(planted, Path("app/modules/retrieval/record_query/engine.py")) == [
        "1: AdmittedIds built outside the access module", "2: for_system_job outside the allowlist",
        "3: get_record_query_rows without admitted",
    ]
    assert _permission_breaks(planted.splitlines()[1], Path("app/modules/record_index/backfill.py")) == []


def test_the_fragment_builders_spell_no_grant_rule() -> None:
    # Access is decided by the access check alone; a second copy of its rule in a fragment is a second place to err.
    text = _FRAGMENTS.read_text()
    assert [t for t in _GRANT_TERMS if t in text] == []


def test_the_proof_cannot_be_built_by_hand() -> None:
    with pytest.raises(TypeError, match="built only by"):
        AdmittedIds("o", "u", ("r1",))


def test_a_narrowed_or_merged_proof_stays_one_asker_in_one_org() -> None:
    proof = AdmittedIds.for_system_job("o", ["a", "b", "a", ""])
    assert proof.ids == ("a", "b") and proof.user_key is None
    assert proof.restrict(["b", "z", "a"]).ids == ("b", "a")
    assert proof.merged(AdmittedIds.for_system_job("o", ["c"])).ids == ("a", "b", "c")
    with pytest.raises(ValueError, match="another asker or org"):
        proof.merged(AdmittedIds.for_system_job("other", ["c"]))
    with pytest.raises(ValueError, match="another org"):
        proof.check_org("other")


@pytest.mark.parametrize("read", sorted(_FACT_METHODS))
@pytest.mark.parametrize("store", ["neo4j", "arango", "postgres"])
async def test_no_store_reads_records_admitted_in_another_org(store: str, read: str) -> None:
    """Refused before a statement is sent."""
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    sent = MagicMock()
    if store == "postgres":
        provider = PostgresGraphProvider(MagicMock(), sent)
    else:
        provider = object.__new__(Neo4jProvider if store == "neo4j" else ArangoHTTPProvider)
        provider.client = provider.http_client = sent
        provider.logger = MagicMock()
    more = {"fields": RowFields((("recordType", "recordType"),))} if read == "count_record_query_rows" else {}
    with for_org("org-1", job="a test"), pytest.raises(ValueError, match="another org"):
        await getattr(provider, read)("org-1", admitted=AdmittedIds.for_system_job("org-2", ["r1"]), pushdown={}, **more)
    assert not sent.mock_calls


async def test_admit_keeps_what_the_check_admits_in_order_and_raises_as_it_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    async def admitted(graph: object, context: object, ids: list[str]) -> frozenset[str]:
        calls.append(list(ids))
        return frozenset({"b", "c"})

    context = SimpleNamespace(org_id="o", user_key="u")
    monkeypatch.setattr(entity_permissions, "admitted_node_ids", admitted)
    proof = await admit(object(), context, ["c", "a", "b", "c", ""])
    assert (proof.org_id, proof.user_key, proof.ids) == ("o", "u", ("c", "b"))
    assert calls == [["c", "a", "b"]]
    assert (await admit(object(), context, [])).ids == () and len(calls) == 1

    async def down(graph: object, context: object, ids: list[str]) -> frozenset[str]:
        raise EntityAccessError("Entity access check failed")

    monkeypatch.setattr(entity_permissions, "admitted_node_ids", down)
    with pytest.raises(EntityAccessError):
        await admit(object(), context, ["a"])


@pytest.mark.parametrize("provider", ["neo4j", "arango", "postgres"])
async def test_a_row_read_refuses_a_proof_of_another_org(provider: str) -> None:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    cls = {"neo4j": Neo4jProvider, "arango": ArangoHTTPProvider, "postgres": PostgresGraphProvider}[provider]
    with for_org("org-a", job="test"), pytest.raises(ValueError, match="another org"):
        await cls.get_record_query_rows(MagicMock(), "org-a", admitted=AdmittedIds.for_system_job("org-b", ["r1"]),
                                        pushdown={})


# --- store fragment builders ----------------------------------------------------------------------------------------


def test_every_dialect_has_a_builder_behind_the_protocol() -> None:
    assert set(fragments.FRAGMENTS) == set(fragments.Dialect)
    for dialect, builder in fragments.FRAGMENTS.items():
        assert isinstance(builder, fragments.RecordQueryFragments)
        assert builder.dialect is dialect
        assert fragments.fragments_for(dialect.value) is builder


def test_key_fragments_build_the_text_the_providers_use_today() -> None:
    cypher, aql, sql = (fragments.fragments_for(d) for d in fragments.Dialect)
    assert cypher.live_record("rec") == cypher_live_record("rec")
    assert aql.live_record("r") == aql_live_record("r")
    assert sql.live_record("n") == sql_live_record("n")


@pytest.mark.parametrize("dialect", list(fragments.Dialect))
def test_every_fragment_has_a_kind_and_every_fact_fragment_requires_the_proof(dialect: fragments.Dialect) -> None:
    builder = fragments.fragments_for(dialect)
    methods = sorted(n for n, m in inspect.getmembers(type(builder), inspect.isfunction) if not n.startswith("_"))
    assert methods == sorted(builder.KINDS)
    for name, kind in builder.KINDS.items():
        admitted = inspect.signature(getattr(builder, name)).parameters.get("admitted")
        if kind is fragments.FragmentKind.KEYS:
            assert admitted is None, f"{name} is a key fragment and reads no facts"
            continue
        assert admitted is not None, f"{name} reads facts without the proof"
        assert admitted.kind is inspect.Parameter.KEYWORD_ONLY and admitted.default is inspect.Parameter.empty


@pytest.mark.parametrize("dialect", list(fragments.Dialect))
def test_a_fact_fragment_binds_only_the_admitted_ids(dialect: fragments.Dialect) -> None:
    builder = fragments.fragments_for(dialect)
    scope = builder.admitted_records("rec", "$2" if dialect is fragments.Dialect.SQL else "ids",
                                     admitted=AdmittedIds.for_system_job("o", ["r1", "r2"]))
    assert list(scope.params.values()) == [["r1", "r2"]]
    with pytest.raises(TypeError, match="AdmittedIds"):
        builder.admitted_records("rec", "ids", admitted=("r1", "r2"))  # type: ignore[arg-type]


@pytest.mark.parametrize("dialect", list(fragments.Dialect))
@pytest.mark.parametrize("alias", ["rec) DETACH DELETE rec //", "rec id", "1rec", ""])
def test_a_fragment_writes_only_a_plain_identifier_into_its_statement(dialect: fragments.Dialect, alias: str) -> None:
    builder = fragments.fragments_for(dialect)
    param = "$2" if dialect is fragments.Dialect.SQL else "ids"
    proof = AdmittedIds.for_system_job("o", ["r1"])
    with pytest.raises(ValueError, match="plain identifier"):
        builder.live_record(alias)
    with pytest.raises(ValueError, match="plain identifier"):
        builder.admitted_records(alias, param, admitted=proof)
    with pytest.raises(ValueError, match="plain identifier"):
        builder.admitted_records("rec", "ids}) DETACH DELETE r //", admitted=proof)
    with pytest.raises(ValueError, match="plain identifier"):
        builder.stamp_current(alias, param)
    with pytest.raises(ValueError, match="plain identifier"):
        builder.stamp_current("rec", "p}) DETACH DELETE r //")


def test_the_cypher_fact_fragment_binds_each_admitted_record() -> None:
    scope = fragments.fragments_for(fragments.Dialect.CYPHER).admitted_records(
        "rec", "ids", admitted=AdmittedIds.for_system_job("o", ["r1"]))
    assert scope.text == "UNWIND $ids AS rec_id WITH DISTINCT rec_id MATCH (rec:Record {id: rec_id})"


def test_the_fragment_builders_build_no_statement_the_security_gate_rejects() -> None:
    import yaml

    rules = yaml.safe_load((_APP.parent.parent.parent / "scripts/security/semgrep/injection.yml").read_text())["rules"]
    rule = next(r for r in rules if r["id"] == "pipeshub-cypher-fstring")
    pattern = re.compile(rule["pattern-either"][0]["pattern-regex"])
    assert not pattern.search(_FRAGMENTS.read_text())
