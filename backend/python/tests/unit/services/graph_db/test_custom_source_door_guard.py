"""Every query that weighs a connector's ``accessLimit`` decides who reaches it, so it also carries the door of custom sources
(``common/push_door.py``). A new query that compares ``accessLimit`` on its own fails here: use the store's "unlimited" or
"limit admits" helper.

An edition's overlay (``tests/edition_overlay.py``, ``access_limit_door.json``, section ``names_the_limit``) adds its own
reviewed functions, each with its reason, to the list here."""

from __future__ import annotations

import ast
import inspect
import json
import re
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.graph_db.arango import arango_http_provider as arango
from app.services.graph_db.common.push_door import door_value, is_custom_source
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.neo4j import neo4j_provider as neo4j
from app.services.graph_db.postgres import access, entity_access, identity, permissions
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.edition_overlay import OVERLAY_DIR, extended
from tests.permissions import custom_source_door as sweep
from tests.support.app_tree import may_contain_name, sources

ROOT = Path(access.__file__).parents[1]
#: ``accessLimit`` compared inside query text: Cypher, AQL and SQL over the stored document.
PREDICATE = re.compile(r"""(?:\.accessLimit|->>\s*'accessLimit')\s*(?P<op>IS\s+(?:NOT\s+)?NULL|[=!]=|=(?!=))""", re.IGNORECASE)
#: The helpers that build the test together with the door: the only places a bare "no limit" or a limit value may be compared.
HELPERS = {
    "_cypher_app_unlimited", "_cypher_unlimited_for_caller", "_cypher_links_count", "_cypher_org_limit_admits",
    "_cypher_limit_admits", "_aql_app_unlimited", "_aql_links_count", "_aql_org_limit_admits", "app_unlimited", "links_count",
    "org_limit_admits",
}
#: A part of two helpers that names the creator and holds no door itself: only those two may use it, and they add the door
#: (``test_only_the_helpers_with_the_door_use_the_creator_test``).
CREATOR_PARTS = {"_aql_creator_limit_admits": {"_aql_links_count", "_aql_limit_admits"},
                 "_creator_limit_admits": {"links_count", "limit_admits"}}
#: Comparisons that let nobody in: how many each function holds, and why. One more, or one less, fails.
BARE = {
    "arango/arango_http_provider.py::get_entity_access_context": (1, "picks the apps limited to ORG; its next filter asks the admits helper"),
    "neo4j/neo4j_provider.py::get_entity_access_context": (1, "picks the apps limited to ORG; the WHERE after the arms asks the admits helper"),
    "postgres/entity_access.py::go": (1, "picks the apps limited to ORG; the statement around the arms asks the admits helper"),
    "common/app_opens.py::aql_app_level": (1, "whether the app's model opens each record, asked of apps the gate let through"),
    "postgres/kg/drainer.py::<module>": (1, "which apps the stored stamps may not answer for; those are read from the graph, behind the gate"),
}
ADMITS = re.compile(r"limit_admits|LIMIT_ADMITS|_limit_keeps|LIMIT_KEEPS")


