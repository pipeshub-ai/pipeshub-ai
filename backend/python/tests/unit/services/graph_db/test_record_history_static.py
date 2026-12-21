"""Static checks of the record history store.

- Every Neo4j and ArangoDB statement that removes a record and logs it also removes the record's history document in the
  same statement: a history document never outlives its record. (PostgreSQL's foreign key cascades.)
- Only the history module, the providers, the purge and sweep paths and the migration name the history store: a reader
  reaches a history through ``read_histories`` with the records it may already see, never by listing the store.
- Capture ships off.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.modules.attributes import history

APP = Path(__file__).resolve().parents[4] / "app"
NEO4J = APP / "services/graph_db/neo4j/neo4j_provider.py"
ARANGO = APP / "services/graph_db/arango/arango_http_provider.py"

#: The files that may name the history store, its methods or its label.
ALLOWED = {
    "connectors/services/history_sweep.py",
    "modules/attributes/history.py",
    "services/graph_db/record_history.py",
    "services/graph_db/neo4j/neo4j_provider.py",
    "services/graph_db/interface/graph_db_provider.py",
    "services/graph_db/common/org_delete.py",
    "services/graph_db/postgres/record_history.py",
    "services/graph_db/postgres/provider.py",
    "services/graph_db/arango/arango_http_provider.py",
}
_STORE = re.compile(r"\b(read_record_histories|cas_record_histories|list_history_holders|RecordHistory|recordHistory|record_history)\b")


def _args(source: str, helper: str) -> list[str]:
    return re.findall(rf"\b{helper}\(\s*([^)]*?)\s*\)", source)


def _strip_definitions(source: str, *helpers: str) -> str:
    for helper in helpers:
        source = re.sub(rf"^def {helper}\(.*?$", "", source, flags=re.M)
    return source


def test_every_logged_neo4j_delete_takes_the_history() -> None:
    source = _strip_definitions(NEO4J.read_text(), "_cypher_log_deletion", "_cypher_history_goes_with")
    logged = _args(source, "_cypher_log_deletion")
    assert len(logged) >= 15
    assert sorted(_args(source, "_cypher_history_goes_with")) == sorted(logged)
    # each removal sits right before its log, in the same statement
    for match in re.finditer(r"\b_cypher_log_deletion\(\s*([^)]*?)\s*\)", source):
        before = source[max(0, match.start() - 200):match.start()]
        assert f"_cypher_history_goes_with({match.group(1)})" in before, source[match.start() - 200:match.end()]


def test_every_logged_arango_remove_takes_the_history() -> None:
    source = _strip_definitions(ARANGO.read_text(), "_aql_log_removed", "_aql_history_removed")
    sites = list(re.finditer(r"\b_aql_log_removed\(\s*([^)]*?)\s*\)", source))
    assert len(sites) >= 10
    for match in sites:
        before = source[max(0, match.start() - 200):match.start()]
        assert f"_aql_history_removed({match.group(1)})" in before, source[match.start() - 200:match.end()]


def test_only_the_store_paths_name_the_history_store() -> None:
    named = sorted(str(p.relative_to(APP)) for p in APP.rglob("*.py") if _STORE.search(p.read_text(errors="ignore")))
    assert sorted(set(named) - ALLOWED) == []
    assert sorted(ALLOWED - set(named)) == [], "an allowlisted file no longer names the store: drop it"


def test_capture_ships_off() -> None:
    assert history.HISTORY_CAPTURE is False


#: Methods that remove records with the history helper and owe no second pass, with why.
_NO_PASS = {
    # it refuses the records collection ("records are deleted with their type documents")
    "delete_node_if_match",
}


def _arango_methods() -> dict[str, str]:
    source = ARANGO.read_text()
    starts = list(re.finditer(r"^    (?:async )?def (\w+)\(", source, flags=re.M))
    return {m.group(1): source[m.start():(starts[i + 1].start() if i + 1 < len(starts) else len(source))]
            for i, m in enumerate(starts)}


def test_every_arango_delete_of_records_by_key_runs_the_history_pass_after_its_commit() -> None:
    methods = _arango_methods()
    removing = {name for name, body in methods.items()
                if re.search(r"_aql_history_removed\(\s*(collection|CollectionNames\.RECORDS\.value)\s*\)", body)}
    assert len(removing) >= 7
    missing = sorted(name for name in removing - _NO_PASS if "_after_record_delete(" not in methods[name])
    assert missing == [], f"these delete records without the second history pass: {missing}"
    # the pass a caller's transaction owes runs at the provider's commit, and goes with its rollback
    assert "_histories_owed" in methods["commit_transaction"] and "_remove_histories_left" in methods["commit_transaction"]
    assert "_histories_owed" in methods["rollback_transaction"]
    # a commit made outside commit_transaction would skip it
    assert re.findall(r"http_client\.commit_transaction\(", ARANGO.read_text()) == ["http_client.commit_transaction("]


def test_no_sweep_removes_a_history_for_a_missing_org_or_app() -> None:
    for path in (NEO4J, ARANGO, APP / "services/graph_db/postgres/record_history.py"):
        body = path.read_text().split("async def sweep_record_histories", 1)[1].split("\n    async def ", 1)[0]
        assert not re.search(r"ORGS|organizations|orgGone|:App\b|APPS|'apps'|@@apps", body), path.name


_SET_CLAUSE = re.compile(r"\b(?:SET|REMOVE)\b([^\n)]*)")
_MAP = re.compile(r"\{([^{}]*)\}")


def _clauses(text: str) -> list[set[str]]:
    """For each SET or REMOVE clause and each property map of ``text`` that writes ``hBin`` or ``hrev``: which of the two."""
    out = [{p for p in ("hBin", "hrev") if re.search(rf"\.{p}\s*(=(?!=)|,|$)", c)} for c in _SET_CLAUSE.findall(text)]
    out += [{p for p in ("hBin", "hrev") if re.search(rf"\b{p}\s*:", m)} for m in _MAP.findall(text)]
    return [c for c in out if c]


def _pair_writers(source: str) -> list[tuple[str, list[set[str]]]]:
    """Each string or f-string in ``source`` that writes ``hBin`` or ``hrev``, with what each of its writing clauses writes."""
    import ast

    tree = ast.parse(source)
    pieces = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in pieces:
            text = node.value
        else:
            continue
        clauses = _clauses(text)
        if clauses:
            out.append((text, clauses))
    return out


def test_a_planted_second_writer_or_a_half_write_is_caught() -> None:
    one = 'q = """MATCH (h) SET h.hBin = row.d, h.hrev = h.hrev + 1 CREATE (:H {recordId: row.id, hBin: row.d, hrev: 1})"""\n'
    assert [c for _, c in _pair_writers(one)] == [[{"hBin", "hrev"}, {"hBin", "hrev"}]]
    assert [c for _, c in _pair_writers(one + 'p = "MATCH (h) SET h.hBin = $b"\n')] == [[{"hBin", "hrev"}, {"hBin", "hrev"}], [{"hBin"}]]
    half = 'q = "MATCH (h) SET h.hBin = row.d, h.bytes = row.b CREATE (:H {hBin: row.d, hrev: 1})"\n'
    assert [c for _, c in _pair_writers(half)] == [[{"hBin"}, {"hBin", "hrev"}]]
    assert _pair_writers('r = "MATCH (h) WHERE h.hrev = $e RETURN h.hBin"\n') == []


def test_exactly_one_neo4j_statement_writes_the_history_pair_and_it_writes_both() -> None:
    """A write of one without the other is refused, re-read at the same revision, and reported as a gone record for ever: the
    living record's events would be dropped with no error."""
    writers = _pair_writers(NEO4J.read_text())
    assert len(writers) == 1, f"{len(writers)} Neo4j statements write hBin or hrev: {[t[:120] for t, _ in writers]}"
    assert all(c == {"hBin", "hrev"} for c in writers[0][1]), f"a clause writes one of the pair alone: {writers[0][1]}"
