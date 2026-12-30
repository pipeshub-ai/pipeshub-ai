"""Row security and indexes: a statement that filters an org table by a key one of its indexes holds must not read the org instead.

Under row-level security PostgreSQL applies the table's policy before any condition of the statement that calls a function not
marked safe to see rows the policy hides (``pg_proc.proleakproof``), and such a condition cannot be an index condition: it is
checked on every row the policy admits. Equality and range comparisons of plain text, integer, boolean, uuid and timestamp columns
are marked safe; ``->>``, ``lower()``, ``||``, casts, ``@>``, ``&&``, ``LIKE`` and the jsonb and array operators are not. So
``doc->>'connectorId' = $2`` on graph.nodes, or ``attachments @> ...`` on conversation.chat_messages, reads every row of the org (or
of its collection) as a service role, even though an index holds that key. The fix is a vetted read (a function owned by a role
whose policy is the function's own org check) or a condition on a plain column.

The test asks PostgreSQL, not a list of operators. Every tagged statement of the Python services and the Node API is planned
(``EXPLAIN (GENERIC_PLAN)``, no data needed) as a service role with sequential reads only, so each read of a table shows all of its
own conditions as its filter, whatever the statistics. Each condition is then held against the table's indexes in the catalog: it
matches an index whose first key past org_id and coll is the condition's left side, whose operator class serves its operator, and
whose predicate the statement's conditions state. A matched condition is usable under row security when the operator and every
function of the key are marked safe (as the running version marks them). A read of a row-security table is
a finding when it has a matched condition that is not usable and none that is. The statements found when this test was written are
listed in ``row_security_index_use.json``: some are the fallback a vetted read hands what it refuses (an over-long argument), the
rest still read the org. The list holds, for each tag and table, how many of the tag's texts read that table past an index (a tag
can name several texts). It only shrinks: a count above the list fails, and so does one below it (lower the list).

Limits: statements built at run time (f-strings, ``${...}``, ``@{...}`` other than ``SHARED_CONDITIONS`` and ``TYPED``) and ones the planner
cannot type without values are not planned; a condition that joins two tables, an OR of conditions and a predicate the statement implies without stating it are not judged. Needs
a migrated database and PG_ADMIN_URL (a superuser, to plan as each role).
"""
from __future__ import annotations

import ast
import functools
import json
import os
import re
from pathlib import Path

import asyncpg
import pytest

from tests.support.require_service import missing

pytestmark = pytest.mark.integration

PY = Path(__file__).resolve().parents[4]
APPS = (PY / "app", PY.parent / "nodejs" / "apps" / "src")
LISTED = Path(__file__).with_name("row_security_index_use.json")
# Service roles under the org policy; a statement is planned as the first one allowed to run it (every one has the same policy).
ROLES = ("pipeshub_connectors", "pipeshub_query", "pipeshub_indexing", "pipeshub_node", "pipeshub_kv")
TAG = re.compile(r"/\*\s*pipeshub:([A-Za-z0-9_.]+)\s*\*/")
# The conditions the statements of the chat search share, as ``@{NAME}``: the constant of ``conversation/`` each stands for.
SHARED_CONDITIONS = {"NAMED": "NAMED_OR_OWNERS", "NAMED_OR_OWNERS": "NAMED_OR_OWNERS", "NOT_OTHERS_TURN": "NOT_OTHERS_TURN"}
# ``@{TYPED}`` is built at run time (``TYPED_WORDS``): a stand-in that reads the same column. No index holds either.
TYPED_WORDS = "CASE WHEN m.content ~ '^Slack thread context:' THEN '' ELSE m.content END"
CONVERSATION = APPS[1] / "libs" / "repositories" / "conversation"
MIN_PLANNED = 1000          # far fewer means the harvest broke, not that the code got better
ORG = "0" * 24
OPS = (" = ANY ", " <> ", " <= ", " >= ", " = ", " < ", " > ", " @> ", " <@ ", " && ", " ~~* ", " ~~ ", " !~~ ", " % ", " ?| ", " ?& ",
       " ? ", " @@ ", " IS NOT NULL", " IS NULL")
NODE_STRING = re.compile(r"""(['"])(/\*\s*pipeshub:(?:(?!\1)[^\\\n\r]|\\(?:\r\n|[\s\S]))*)\1""")
JS_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0",
              "\n": "", "\r": "", "\r\n": "", "\u2028": "", "\u2029": ""}      # an escaped line break continues the line