def bare_predicates(source: str) -> list[str]:
    """``<function>:<line>`` of every comparison of ``accessLimit`` that no door goes with. "Is limited" may stand alone only
    to pick candidates that the same function then asks an admits helper about."""
    lines = source.splitlines()
    spans = [(n.lineno, n.end_lineno or n.lineno, n.name) for n in ast.walk(ast.parse(source))
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    out = []
    for i, line in enumerate(lines, 1):
        for match in PREDICATE.finditer(line):
            if "``" in line or line.lstrip().startswith(("#", "//")):
                continue        # prose
            inside = [s for s in spans if s[0] <= i <= s[1]]
            start, end, name = max(inside, default=(1, len(lines), "<module>"))
            if name in HELPERS or name in CREATOR_PARTS:
                continue
            candidates = "NOT" in match["op"].upper() or match["op"] == "!="
            if candidates and ADMITS.search("\n".join(lines[start - 1:end])):
                continue
            if name == "<module>" and candidates and ADMITS.search("\n".join(lines[i - 1:i + 6])):
                continue
            out.append(f"{name}:{i}")
    return out


def test_no_query_weighs_the_access_limit_without_the_door() -> None:
    found = Counter(f"{p.relative_to(ROOT).as_posix()}::{bad.rsplit(':', 1)[0]}"
                    for p in ROOT.rglob("*.py") for bad in bare_predicates(p.read_text()))
    assert found == {name: count for name, (count, _) in BARE.items()}


def test_a_function_that_picks_limited_apps_asks_the_admits_helper() -> None:
    picks = [name.split("::") for name, (_, why) in BARE.items() if why.startswith("picks")]
    assert len(picks) == 3
    for path, name in picks:
        text = (ROOT / path).read_text()
        [body] = [ast.get_source_segment(text, n) for n in ast.walk(ast.parse(text))
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name and "accessLimit" in ast.unparse(n)]
        assert ADMITS.search(body), (path, name)


def creator_part_users(source: str) -> set[tuple[str, str]]:
    """``(part, function)`` of every use of a creator part, with ``<module>`` for one outside any function."""
    found: set[tuple[str, str]] = set()

    def walk(node: ast.AST, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        used = getattr(node, "id", None) or getattr(node, "attr", None)
        if isinstance(node, ast.alias):     # another name for it would hide its use
            used = node.name
        if used in CREATOR_PARTS:
            found.add((used, function))
        for child in ast.iter_child_nodes(node):
            walk(child, function)

    walk(ast.parse(source), "<module>")
    return found


def test_only_the_helpers_with_the_door_use_the_creator_test() -> None:
    found = set().union(*(creator_part_users(text) for _, text in sources() if may_contain_name(text, *CREATOR_PARTS)))
    assert found == {(part, user) for part, users in CREATOR_PARTS.items() for user in users}


@pytest.mark.parametrize(("source", "user"), [
    ('SQL = access_sql._creator_limit_admits("a", "u")', "<module>"),
    ('class Gate:\n    sql = _creator_limit_admits("a", "u")', "<module>"),
    ("from app.services.graph_db.postgres.access import _creator_limit_admits as mine", "<module>"),
    ('def gate():\n    return _creator_limit_admits("a", "u")', "gate"),
])
def test_a_use_of_the_creator_test_is_seen_wherever_it_stands(source: str, user: str) -> None:
    assert creator_part_users(source) == {("_creator_limit_admits", user)}


@pytest.mark.parametrize("line", [
    "WHERE app.accessLimit IS NULL", "FILTER app.accessLimit == null", "AND a.doc->>'accessLimit' IS NULL",
    "OR (app.accessLimit = 'ORG')", "WHERE app.accessLimit IS NOT NULL RETURN app",
])
def test_the_guard_sees_a_bare_comparison(line: str) -> None:
    assert bare_predicates(f'def q():\n    return """{line}"""\n') == ["q:2"]


APP = Path(__file__).parents[4] / "app"
_GRAPH = "services/graph_db"
_HELPER, _PICKS, _SHOWS, _WRITES = (
    "builds the test with the door", "picks limited apps, then asks an admits helper", "returns the stored value",
    "licence gate and limit bookkeeping: no reader is decided here")
#: Every function of ``app/`` that names ``accessLimit``, in any form, and why that needs no door of its own. A new one
#: fails until somebody has looked at it: a reader must weigh the door (a store helper, or the connector list that does).
NAMES_THE_LIMIT = {
    **dict.fromkeys(
        (f"{_GRAPH}/neo4j/neo4j_provider.py::{f}" for f in (
            "_cypher_app_unlimited", "_cypher_unlimited_for_caller", "_cypher_links_count", "_cypher_org_limit_admits",
            "_cypher_limit_admits")), _HELPER),
    **dict.fromkeys(
        (f"{_GRAPH}/arango/arango_http_provider.py::{f}" for f in (
            "_aql_app_unlimited", "_aql_links_count", "_aql_org_limit_admits")), _HELPER),
    **dict.fromkeys((f"{_GRAPH}/postgres/access.py::app_unlimited", f"{_GRAPH}/postgres/access.py::links_count",
                     f"{_GRAPH}/postgres/access.py::org_limit_admits", f"{_GRAPH}/postgres/permissions.py::<module>"), _HELPER),
    f"{_GRAPH}/arango/arango_http_provider.py::_aql_creator_limit_admits": "names the creator; both its users add the door (CREATOR_PARTS)",
    f"{_GRAPH}/postgres/access.py::_creator_limit_admits": "names the creator; both its users add the door (CREATOR_PARTS)",
    f"{_GRAPH}/common/app_opens.py::is_app_level":
        "whether each record is checked on its own in an app the reader is already in; CREATOR only takes away here",
    f"{_GRAPH}/common/app_opens.py::cypher_app_level": "is_app_level in Cypher, over apps the gate let through",
    f"{_GRAPH}/common/app_opens.py::aql_app_level": "is_app_level in AQL, over apps the gate let through",
    f"{_GRAPH}/postgres/access.py::accessible_rows":
        "reads it for app_opens, of the apps in gated_app_ids only, which the gate has weighed with the door",
    f"{_GRAPH}/postgres/permission_stamps.py::<module>":
        "app_opens in SQL for the stored stamp of a record; the stamp is used behind the gate and names no person",
    f"{_GRAPH}/postgres/kg/stampgraph.py::app": "reads it for app_opens when a stamp is worked out; no person is asked about",
    f"{_GRAPH}/postgres/kg/drainer.py::<module>":
        "finds apps whose stored model does not count under the limit, so that their stamps do not answer; no person is asked about",
    **dict.fromkeys((f"{_GRAPH}/neo4j/neo4j_provider.py::get_entity_access_context",
                     f"{_GRAPH}/arango/arango_http_provider.py::get_entity_access_context",
                     f"{_GRAPH}/postgres/entity_access.py::go"), _PICKS),
    **dict.fromkeys((f"{_GRAPH}/neo4j/neo4j_provider.py::_project_agents_toolsets_and_knowledge",
                     f"{_GRAPH}/postgres/identity.py::_project_agents_toolsets_and_knowledge",
                     f"{_GRAPH}/arango/arango_http_provider.py::get_agent",
                     f"{_GRAPH}/arango/arango_http_provider.py::get_all_agents",
                     "models/entities.py::from_db_document",
                     "connectors/core/registry/connector_registry.py::_build_connector_info"), _SHOWS),
    **dict.fromkeys(("connectors/core/base/data_processor/data_source_entities_processor.py::" + f for f in (
        "limit_unlicensed", "apply_licence_gate", "skips_permission_writes", "limit_after_skipped_writes",
        "get_access_limit")), _WRITES),
    **dict.fromkeys(("connectors/core/base/data_store/graph_data_store.py::set_app_access_limit",
                     "connectors/core/registry/connector_registry.py::_sync_org_with_database",
                     "connectors/core/registry/connector_registry.py::_limit_unlicensed_connectors",
                     "connectors/core/sync/licence_lift.py::_queue_org",
                     "connectors/core/sync/licence_lift.py::connector_states",
                     "schema/arango/documents.py::<module>"), _WRITES),
    "connectors/api/user_access_router.py::list_my_per_user_connectors": "per-user connector types only, never a custom source",
    "connectors/api/user_access_router.py::_refuse_outside_limit":
        "leaves the question out for an admin and where there is no limit, which is safe because _per_user_connector has refused "
        "every type that is not per-user; otherwise the person's own connector list answers, which weighs the door",
    "connectors/core/base/data_processor/data_source_entities_processor.py::_right_limited_model":
        "puts the stored model of a connector limited to CREATOR right; never touches NONE and decides no reader",
    "connectors/core/base/data_store/graph_data_store.py::set_app_model_under_limit":
        "writes the model while the limit is still the one the caller read; never the limit",
    "connectors/core/base/data_store/graph_data_store.py::_write_app_access":
        "the one conditional write of the limit: clears what was noted about a limit once it ends",
    "connectors/core/constants.py::<module>": "names of two fields that say why a limit was kept, for the connector's card",
    "connectors/core/registry/connector_registry.py::_shown_action_items":
        "shows on the connector's card, to whoever has the card already, why its limit was kept",
    "connectors/core/sync/first_sync_watch.py::_creator_reaches":
        "under CREATOR asks the creator's own app list, which weighs the door; only words the notification",
    "connectors/core/sync/first_sync_watch.py::_mark_ready":
        "who is told that a first sync is done: under CREATOR the creator alone. A custom source has no sync",
    "connectors/core/sync/full_sync_coverage.py::<module>": "name of a count kept while a sync runs; not the limit itself",
    "modules/graph_view/knowledge_reads.py::memberships":
        "names of the caller's own groups: asks gated_app_ids, which weighs the door, and takes a custom source that is not in "
        "it as closed; the limit only says which other connectors outside it are closed",
    "modules/agents/knowledge_scope.py::_for_everybody":
        "whether a source may be named on an agent without being in one's own list, where sources_not_open_to asks the list for a "
        "custom source all the same; in team_reach_grows True means that the owner or an admin is asked",
    "modules/agents/knowledge_scope.py::agents_that_can_use":
        "whether a delete warns about agents: a source that is closed for now counts as used by all of them; opens nothing",
    "modules/agents/knowledge_scope.py::connector_uses": "compares the limit before and after the check of a delete, to see a change",
    "modules/agents/knowledge_scope.py::service_account_knowledge": "of the connector list, which has applied the door",
    "modules/agents/knowledge_scope.py::with_current_limits": "copies the limit for _refused_sources",
    "modules/agents/knowledge_scope.py::hide_limited_names": "copies the limit for _refused_sources",
    "modules/agents/knowledge_scope.py::_refused_sources": "treats a custom source as limited and asks the connector list",
    "modules/agents/knowledge_scope.py::sources_not_open_to": "asks the connector list, which keeps the door for every role",
    "connectors/core/base/data_store/graph_data_store.py::close_app_until_checked":
        "writes NONE; reads the limit only to leave a source that is already closed as it is",
    "connectors/sources/custom_source/watch_task.py::_closed_without_reason":
        "counts sources closed with no reason stored, for an alert; no item is read and no reader decided",
    "connectors/core/base/data_store/graph_data_store.py::reopen_checked_app":
        "writes no limit; reads it only to lift the NONE that the check itself wrote",
    "connectors/core/base/data_store/graph_data_store.py::close_app_for_resync":
        "writes NONE with why; reads the limit only so that the write is over what it read",
    "connectors/core/base/data_store/graph_data_store.py::reopen_resynced_app":
        "lifts the NONE written for that resync and no other; decides no reader",
    "connectors/core/base/data_store/graph_data_store.py::_lift_none":
        "the one write of both liftings, conditional on the NONE and the marks its caller read",
    "connectors/sources/custom_source/connector.py::settle_sources":
        "start-up: chooses which limit to write for a source; decides no reader",
    "connectors/sources/custom_source/restore.py::_mark":
        "after a restore: reads the limit to know whether the closing is its own; decides no reader",
}


def names_the_limit(source: str) -> set[str]:
    """The functions of ``source`` with a string, docstrings aside, that says ``accessLimit``."""
    tree = ast.parse(source)
    docs = {
        id(n.body[0].value) for n in ast.walk(tree)
        if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and n.body and isinstance(n.body[0], ast.Expr)
    }
    found: set[str] = set()

    def walk(node: ast.AST, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "accessLimit" in node.value and id(node) not in docs:
            found.add(function)
        for child in ast.iter_child_nodes(node):
            walk(child, function)

    walk(tree, "<module>")
    return found


def reviewed(directory: Path = OVERLAY_DIR) -> dict[str, str]:
    """The list here with the overlay's entries, each of which says why."""
    entries = extended(NAMES_THE_LIMIT, "access_limit_door", "names_the_limit", directory)
    blank = sorted(name for name, why in entries.items() if not (isinstance(why, str) and why.strip()))
    assert not blank, f"no reason given for {blank}"
    return entries


def looked_at(found: set[str], entries: dict[str, str]) -> None:
    assert not found - set(entries), "weigh the door here (or say why not in NAMES_THE_LIMIT)"
    assert not set(entries) - found, f"gone: drop from the list {sorted(set(entries) - found)}"


def functions_naming_the_limit() -> set[str]:
    found = set()
    for path, text in sources():
        if "accessLimit" in text:
            found |= {f"{path.relative_to(APP).as_posix()}::{f}" for f in names_the_limit(text)}
    return found


def test_every_function_that_names_the_access_limit_has_been_looked_at() -> None:
    looked_at(functions_naming_the_limit(), reviewed())


_EXTRA = "extra/reader.py::read"


def _overlay(directory: Path, entries: dict[str, object]) -> Path:
    (directory / "access_limit_door.json").write_text(json.dumps({"names_the_limit": entries}), encoding="utf-8")
    return directory


def test_without_an_overlay_the_list_is_the_one_here(tmp_path: Path) -> None:
    assert reviewed(tmp_path) == NAMES_THE_LIMIT
    with pytest.raises(AssertionError, match="weigh the door"):
        looked_at({*NAMES_THE_LIMIT, _EXTRA}, reviewed(tmp_path))


def test_an_overlay_entry_with_its_reason_accepts_that_function(tmp_path: Path) -> None:
    looked_at({*NAMES_THE_LIMIT, _EXTRA}, reviewed(_overlay(tmp_path, {_EXTRA: "shows the limit; decides no reader"})))


@pytest.mark.parametrize("why", ["", "  ", None, True])
def test_an_overlay_entry_needs_a_reason(tmp_path: Path, why: object) -> None:
    with pytest.raises(AssertionError, match="no reason"):
        reviewed(_overlay(tmp_path, {_EXTRA: why}))


def test_an_overlay_entry_that_matches_no_function_fails(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="gone"):
        looked_at(set(NAMES_THE_LIMIT), reviewed(_overlay(tmp_path, {_EXTRA: "a reason"})))


def test_an_overlay_cannot_restate_an_entry_of_the_list_here(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="already has"):
        reviewed(_overlay(tmp_path, {next(iter(NAMES_THE_LIMIT)): "another reason"}))


@pytest.mark.parametrize("line", [
    'coalesce(app.accessLimit, "") = ""', "NOT_NULL(app.accessLimit)", "!app.accessLimit", "app.accessLimit <> 'CREATOR'",
    "app['accessLimit'] IS NULL", "NOT a.doc ? 'accessLimit'", "(a.doc->>'accessLimit') IS NOT DISTINCT FROM NULL",
])
def test_the_guard_sees_any_mention(line: str) -> None:
    assert names_the_limit(f"def q():\n    return {line!r}\n") == {"q"}
    assert names_the_limit('def q(a):\n    """accessLimit"""\n    return a.get("accessLimit") is None\n') == {"q"}


def test_the_helpers_carry_the_door() -> None:
    built = [
        neo4j._cypher_app_unlimited("a", "u"), neo4j._cypher_unlimited_for_caller("a"), neo4j._cypher_limit_admits("a", "u"),
        neo4j._cypher_links_count("a", "u"), neo4j._cypher_org_limit_admits("a", "u"),
        neo4j._cypher_access_limit_keeps("a"), neo4j._cypher_door_keeps("a"), identity._door_keeps("$4", "$1"), neo4j.Neo4jProvider._kh_gate_cypher(),
        arango._aql_app_unlimited("a", "u"), arango._aql_links_count("a", "u"), arango._aql_org_limit_admits("a", "u"),
        arango._aql_limit_admits("a", "u"),
        arango._aql_access_limit_filter(),
        arango.ArangoHTTPProvider._kh_gate_aql(), access.links_count("a", "$1", "$3", "$2"), access.org_limit_admits("a", "$1", "$2"),
        access.app_unlimited("a", "$1", "$2"), access.limit_admits("a", "$1", "$3", "$2"), identity._limit_keeps("$4", "$1"),
        permissions._GATE_SQL,
    ]
    assert all("pushOpenFor" in q and "CUSTOM SOURCE" in q for q in built)
    # CREATOR or ORG: each of the two arms has a door of its own.
    for either in (neo4j._cypher_limit_admits("a", "u"), arango._aql_limit_admits("a", "u"), access.limit_admits("a", "$1", "$3", "$2")):
        assert either.count("CUSTOM SOURCE") == 2, either
    assert entity_access      # its statement is built at call time; the store tests run it


def test_a_read_the_sweep_leaves_out_for_a_store_is_still_not_that_store_s_own() -> None:
    stores = {s.__name__: s for s in (neo4j.Neo4jProvider, arango.ArangoHTTPProvider, PostgresGraphProvider)}
    assert set(sweep.NOT_IN_STORE) <= set(stores)
    for store, reads in sweep.NOT_IN_STORE.items():
        for read, why in reads.items():
            assert read in sweep.READS and why
            assert getattr(stores[store], read) is getattr(IGraphDBProvider, read), f"{store}.{read} exists: sweep it"


def test_every_method_that_takes_a_user_is_swept_or_has_its_reason() -> None:
    known = set(sweep.READS) | set(sweep.NOT_SWEPT)
    assert not sweep.methods_that_take_a_user() - known, "ask it in sweep.READS, or say in sweep.NOT_SWEPT why not"
    assert not known - sweep.methods_that_take_a_user()


def test_the_methods_left_out_as_uncalled_have_no_caller() -> None:
    stores = APP / "services" / "graph_db"
    for path, text in sources():
        if stores not in path.parents:
            assert not [m for m in sweep.NO_CALLER if f".{m}(" in text], path


def test_no_caller_lists_a_record_group_or_hierarchy_for_a_person() -> None:
    """Why ``sweep.NOT_SWEPT`` may leave those two lists out."""
    lists = ("get_records_by_record_group", "get_records_by_parent_record")
    for path, text in sources():
        if "services/graph_db" in path.as_posix() or not may_contain_name(text, *lists):
            continue
        for call in ast.walk(ast.parse(text)):
            if isinstance(call, ast.Call) and getattr(call.func, "attr", "") in lists:
                named = {k.arg: k.value for k in call.keywords}
                person = named.get("user_key")
                assert len(call.args) <= 4 and (person is None or isinstance(person, ast.Constant) and person.value is None) \
                    or ast.unparse(person) == "user_key" and path.name == "event_service.py", (path, call.lineno)


#: Public methods that take a person and that only a store has: the sweep walks the interface, so it never asks them. Each
#: says why it needs no door, and ``test_a_store_s_own_method_is_reached_only_as_its_reason_says`` holds it to the reason.
_BY_DELETE_RECORD = ("a delete that asks the person's role on the record; reached only from delete_record, which routes by "
                     "the record's connector name and has no branch for a custom source")
STORE_ONLY = {
    # Removing it is a clean-up of its own; until then it may have no caller.
    "get_connector_instances_by_scope_and_user": "lists connectors, custom sources too, and checks neither the door nor the "
                                                 "organisation: it may not be called",
    "update_agent_permission": "writes roles on one agent after check_agent_permission says OWNER; names no source; no caller",
    "delete_knowledge_base_record": _BY_DELETE_RECORD,
    "delete_google_drive_record": _BY_DELETE_RECORD,
    "delete_gmail_record": _BY_DELETE_RECORD,
    "delete_outlook_record": _BY_DELETE_RECORD,
    "delete_local_fs_record": _BY_DELETE_RECORD,
}
_STORES = (neo4j.Neo4jProvider, arango.ArangoHTTPProvider, PostgresGraphProvider)


def store_only_methods_that_take_a_user(stores: tuple[type, ...] = _STORES) -> set[str]:
    return {
        name for store in stores for name, method in inspect.getmembers(store, inspect.isfunction)
        if not name.startswith("_") and not hasattr(IGraphDBProvider, name)
        and set(inspect.signature(method).parameters) & set(sweep.USER_PARAMETERS)
    }


def test_every_method_only_a_store_has_that_takes_a_user_says_why_it_needs_no_door() -> None:
    found = store_only_methods_that_take_a_user()
    assert not found - set(STORE_ONLY), "put it on the interface, where the sweep asks it, or say why in STORE_ONLY"
    assert not set(STORE_ONLY) - found, f"gone: drop from the list {sorted(set(STORE_ONLY) - found)}"


def test_the_guard_sees_a_reader_that_only_one_store_has() -> None:
    class OneStore(neo4j.Neo4jProvider):
        async def list_sources_of(self, user_id: str) -> list:
            return []

    assert store_only_methods_that_take_a_user((OneStore,)) - set(STORE_ONLY) == {"list_sources_of"}


def test_a_store_s_own_method_is_reached_only_as_its_reason_says() -> None:
    """Sees calls by name and names given whole as text (getattr).

    Accepted gap: a name written in pieces or with escapes inside a string is not seen. No file under app/ has one today."""
    callers: dict[str, set[str]] = {name: set() for name in STORE_ONLY}
    for _, text in sources():
        if not may_contain_name(text, *STORE_ONLY):
            continue
        for function in ast.walk(ast.parse(text)):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for call in ast.walk(function):
                    name = getattr(getattr(call, "func", None), "attr", "") if isinstance(call, ast.Call) else ""
                    if name in callers:
                        callers[name].add(function.name)
                    # A name given as text (getattr) is a call too; a log line's ``op`` is the method's own name.
                    if isinstance(call, ast.Constant) and call.value in callers and function.name != call.value:
                        callers[call.value].add(function.name)
    for name, reason in STORE_ONLY.items():
        allowed = {"delete_record"} if reason == _BY_DELETE_RECORD else set()
        assert callers[name] == allowed, f"{name} is called by {sorted(callers[name] - allowed)}: {reason}"
    router = inspect.getsource(arango.ArangoHTTPProvider.delete_record)
    assert "Unsupported connector" in router and "CUSTOM" not in router.upper()


def test_no_statement_keeps_a_placeholder() -> None:
    assert not re.findall(r"__[A-Z_]+__", permissions._GATE_SQL)


def test_door_value() -> None:
    assert door_value({"userId": "u", "pushOpenFor": "u", "pushOwnerAccount": "u", "pushOwnerLife": "1"}) == "u\x1fu\x1f1"
    for person in (None, {}, {"userId": "u"}, {"userId": "u", "pushOpenFor": ""}, {"userId": "u", "pushOpenFor": None},
                   {"userId": "u", "pushOpenFor": "v"}, {"userId": "", "pushOpenFor": ""}, {"userId": None, "pushOpenFor": None},
                   {"pushOpenFor": "u"}):
        assert door_value(person) == "", person
    assert is_custom_source("Custom Source") and is_custom_source("CUSTOM SOURCE")
    assert not is_custom_source("Custom") and not is_custom_source(None)


def _small_world(*records: tuple[str, str, str | None], model: str | None = None) -> SimpleNamespace:
    """Records (id, connector, virtual id) of the source S and of the connector O."""
    apps = [SimpleNamespace(id=i, connector=None, vrid=None, kind="app", model=m) for i, m in (("S", None), ("O", model))]
    return SimpleNamespace(nodes=[*apps, *(SimpleNamespace(id=i, connector=c, vrid=v, kind="record") for i, c, v in records)])


def _said(check: set[str] = frozenset(), search: set[str] = frozenset(), vrids: set[str] = frozenset(),
          copies: set[str] | None = None) -> dict[str, set[str]]:
    return {"check": set(check), "search": set(search), "search_vrids": set(vrids), "search_copies": set(search if copies is None else copies)}


def test_the_closed_door_comparison_notices_what_search_lost() -> None:
    """Also for a virtual id that a record of the closed source shares with a record the viewer still reads."""
    world = _small_world(("closed", "S", "both"), ("open", "O", "both"), ("alone", "O", None))
    twin = _said({"closed", "open", "alone"}, {"closed", "alone"}, {"both", "v-alone"}, {"closed", "open", "alone"})
    absent = _said({"open", "alone"}, {"open", "alone"}, {"both", "v-alone"})
    nothing = _said({"open", "alone"}, copies={"open", "alone"})

    assert sweep._closed_findings(world, {"S"}, absent, twin, absent) == []
    for exact in (True, False):
        assert "search_vrids: loses ['both', 'v-alone'], there without the source" in sweep._closed_findings(
            world, {"S"}, nothing, twin, absent, exact=exact)


def test_content_a_closed_source_shares_is_listed_as_without_the_source() -> None:
    """A store whose walks never reach the open copy lists the content through the source alone: closed, it lists it no more. One
    whose list is exact names every record the viewer may open, whatever its walks do without the source."""
    world = _small_world(("closed", "S", "both"), ("open", "O", "both"))
    twin = _said({"closed", "open"}, {"closed"}, {"both"})
    unlisted, listed = _said({"open"}), _said({"open"}, {"open"}, {"both"})

    assert sweep._closed_findings(world, {"S"}, unlisted, twin, unlisted, exact=False) == []
    assert sweep._closed_findings(world, {"S"}, unlisted, twin, unlisted) == [
        "search_vrids: leaves out ['both'], which the viewer may open"]
    assert "search_vrids: adds ['both'], not there without the source" in sweep._closed_findings(
        world, {"S"}, listed, twin, unlisted, exact=False)


@pytest.mark.parametrize("exact", [True, False])
def test_another_connector_s_record_that_only_the_closed_source_opens_is_a_finding(exact) -> None:
    """The world with the source as an ordinary connector has it too: only the world without the source shows it."""
    world = _small_world(("closed", "S", None), ("through", "O", None))
    twin = _said({"closed", "through"}, {"closed", "through"}, {"v-closed", "v-through"})
    listed, admitted = _said((), {"through"}, {"v-through"}), _said({"through"}, {"through"}, {"v-through"})

    found = sweep._closed_findings(world, {"S"}, listed, twin, _said(), exact=exact)
    assert "search: names ['through'], which the viewer may not read" in found
    assert "search: adds ['through'], not there without the source" in found
    assert "search_vrids: adds ['v-through'], not there without the source" in found
    assert "check: adds ['through'], not there without the source" in sweep._closed_findings(
        world, {"S"}, admitted, twin, _said(), exact=exact)


def test_a_world_without_its_source_names_nothing_of_it() -> None:
    for world in (sweep.link_world(None, None), *sweep.generated_worlds()):
        apps = sweep.source_apps(world)
        gone, rest = sweep.belonging(world, apps), sweep.without(world, apps)
        assert gone and {n.id for n in rest.nodes} == {n.id for n in world.nodes} - gone
        named = {p.id for n in rest.nodes for p in n.parents} | {i for n in rest.nodes for i in (*n.inherits, *n.belongs)}
        named |= {g.node for g in rest.grants} | {g.app for g in rest.gates} | {k.connector for k in rest.links}
        assert not named & gone and rest.principals == world.principals and rest.memberships == world.memberships


@pytest.mark.parametrize("model", [None, "APP_LEVEL"])
def test_a_name_the_viewer_may_not_read_is_excused_only_where_the_walks_reach_it_without_the_source(model) -> None:
    world = _small_world(("closed", "S", None), ("reached", "O", None), ("not_reached", "O", None), model=model)
    twin, absent = _said((), {"reached"}, copies={"closed", "reached", "not_reached"}), _said((), {"reached"})

    def found(name: str, *, exact: bool) -> list[str]:
        return sweep._closed_findings(world, {"S"}, _said((), {name}, copies={"reached"}), twin, absent, exact=exact)

    refused = "search: names ['{}'], which the viewer may not read"
    assert found("reached", exact=False) == ([] if model is None else [refused.format("reached")])
    assert found("reached", exact=True) == [refused.format("reached")]
    assert refused.format("not_reached") in found("not_reached", exact=False)
    assert found("closed", exact=False) == ["search: leaks ['closed']"]