QUOTED = re.compile(r"'(?:[^']|'')*'")
ARRAY = re.compile(r"ARRAY\[((?:'(?:[^']|'')*'::(\w+)(?:, )?)+)\]")
LIKE_OPS = {"~~", "~~*", "!~~"}                      # only a trigram or pattern_ops index serves LIKE


@functools.cache       # parsing every source file takes 15 s or more; the tests share one harvest
def statements() -> dict[str, list[str]]:
    """Each distinct tagged SELECT, WITH, UPDATE or DELETE written as a constant, by tag (a tag can name several texts): Python string
    constants, and Node string and template literals (without ``${``)."""
    found: dict[str, dict[str, None]] = {}
    shared = shared_conditions()
    for root in APPS:
        for f in sorted(root.rglob("*.py" if root.name == "app" else "*.ts")):
            if re.search(r"\.(test|spec|itest)\.ts$", f.name):
                continue
            src = f.read_text(encoding="utf-8-sig")
            if f.suffix == ".py":
                texts = [n.value for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            else:
                texts = [m.group(1) for m in re.finditer(r"`(/\*\s*pipeshub:[^`]*)`", src) if "${" not in m.group(1)]
                texts += [js_string(m.group(2)) for m in NODE_STRING.finditer(src)]
            for raw in texts:
                text = re.sub(r"@\{([A-Z_]+)\}", lambda m: shared.get(m[1], m[0]), raw)
                tag = TAG.search(text)
                body = TAG.sub("", text).strip().lower()
                if tag and text.lstrip().startswith("/*") and body.startswith(("select", "with", "update", "delete")):
                    found.setdefault(tag.group(1), {})[text] = None
    return {tag: list(texts) for tag, texts in found.items()}


def shared_conditions() -> dict[str, str]:
    """The text of each ``SHARED_CONDITIONS`` marker, from the constants of the conversation store."""
    src = "\n".join(f.read_text(encoding="utf-8") for f in sorted(CONVERSATION.rglob("*.ts")))
    constants = {m[1]: m[2] or m[3] for m in re.finditer(r"^(?:export )?const ([A-Z_]+) = (?:`([^`]*)`|'([^']*)');", src, re.M)}

    def text(name: str) -> str:
        return re.sub(r"\$\{([A-Z_]+)\}", lambda m: text(m[1]), constants[name])
    found = {marker: text(name) for marker, name in SHARED_CONDITIONS.items() if name in constants}
    return {**found, "TYPED": TYPED_WORDS} if "@{TYPED}" in src else found


def js_string(body: str) -> str:
    """The value of a quoted JavaScript string from its source text, by the EscapeSequence and LineContinuation rules of
    ECMA-262 (StringLiteral): the single-character escapes, ``\\0``, ``\\xHH``, ``\\uHHHH`` (a surrogate pair joins into one
    character, as ``\\u{H...}`` writes it) and ``\\u{H...}`` decode, an escaped line break is dropped, and any other escaped
    character stands for itself. Legacy octal escapes are left out: TypeScript refuses them."""
    def one(m: re.Match) -> str:
        code = m["x"] or m["u"] or m["braced"]
        return chr(int(code, 16)) if code else JS_ESCAPES.get(m["char"], m["char"])
    decoded = re.sub(r"\\(?:x(?P<x>[0-9a-fA-F]{2})|u(?P<u>[0-9a-fA-F]{4})|u\{(?P<braced>[0-9a-fA-F]+)\}|(?P<char>\r\n|[\s\S]))",
                     one, body)
    return decoded.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def norm(expr: str) -> str:
    """An expression as both EXPLAIN and pg_get_indexdef print it, without table aliases, parentheses or spaces, and a constant
    array in the one form (pg_get_expr prints ``ARRAY['a'::text]`` where EXPLAIN prints ``'{a}'::text[]``)."""
    expr = ARRAY.sub(lambda m: "'{%s}'::%s[]" % (",".join(re.findall(r"'((?:[^']|'')*)'::", m[1])), m[2]), expr)
    return re.sub(r"[()\s]", "", re.sub(r"\b[a-z_][a-z0-9_]*\.(?=[a-z_\"])", "", expr))


def masked(text: str) -> str:
    """``text`` with the inside of each string constant blanked, same length: what is quoted is neither grouping nor an operator."""
    return QUOTED.sub(lambda m: "'" + "_" * (len(m[0]) - 2) + "'", text)


def wrapped(text: str) -> bool:
    """Whether the whole of ``text`` sits inside one pair of parentheses."""
    depth = 0
    for i, ch in enumerate(masked(text)):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth == 0:
            return i == len(text) - 1 and i > 0
    return False


def conjuncts(cond: str) -> list[str]:
    """The top-level AND terms of a printed condition, each without the parentheses around it."""
    out, depth, start = [], 0, 0
    cond = unwrap(cond)
    bare = masked(cond)
    for i, ch in enumerate(bare):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth == 0 and bare.startswith(" AND ", i):
            out.append(cond[start:i])
            start = i + 5
    out.append(cond[start:])
    return [t for t in map(unwrap, out) if t]


def unwrap(text: str) -> str:
    """``text`` without the parentheses around the whole of it."""
    text = text.strip()
    while wrapped(text):
        text = text[1:-1].strip()
    return text


def split(clause: str) -> tuple[str, str] | None:
    """(left side, operator) of a comparison at the top level of ``clause``; None for an OR of terms, which no single index
    condition is."""
    depth, found = 0, None
    bare = masked(clause)
    for i, ch in enumerate(bare):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth == 0:
            if bare.startswith(" OR ", i):
                return None
            for op in OPS if found is None else ():
                if bare.startswith(op, i):
                    found = clause[:i], op
                    break
    return found


def qualifiers(clause: str) -> set[str]:
    """The names a printed condition qualifies columns with (its table aliases), outside its string constants."""
    return set(re.findall(r"\b([a-z_][a-z0-9_]*)\.(?=[a-z_\"])", masked(clause)))


def scans(node: dict) -> list[dict]:
    """Every node of a plan that reads a table: the table, its alias in the statement and its filter."""
    out = []
    if node.get("Relation Name") and node["Node Type"] != "ModifyTable":
        out.append({"rel": f'{node["Schema"]}.{node["Relation Name"]}', "alias": node.get("Alias", ""),
                    "filter": node.get("Filter", "")})
    for child in node.get("Plans", []):
        out += scans(child)
    return out


class Tables:
    """Row security and indexes of the tables plans read, from the catalog, once each."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self.conn, self.cache, self.ops = conn, {}, {}

    async def of(self, rel: str) -> list[dict] | None:
        """None for a table without row security, else each index as its first key past org_id and coll (normalised),
        whether that key's own expression is safe under row security, its operator class, and its predicate's terms."""
        if rel not in self.cache:
            rls = await self.conn.fetchval("""SELECT c.relrowsecurity FROM pg_class c
                WHERE c.oid = coalesce(pg_partition_root($1::regclass), $1::regclass)""", rel)
            rows = await self.conn.fetch("""SELECT x.indkey::int[] AS cols, x.indclass::oid[] AS classes,
                    array(SELECT pg_get_indexdef(x.indexrelid, k, true) FROM generate_series(1, x.indnkeyatts) k) AS keys,
                    x.indexprs::text AS exprs, pg_get_expr(x.indpred, x.indrelid, true) AS pred,
                    pg_get_indexdef(x.indexrelid) ~ '(trgm|pattern)_ops' AS likes
                FROM pg_index x WHERE x.indrelid = $1::regclass""", rel)
            self.cache[rel] = None if not rls else [i for r in rows if (i := await self._index(r))]
        return self.cache[rel]

    async def _index(self, r: asyncpg.Record) -> dict | None:
        exprs = iter(top_level_nodes(r["exprs"] or ""))
        for col, cls, key in zip(r["cols"], r["classes"], r["keys"], strict=False):
            expr = "" if col else next(exprs)
            if norm(key) in ("org_id", "coll"):
                continue
            # an expression is safe when every function it calls is marked so; a cast through text calls the types' I/O functions
            funcs = [int(f) for f in re.findall(r":(?:op)?funcid (\d+)", expr)]
            safe = "COERCEVIAIO" not in expr and await self.conn.fetchval(
                "SELECT coalesce(bool_and(proleakproof), true) FROM pg_proc WHERE oid = ANY($1::oid[])", funcs)
            return {"key": norm(key), "safe": safe, "opclass": cls, "likes": r["likes"],
                    "pred": [norm(p) for p in conjuncts(r["pred"])] if r["pred"] else []}
        return None

    async def operator(self, opclass: int, op: str) -> bool | None:
        """Whether the operator class serves ``op`` with a function marked safe (True), one not marked so (False), or not at all
        (None). The class's own type on both sides is the operator a condition on that column uses; the family's cross-type ones
        (timestamptz < date) only when there is none."""
        if (opclass, op) not in self.ops:
            self.ops[opclass, op] = await self.conn.fetchval("""SELECT (array_agg(p.proleakproof
                    ORDER BY (a.amoplefttype = c.opcintype AND a.amoprighttype = c.opcintype) DESC, p.proleakproof))[1]
                FROM pg_opclass c JOIN pg_amop a ON a.amopfamily = c.opcfamily
                JOIN pg_operator o ON o.oid = a.amopopr JOIN pg_proc p ON p.oid = o.oprcode
                WHERE c.oid = $1 AND o.oprname = $2""", opclass, op)
        return self.ops[opclass, op]


def top_level_nodes(tree: str) -> list[str]:
    """The top-level ``{...}`` nodes of a stored node list (pg_index.indexprs), one per expression column, in order."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(tree):
        if ch == "{":
            depth += 1
            start = i if depth == 1 else start
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append(tree[start:i + 1])
    return out


async def usable(tables: Tables, indexes: list[dict], clause: str, quals: set[str], alias: str) -> bool | None:
    """Whether an index of the table could serve ``clause`` for a role under row security (True), could serve it only for a role
    that bypasses it (False), or serves it for no one (None). EXPLAIN VERBOSE qualifies every column with its table's alias, so a
    right side that names ``alias`` reads the same row, and an index cannot be searched for that."""
    parts = split(clause)
    if not parts or alias in qualifiers(clause[len(parts[0]) + len(parts[1]):]):
        return None
    lhs, op = norm(parts[0]), parts[1].strip().removesuffix(" ANY")
    verdicts = []
    for index in indexes:
        if index["key"] != lhs or not all(p in quals for p in index["pred"]):
            continue
        if op in ("IS NULL", "IS NOT NULL"):
            served = True                       # a null test calls no function
        elif op in LIKE_OPS:
            served = False if index["likes"] else None
        else:
            served = await tables.operator(index["opclass"], op)
        if served is not None:
            verdicts.append(served and index["safe"])
    return any(verdicts) if verdicts else None


async def findings(conn: asyncpg.Connection, tables: Tables, sql: str) -> set[str] | None:
    """The row-security tables this statement reads past an index that holds one of its keys, or None when no service role can
    plan it. Judged from each read's own conditions and the catalog, not from the plan the planner would pick, so the answer does
    not move with the statistics of the database it runs on."""
    for role in ROLES:
        try:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {role}")
                # sequential reads only: then every condition of a read shows as its filter, none taken into an index or implied by
                # a partial index's predicate, whatever the statistics of the database would have the planner pick
                await conn.execute(
                    "SET LOCAL enable_indexscan = off; SET LOCAL enable_indexonlyscan = off; SET LOCAL enable_bitmapscan = off")
                await conn.execute(f"SELECT set_config('app.org_id', '{ORG}', true)")
                plan = json.loads(await conn.fetchval("SELECT pg_temp.plan($1)", sql))
                break
        except asyncpg.PostgresError:
            continue
    else:
        return None
    reads = scans(plan[0]["Plan"])
    out = set()
    for s in reads:
        indexes = await tables.of(s["rel"])
        if not indexes:
            continue
        # a condition that names another table is a join condition, which is not judged
        own = [c for c in conjuncts(s["filter"]) if qualifiers(c) <= {s["alias"]}] if s["filter"] else []
        quals = {norm(c) for c in own}
        verdicts = [await usable(tables, indexes, c, quals, s["alias"]) for c in own]
        if True in verdicts:
            continue                            # a safe condition an index serves bounds the read
        if False in verdicts:
            out.add(re.sub(r"_(h\d+|def|p\d+|y\d+m\d+)$", "", s["rel"]))
    return out


@pytest.mark.timeout(900)
async def test_no_new_statement_reads_an_org_table_past_an_index_row_security_keeps_it_from() -> None:
    if not os.environ.get("PG_ADMIN_URL"):
        missing("PG_ADMIN_URL is not set")
    conn = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await conn.execute("""CREATE FUNCTION pg_temp.plan(q text) RETURNS text LANGUAGE plpgsql AS $f$
            DECLARE j text; BEGIN EXECUTE 'EXPLAIN (GENERIC_PLAN, VERBOSE, FORMAT JSON) ' || q INTO j; RETURN j; END $f$""")
        tables, found, planned = Tables(conn), {}, 0
        for tag, texts in statements().items():
            for sql in texts:
                got = await findings(conn, tables, sql)
                if got is None:
                    continue
                planned += 1
                for rel in got:
                    found.setdefault(tag, {})[rel] = found.get(tag, {}).get(rel, 0) + 1
    finally:
        await conn.close()
    assert planned >= MIN_PLANNED, f"only {planned} statements were planned"
    new, gone = drift(found, json.loads(LISTED.read_text()))
    assert not new, ("these statements read an org table past an index row security keeps them from (use a vetted read or a plain "
                     f"column): {new}")
    assert not gone, f"these listed reads are gone: lower or remove them in {LISTED.name}: {gone}"


def drift(found: dict[str, dict[str, int]], listed: dict[str, dict[str, int]]) -> tuple[list[str], list[str]]:
    """The (tag, table) pairs found more often than listed, and those listed more often than found. A tag's texts are counted
    one by one, so a second text of a listed tag that starts reading past an index fails, and so does one that stops."""
    pairs = [(t, r) for d in (found, listed) for t in d for r in d[t]]
    counts = {(t, r): (found.get(t, {}).get(r, 0), listed.get(t, {}).get(r, 0)) for t, r in pairs}
    new = sorted(f"{t} on {r}: {f} > {n}" for (t, r), (f, n) in counts.items() if f > n)
    gone = sorted(f"{t} on {r}: {f} < {n}" for (t, r), (f, n) in counts.items() if f < n)
    return new, gone

def test_quoted_text_is_neither_grouping_nor_an_operator() -> None:
    cond = "((m.content ~~ '% OR (x'::text) AND (m.org_id = $1))"
    assert conjuncts(cond) == ["m.content ~~ '% OR (x'::text", "m.org_id = $1"]
    assert split(conjuncts(cond)[0]) == ("m.content", " ~~ ")
    assert split("(m.a = $1) OR (m.b = $2)") is None


class _Catalog:
    async def operator(self, opclass: int, op: str) -> bool:
        return True


async def test_a_comparison_with_the_same_row_is_no_index_bound() -> None:
    pkey = [{"key": "id", "safe": True, "opclass": 0, "likes": False, "pred": []}]
    assert await usable(_Catalog(), pkey, "n.id = $3", set(), "n") is True
    assert await usable(_Catalog(), pkey, "n.id = (n.doc ->> 'externalRecordId'::text)", set(), "n") is None


@pytest.mark.timeout(300)
def test_every_text_of_a_tag_and_quoted_node_statements_are_planned() -> None:
    found = statements()
    assert len(found["graph.get_waiting_split_page"]) == 3
    assert found["conversation.message_chat"][0].startswith("/* pipeshub:conversation.message_chat */ SELECT m.session_id")


@pytest.mark.timeout(300)
def test_the_chat_search_is_planned_with_the_conditions_its_statements_share() -> None:
    for tag in ("search_content", "content_candidate_words", "content_candidate_answers"):
        texts = statements()[f"conversation.{tag}"]
        assert texts and all("jsonb_array_elements" in t and "@{" not in t for t in texts), tag


# Each value is what Node 24 gives for the same literal.
JS_CASES = {
    r"SELECT 1\nFROM graph.nodes n\tWHERE n.id = \'x\'": "SELECT 1\nFROM graph.nodes n\tWHERE n.id = 'x'",
    r"SELECT\x20*\u0020FROM\u{20}graph.nodes": "SELECT * FROM graph.nodes",
    r"'\uD83D\uDE00' = '\u{1F600}'": "'\U0001F600' = '\U0001F600'",
    r"a\\b \$ \v\0\b\f\r": "a\\b $ \v\0\b\f\r",
    "SELECT 1 \\\nFROM x \\\r\nWHERE y": "SELECT 1 FROM x WHERE y",
    r"lone \uD83D": "lone \ud83d",
}


@pytest.mark.parametrize("source", JS_CASES)
def test_a_quoted_node_string_decodes_as_javascript_does(source: str) -> None:
    assert js_string(source) == JS_CASES[source]


def test_each_text_of_a_listed_tag_is_held_to_the_list() -> None:
    listed = {"graph.page": {"graph.nodes": 1}}
    assert drift({"graph.page": {"graph.nodes": 2}}, listed) == (["graph.page on graph.nodes: 2 > 1"], [])
    assert drift({}, listed) == ([], ["graph.page on graph.nodes: 0 < 1"])
    assert drift({"graph.page": {"graph.nodes": 1}}, listed) == ([], [])
