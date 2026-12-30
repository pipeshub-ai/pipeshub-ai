"""Migration SQL lint: ``python -m db.lint [file.sql ...]`` (default: every .sql under the module locations).

Rejects, per statement (comments and string/dollar-quoted bodies are not searched, except that
SECURITY DEFINER is looked for in function definitions):
  - DROP / RENAME / ALTER ... TYPE unless the paired .py revision sets ``min_code_epoch`` (a contract);
  - changes that break older code (a rollback runs it against the newer schema) unless the paired .py revision sets
    ``min_code_epoch`` or ``older_code_compatible = "<why older code still works>"``: ADD COLUMN ... NOT NULL without
    a default, SET NOT NULL, a new CHECK / FOREIGN KEY / UNIQUE / PRIMARY KEY (also NOT VALID) or unique index on an
    existing table, policy changes, ENABLE / FORCE ROW LEVEL SECURITY or kernel.apply_rls on an existing table, and
    CREATE OR REPLACE / DROP / ALTER FUNCTION on a function this file did not create (a vetted function is changed by
    dropping and re-creating it). A unique index built in a .py revision (ensure_index, ensure_partitioned_index) counts
    too, unless the paired .sql created the table. Not parsed: functions named only through a variable;
  - CREATE INDEX CONCURRENTLY written by hand (use lib.ddl.ensure_index);
  - CREATE INDEX on a table this file did not create (use ensure_index / ensure_partitioned_index);
  - ADD FOREIGN KEY / CHECK on an existing table without NOT VALID;
  - CREATE TABLE with an org_id column and no kernel.apply_rls for it in the same file;
  - GRANT ... TO PUBLIC and GRANT CREATE/ALL ON SCHEMA;
  - NOTIFY, LISTEN, pg_notify (channels are shared across orgs);
  - SECURITY DEFINER outside a ``vetted`` directory (generated function files are linted there too, and may
    GRANT CREATE ON SCHEMA to the schema's vetted role for their own transaction); BYPASSRLS; MATERIALIZED VIEW;
    ALTER DEFAULT PRIVILEGES.
Pure-Python revisions (no .sql) are not parsed by these rules. ``lint_revision`` reads every unreleased revision's .py for its index rules:
a blocking index build on a table the revision does not create, and a DROP INDEX or any SQL not constant text without ``min_code_epoch``.
Not covered: PG18-only syntax (guard with kernel.pg_major()).

Portable subset (``portable_ratchet``, every .sql and every revision's upgrade() SQL, DO and function bodies included): what a managed
PostgreSQL without a superuser refuses (ALTER SYSTEM, LOAD, tablespaces, COPY with a server file or PROGRAM, LEAKPROOF, event triggers,
untrusted languages, SUPERUSER/REPLICATION roles, superuser-only settings, privileges ON PARAMETER, CREATE EXTENSION other than
``IF NOT EXISTS`` of ``REVISION_EXTENSIONS``), what breaks behind a transaction pooler (session advisory locks), turning the runner's
lock_timeout or statement_timeout off, Squawk's rules (less ``SQUAWK_EXCLUDED``), and SQL that a revision's .py (``downgrade()`` too)
builds by formatting (``formatted-sql``: code scanners report it as injection). Findings already on main are counted in
``<location root>/portable-baseline.json``; a file with more findings of a rule than its count fails, and ``--update-baseline`` only lowers it.
"""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from db.locations import version_locations

_DOLLAR = re.compile(r"\$([A-Za-z_]*)\$")


def _dollar_at(sql: str, i: int) -> re.Match | None:
    """The dollar-quote tag that starts at ``sql[i]``, unless ``$`` there is part of an identifier (``foo$tag$`` is a name)."""
    return None if i and (sql[i - 1].isalnum() or sql[i - 1] in "_$") else _DOLLAR.match(sql, i)


def _string_end(sql: str, i: int) -> int:
    """The index after the quoted string that starts at ``sql[i]``: ``''`` is a quote inside it, and in an ``E'...'`` string a backslash
    escapes the next character, so ``\\'`` does not end it."""
    escapes = sql[i - 1:i] in ("e", "E") and not re.match(r"[\w$]", sql[i - 2:i - 1])
    j, n = i + 1, len(sql)
    while j < n:
        if escapes and sql[j] == "\\":
            j += 2
        elif sql[j] == "'" and sql[j + 1:j + 2] == "'":
            j += 2
        elif sql[j] == "'":
            return j + 1
        else:
            j += 1
    return n


def statements(sql: str) -> list[str]:
    """Split on ';'. A comment becomes a space (``DROP/**/INDEX`` is ``DROP INDEX``); quoted strings and dollar-quoted bodies are kept in the text."""
    out, buf, i, n = [], [], 0, len(sql)
    while i < n:
        c = sql[i]
        if sql.startswith("--", i):
            i = sql.find("\n", i)
            i = n if i < 0 else i
        elif sql.startswith("/*", i):
            i = sql.find("*/", i)
            i = n if i < 0 else i + 2
            buf.append(" ")
        elif c == "'":
            j = _string_end(sql, i)
            buf.append(sql[i:j])
            i = j
        elif c == "$" and (m := _dollar_at(sql, i)):
            end = sql.find(m.group(0), m.end())
            end = n if end < 0 else end + len(m.group(0))
            buf.append(sql[i:end])
            i = end
        elif c == ";":
            out.append("".join(buf).strip())
            buf = []
            i += 1
        else:
            buf.append(c)
            i += 1
    out.append("".join(buf).strip())
    return [s for s in out if s]


def _strip_bodies(stmt: str) -> str:
    return re.sub(r"(?<![\w$])\$([A-Za-z_]*)\$.*?\$\1\$", "$$", stmt, flags=re.S)


def _strip_literals(stmt: str) -> str:
    return re.sub(r"(?<![\w$])[Ee]'(?:[^'\\]|\\.|'')*'|'(?:[^']|'')*'", "''", stmt, flags=re.S)


_N = r'(?:"[^"]+"|[\w$]+)(?:\.(?:"[^"]+"|[\w$]+))?'          # a possibly schema-qualified, possibly quoted name
_KEYWORD = r"(?=ADD |DROP |ALTER |ENABLE |DISABLE |FORCE |NO |SET |VALIDATE |OWNER |RENAME |DETACH |ATTACH )"
_BREAKING = (r"^(?:ADD (?:COLUMN )?(?:IF NOT EXISTS )?\S+ .*\b(?:CHECK|REFERENCES)\b"
             r"|ADD (?:CONSTRAINT (?:\"[^\"]+\"|\S+) )?(?:CHECK|FOREIGN KEY|UNIQUE|PRIMARY KEY|EXCLUDE)\b"
             r"|ALTER (?:COLUMN )?(?:\"[^\"]+\"|\S+) (?:SET NOT NULL|DROP DEFAULT)"
             r"|DROP CONSTRAINT\b|DETACH PARTITION\b|(?:ENABLE|FORCE) ROW LEVEL SECURITY)")
_EXEC_CALLS = ("execute", "exec_driver_sql", "text")
_SQL_KWARGS = ("sqltext", "statement", "sql", "text")      # Alembic op.execute(sqltext), Connection.execute / exec_driver_sql(statement), text(text)


def _sql_arg(call: ast.Call) -> ast.expr:
    """The SQL argument of an execute / exec_driver_sql / text call, by position or keyword, ``text(...)`` unwrapped. A call whose SQL
    cannot be found (``**kw``, no argument) is returned itself: it is not constant text, so it fails closed."""
    a = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg in _SQL_KWARGS), None)
    if a is None:
        return call
    return _sql_arg(a) if isinstance(a, ast.Call) and _call_name(a.func) == "text" else a


def _key(name: str) -> str:
    return name.replace('"', "").lower()


def _module_assign(py_text: str, name: str) -> ast.expr | None:
    for n in ast.parse(py_text).body:
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets):
            return n.value
        if isinstance(n, ast.AnnAssign) and n.value is not None and isinstance(n.target, ast.Name) and n.target.id == name:
            return n.value
    return None


def _marked(py_text: str) -> bool:
    """A real ``min_code_epoch = <int > 0>`` or ``older_code_compatible = "<reason of 4+ words>"`` at module level."""
    mark = _module_assign(py_text, "min_code_epoch")
    if isinstance(mark, ast.Constant) and type(mark.value) is int and mark.value > 0:
        return True
    why = _module_assign(py_text, "older_code_compatible")
    return isinstance(why, ast.Constant) and isinstance(why.value, str) and len(why.value.split()) >= 4


def _contract(py_text: str) -> bool:
    mark = _module_assign(py_text, "min_code_epoch")
    return isinstance(mark, ast.Constant) and type(mark.value) is int and mark.value > 0


def _const_str(node: ast.expr, consts: dict[str, str] | None = None) -> str | None:
    """Constant text: a string literal, ``+`` of constant texts, a name in ``consts`` or an f-string of those; anything else is None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _const_str(node.left, consts), _const_str(node.right, consts)
        return None if a is None or b is None else a + b
    if isinstance(node, ast.Name) and consts and node.id in consts:
        return consts[node.id]
    if isinstance(node, ast.JoinedStr):                  # f"DROP FUNCTION {SIG}" of module constants, without conversion or format
        parts = [v.value if isinstance(v, ast.Constant) else
                 _const_str(v.value, consts) if isinstance(v, ast.FormattedValue) and v.conversion == -1 and v.format_spec is None else None
                 for v in node.values]
        return None if None in parts else "".join(parts)
    return None


def _module_consts(tree: ast.Module) -> dict[str, str]:
    """Names the module assigns once, to constant text, and that nothing else in the file binds (a parameter, a local, a loop, an import):
    a name with any other binding is not resolved, wherever it is used."""
    binds: dict[str, int] = {}
    for n in ast.walk(tree):
        names = ([n.id] if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) else
                 [a.arg for a in (*n.posonlyargs, *n.args, *n.kwonlyargs, n.vararg, n.kwarg) if a] if isinstance(n, ast.arguments) else
                 [(a.asname or a.name).split(".")[0] for a in n.names] if isinstance(n, (ast.Import, ast.ImportFrom)) else [])
        for name in names:
            binds[name] = binds.get(name, 0) + 1
    return {n.targets[0].id: v for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
            and binds.get(n.targets[0].id) == 1 and (v := _const_str(n.value)) is not None}


def _arg(call: ast.Call, i: int, kw: str) -> ast.expr | None:
    return call.args[i] if len(call.args) > i else next((k.value for k in call.keywords if k.arg == kw), None)


def _op_sql(name: str, call: ast.Call) -> str | None:
    """Alembic schema API call as SQL the rules understand; None when a name is not a constant."""
    def s(i: int, kw: str) -> str | None:
        n = _arg(call, i, kw)
        return None if n is None else _const_str(n)

    def table(i: int, schema_kw: str = "schema") -> str | None:
        t, sch = s(i, "table_name"), _arg(call, 99, schema_kw)
        if t is None or (sch is not None and _const_str(sch) is None):
            return None
        return f"{_const_str(sch)}.{t}" if sch is not None else t

    kws = {k.arg: k.value for k in call.keywords}
    if name == "create_check_constraint":
        t, n = table(1), s(0, "constraint_name")
        return t and n and f"ALTER TABLE {t} ADD CONSTRAINT {n} CHECK (true)"
    if name in ("create_unique_constraint", "create_primary_key"):
        t, n = table(1), s(0, "constraint_name")
        return t and n and f"ALTER TABLE {t} ADD CONSTRAINT {n} {'UNIQUE' if name == 'create_unique_constraint' else 'PRIMARY KEY'} (c)"
    if name == "create_foreign_key":
        sch = kws.get("source_schema")
        t, n = s(1, "source_table"), s(0, "constraint_name")
        if t is None or n is None or (sch is not None and _const_str(sch) is None):
            return None
        return f"ALTER TABLE {_const_str(sch) + '.' if sch is not None else ''}{t} ADD CONSTRAINT {n} FOREIGN KEY (c) REFERENCES r (c)"
    if name == "drop_constraint":
        t, n = table(1), s(0, "constraint_name")
        return t and n and f"ALTER TABLE {t} DROP CONSTRAINT {n}"
    if name == "alter_column":
        t, c = table(0), s(1, "column_name")
        if t is None or c is None:
            return None
        out = []
        if isinstance(kws.get("nullable"), ast.Constant) and kws["nullable"].value is False:
            out.append(f"ALTER TABLE {t} ALTER COLUMN {c} SET NOT NULL")
        if "server_default" in kws and isinstance(kws["server_default"], ast.Constant) and kws["server_default"].value is None:
            out.append(f"ALTER TABLE {t} ALTER COLUMN {c} DROP DEFAULT")
        if "new_column_name" in kws:
            out.append(f"ALTER TABLE {t} RENAME COLUMN {c} TO n")
        if "type_" in kws:
            out.append(f"ALTER TABLE {t} ALTER COLUMN {c} TYPE t")
        return ";".join(out)
    if name == "add_column":
        t, col = table(0), _arg(call, 1, "column")
        if t is None or not isinstance(col, ast.Call):
            return None
        ck = {k.arg: k.value for k in col.keywords}
        notnull = isinstance(ck.get("nullable"), ast.Constant) and ck["nullable"].value is False and not {"server_default", "default"} & ck.keys()
        return f"ALTER TABLE {t} ADD COLUMN c int{' NOT NULL' if notnull else ''}"
    if name == "drop_column":
        t = table(0)
        return t and f"ALTER TABLE {t} DROP COLUMN c"
    if name == "drop_table":
        t = table(0)
        return t and f"DROP TABLE {t}"
    if name == "rename_table":
        t = table(0)
        return t and f"ALTER TABLE {t} RENAME TO n"
    if name == "create_index":
        t = table(1)
        return t and ("CREATE UNIQUE INDEX" if isinstance(kws.get("unique"), ast.Constant) and kws["unique"].value is True else "CREATE INDEX") + f" i ON {t} (c)"
    if name == "drop_index":
        return "DROP INDEX i"
    return ""


_OP_API = ("create_check_constraint", "create_unique_constraint", "create_primary_key", "create_foreign_key", "drop_constraint",
           "alter_column", "add_column", "drop_column", "drop_table", "rename_table", "create_index", "drop_index")


def _call_name(f: ast.expr) -> str:
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Call) and getattr(f.func, "id", "") == "getattr" and len(f.args) > 1 and isinstance(f.args[1], ast.Constant):
        return str(f.args[1].value)            # getattr(op, "execute")(...)
    return ""



def _upgrade_sql(py_text: str, runtime: list[str] | None = None) -> tuple[list[str], bool]:
    """SQL a revision runs: string constants passed to execute / exec_driver_sql / text / ensure_index and Alembic's schema API
    calls, in ``upgrade()`` and every module function it calls (``downgrade()`` is not read). True when some argument is not a
    constant (not parsed: an f-string, a non-constant ``+``, a call, a name that is not a module constant); ``runtime`` collects the source
    of each such argument.
    shortcut: calls through objects other than module functions are not followed."""
    tree = ast.parse(py_text)
    body = tree.body
    funcs = {f.name: f for f in body if isinstance(f, ast.FunctionDef) and f.name != "downgrade"}
    consts = _module_consts(tree)                       # UPGRADE = """...""" passed by name
    sql, dynamic, seen, todo = [], False, set(), ["upgrade"] if "upgrade" in funcs else []
    while todo:
        fn = funcs[todo.pop()]
        if fn.name in seen:
            continue
        seen.add(fn.name)
        nodes = list(ast.walk(fn))
        alias = {t.id for n in nodes if isinstance(n, ast.Assign) and _call_name(n.value) in _EXEC_CALLS
                 for t in n.targets if isinstance(t, ast.Name)}                   # run = conn.exec_driver_sql
        for call in (n for n in nodes if isinstance(n, ast.Call)):
            name = _call_name(call.func)
            if name in funcs and isinstance(call.func, ast.Name):
                todo.append(name)
            if name in alias:
                name = "execute"
            if name == "ensure_index":
                args = call.args[2:3] or [k.value for k in call.keywords if k.arg == "ddl"]
            elif name in _EXEC_CALLS:
                args = [_sql_arg(call)]
            elif name in _OP_API:
                r = _op_sql(name, call)
                if r is None:
                    dynamic = True
                elif r:
                    sql.append(r)
                continue
            else:
                continue
            for a in args:
                v = _const_str(a, consts)
                if v is None:
                    dynamic = True
                    if runtime is not None:
                        runtime.append(ast.unparse(a))
                else:
                    sql.append(v)
    return sql, dynamic


def _earlier_tables(path: Path) -> set[str]:
    """Tables other revision files (this directory and every module location) create: a CREATE TABLE IF NOT EXISTS of one is a no-op."""
    found = set()
    for d in {path.parent, *map(Path, version_locations())}:
        for f in d.glob("*.sql"):
            if f.resolve() != path.resolve():
                found |= {_key(m.group(1)) for m in re.finditer(rf"CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF NOT EXISTS\s+)?({_N})", f.read_text(encoding="utf-8"), re.I)}
    return found


_CTRL = re.compile(r"^\s*(?:DECLARE\b.*?\bBEGIN\b|BEGIN\b|END(?:\s+IF|\s+LOOP)?\b|(?:ELS)?IF\b.*?\bTHEN\b|ELSE\b|LOOP\b|FOR\b.*?\bLOOP\b|PERFORM\b|EXCEPTION\b|WHEN\b.*?\bTHEN\b)\s*", re.I | re.S)


_DO_BODY = re.compile(r"\s*DO\b.*?\$([A-Za-z_]*)\$(.*)\$\1\$\s*$", re.S | re.I)


def _do_statements(stmt: str) -> list[str]:
    """The statements of a DO block's body, control words (IF ... THEN, PERFORM, BEGIN) removed."""
    m = _DO_BODY.match(stmt)
    return _body_statements(m.group(2)) if m else []


def _body_statements(body: str) -> list[str]:
    """The statements of a DO or routine body, control words (IF ... THEN, PERFORM, BEGIN) removed."""
    out = []
    for raw in statements(body):
        sub = raw
        while (c := _CTRL.match(sub)):
            sub = sub[c.end():]
        if sub.strip():
            out.append(sub.strip())
    return out


def _mask(stmt: str) -> tuple[str, list[str]]:
    """The statement with each quoted string as ``''`` and each dollar-quoted string as ``$<n>$``, its text at index n of the list."""
    out, bodies, i, n = [], [], 0, len(stmt)
    while i < n:
        c = stmt[i]
        if c == "'":
            out.append("''")
            i = _string_end(stmt, i)
        elif c == "$" and (m := _dollar_at(stmt, i)):
            end = stmt.find(m.group(0), m.end())
            end = n if end < 0 else end
            bodies.append(stmt[m.end():end])
            out.append(f"${len(bodies) - 1}$")
            i = end + len(m.group(0))
        else:
            out.append(c)
            i += 1
    return "".join(out), bodies


_ROUTINE = re.compile(rf"CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\s+({_N})", re.I)
_NOT_A_RUN = re.compile(r"(?:GRANT|REVOKE|COMMENT|(?:ALTER|DROP)\s+(?:FUNCTION|PROCEDURE|ROUTINE))\b", re.I)


def _code_body(stmt: str) -> tuple[bool, str | None]:
    """(whether PostgreSQL runs a body of this statement, that body). A DO's body is its one dollar-quoted string; a function's or procedure's
    is the dollar-quoted string after its top-level ``AS`` (parameter defaults and other parenthesised parts skipped). The body is None
    when it is not exactly that: a quoted string, BEGIN ATOMIC, ``AS 'file', 'symbol'``, or more than one candidate."""
    masked, bodies = _mask(stmt)
    if re.match(r"DO\b", masked, re.I):
        m = re.fullmatch(r"DO\s+(?:LANGUAGE\s+\w+\s+)?\$(\d+)\$(?:\s+LANGUAGE\s+\w+)?\s*", masked, re.I)
        return True, bodies[int(m.group(1))] if m else None
    if not _ROUTINE.match(masked):
        return False, None
    while (flat := re.sub(r"\([^()]*\)", "", masked)) != masked:        # the top level: no parameter list, defaults or RETURNS TABLE (...)
        masked = flat
    m = re.findall(r"\bAS\s+\$(\d+)\$(\s*,)?", masked, re.I)
    return True, bodies[int(m[0][0])] if len(m) == 1 and not m[0][1] and len(re.findall(r"\bAS\b", masked, re.I)) == 1 else None


_RUNS_CODE = re.compile(r"(?:DO|CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE|(?:CONSTRAINT\s+)?TRIGGER|RULE))\b", re.I)


def _body_unsafe(body: str | None) -> bool:
    """Whether a DO, function or procedure body may DROP INDEX, read one level deep: a DROP INDEX or any EXECUTE in it, a statement of it
    that is code itself (a DO, a routine, a trigger or a rule, whatever its quoting: nested bodies are not read), a dollar-quoted string in
    it, or no body that could be read (None). String data in it (``RAISE NOTICE 'DROP INDEX x'``) is not code."""
    return body is None or any(_RUNS_CODE.match(q) or _DOLLAR.search(s := _strip_literals(q)) or re.search(r"\bEXECUTE\b(?!\s+ON\b)|\bDROP\s+INDEX\b", s, re.I)
                               for q in _body_statements(body))


def _routines_run(stmts: list[str]) -> list[tuple[str, str]]:
    """(name, CREATE statement) of each function or procedure these statements create and also run: named with ``(`` outside strings in a
    statement that is not a routine's CREATE, GRANT, REVOKE, COMMENT, ALTER or DROP (a CALL, a SELECT, a PERFORM in a DO body, a trigger), or in
    the body of a routine that is run. A name matches with or without its schema (the search path), in any case."""
    routines = [(m.group(1), s) for s in stmts if (m := _ROUTINE.match(s))]
    texts = []
    for s in stmts:
        if not _ROUTINE.match(s) and not _NOT_A_RUN.match(s):
            is_code, body = _code_body(s)
            texts.append(_strip_literals(body if is_code and body is not None else _strip_bodies(s)))

    def named(name: str, text: str) -> bool:
        return re.search(rf'(?<![\w$])"?{re.escape(_key(name).split(".")[-1])}"?\s*\(', text, re.I) is not None
    run: list[tuple[str, str]] = []
    while new := [r for r in routines if r not in run and any(named(r[0], x) for x in texts)]:
        run += new
        texts = [_strip_literals(body) for _, s in new if (body := _code_body(s)[1]) is not None]
    return run


def unsafe_bodies(stmts: list[str]) -> list[str]:
    """The one reader of the code an upgrade runs, for a revision's .sql and the constant SQL of its upgrade() alike: every DO, and every
    function or procedure the statements create and run, whose body may DROP INDEX or cannot be read (``_body_unsafe``). Without
    min_code_epoch that refuses the revision: a waiver does not clear it, the drop would hold the table's readers until the upgrade commits."""
    run = {s for _, s in _routines_run(stmts)}
    return [s for s in stmts if (re.match(r"\s*DO\b", s, re.I) or s in run) and _code_body(s)[0] and _body_unsafe(_code_body(s)[1])]


def lint_file(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    py = path.with_suffix(".py")
    py_text = py.read_text(encoding="utf-8") if py.is_file() else ""
    contract, compat_ok = _contract(py_text) if py_text else False, _marked(py_text) if py_text else False
    vetted = "vetted" in path.parts
    if vetted:   # a generated function file is changed by the revision(s) that run it
        revs = [t for r in path.parent.parent.glob("*.py") if f'"{path.stem}"' in (t := r.read_text(encoding="utf-8"))]
        compat_ok = any(_marked(t) for t in revs)
    py_sql, py_dynamic = _upgrade_sql(py_text) if py_text else ([], False)
    items = [(s, True) for s in statements(text)] + [(s, False) for q in py_sql for s in statements(q)]   # (statement, full lint)
    items += [(sub, False) for s, _ in items for sub in _do_statements(s)]                            # DDL inside DO bodies
    stmts = [s for s, _ in items]
    earlier = _earlier_tables(path)
    created = set()
    for s in stmts:
        m = re.match(rf"CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(IF NOT EXISTS\s+)?({_N})", s, re.I)
        if m and not (m.group(1) and _key(m.group(2)) in earlier):
            created.add(_key(m.group(2)))
    made = {m.group(2) and _key(m.group(2)) for s in stmts if (m := re.match(rf"CREATE\s+(?:OR\s+REPLACE\s+)?(FUNCTION|PROCEDURE|VIEW|DOMAIN)\s+({_N})", re.sub(r"\s+", " ", s), re.I))}
    fns = {_key(m.group(1)) for s in stmts if (m := re.match(rf"CREATE\s+(?:FUNCTION|PROCEDURE|VIEW)\s+({_N})", re.sub(r"\s+", " ", s), re.I))}
    rls = " ".join(s for s in stmts if re.search(r"apply_rls", s, re.I)).lower()
    bad = []

    def flag(msg: str) -> None:
        bad.append(f"{path.name}: {msg}")

    def breaks(what: str) -> None:
        if not compat_ok:
            flag(f"{what} can break older code: set min_code_epoch or older_code_compatible = \"<reason>\"")

    rev = _module_assign(py_text, "revision") if py_text else None
    branch, _, epoch = rev.value.rpartition("_") if isinstance(rev, ast.Constant) and isinstance(rev.value, str) else ("", "", "")
    shipped = epoch.isdigit() and int(epoch) <= _released().get(branch, 0) and rev.value not in _edited()    # as lint_revision
    if not contract and not shipped:
        for s in unsafe_bodies(statements(text) + [q for x in py_sql for q in statements(x)]):
            flag(f"{s[:60]!r} runs in the upgrade and its body may DROP INDEX (a DROP INDEX, an EXECUTE, a nested or not dollar-quoted body): "
                 "set min_code_epoch (older_code_compatible does not clear it)")
    if py_dynamic:
        breaks("SQL built at run time in upgrade() (not parsed)")
    for raw, full in items:
        s = re.sub(r"\s+", " ", _strip_literals(_strip_bodies(raw))).strip()
        u = s.upper()
        if full:
            if re.search(r"SECURITY\s+DEFINER", _strip_literals(raw), re.I) and not vetted:
                flag("SECURITY DEFINER outside a vetted directory")
            if re.search(r"\bBYPASSRLS\b", u):
                flag("BYPASSRLS")
            if u.startswith("CREATE MATERIALIZED VIEW"):
                flag("materialized view")
            if re.match(r"GRANT .* TO (.*, ?)?PUBLIC\b", u):
                flag("GRANT to PUBLIC (grants are explicit per role)")
            if re.match(r"GRANT (.*, )?(ALL|CREATE)\b.* ON SCHEMA", u) and not (vetted and re.match(r"GRANT CREATE ON SCHEMA \w+ TO PIPESHUB_VETTED_\w+$", u)):
                flag("GRANT CREATE on a schema")
            if re.search(r"\bPG_NOTIFY\s*\(|^NOTIFY\b|^LISTEN\b", u):
                flag("NOTIFY / LISTEN (a channel is shared by the whole database; payloads must not carry org data)")
            if u.startswith("ALTER DEFAULT PRIVILEGES"):
                flag("ALTER DEFAULT PRIVILEGES (grants are explicit per table)")
        dv = re.match(rf"DROP VIEW (?:IF EXISTS )?({_N})", s, re.I)
        if dv and re.search(rf"CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+{re.escape(dv.group(1))}\b", text, re.I):
            u = ""                                          # dropped and re-created by this file
        if not contract and (re.match(r"DROP (TABLE|COLUMN|SCHEMA|INDEX|VIEW|TYPE|SEQUENCE|DOMAIN|ROLE|OWNED|EXTENSION)\b", u) or u.startswith("TRUNCATE")
                             or re.match(r"ALTER ROLE .*\bNOLOGIN\b", u) or re.search(r"\bRENAME\b", u)
                             or re.search(r"\bDROP COLUMN\b", u) or re.search(r"\bALTER COLUMN \S+ (SET DATA )?TYPE\b", u)
                             or re.search(r"^ALTER (TABLE|VIEW|SEQUENCE|TYPE|DOMAIN) .* SET SCHEMA\b", u)):
            flag(f"destructive change without min_code_epoch: {u[:60]}")
        t = re.match(rf"ALTER TABLE (?:(?:IF EXISTS|ONLY) )*({_N}) (.*)", s, re.I)
        if t and _key(t.group(1)) not in created:
            for clause in re.split(r",\s*" + _KEYWORD, t.group(2).upper()):
                if re.match(r"ADD (COLUMN )?(IF NOT EXISTS )?\S+ ", clause) and not re.match(r"ADD (CONSTRAINT|CHECK|FOREIGN|UNIQUE|PRIMARY|EXCLUDE)\b", clause) \
                        and "NOT NULL" in clause and not re.search(r"\bDEFAULT (?!NULL\b)|\bGENERATED\b|\bSERIAL\b", clause):
                    breaks(f"NOT NULL column without a default on {t.group(1)}")
                if re.match(_BREAKING, clause):
                    breaks(f"{clause[:40]} on {t.group(1)}")
        m = re.match(rf"(?:CREATE|ALTER|DROP) POLICY (?:IF EXISTS )?{_N} ON ({_N})", s, re.I)
        if m and _key(m.group(1)) not in created:
            breaks(f"policy change on {m.group(1)}")
        m = re.search(r"\bapply_rls\s*\(\s*(?:p_rel\s*=>\s*)?'([^']+)'", _strip_bodies(raw), re.I)
        if m and _key(m.group(1)) not in created:
            breaks(f"kernel.apply_rls on existing table {m.group(1)}")
        m = re.match(rf"(CREATE OR REPLACE|DROP|ALTER) (FUNCTION|PROCEDURE|VIEW|DOMAIN) (?:IF EXISTS )?({_N})", s, re.I)
        if m and not (m.group(1).upper() != "DROP" and _key(m.group(3)) in (fns if m.group(1).upper() == "CREATE OR REPLACE" else made)) \
                and not (m.group(2).upper() == "VIEW" and m.group(1).upper() == "DROP"):   # DROP VIEW is destructive, above
            breaks(f"{m.group(1).upper()} {m.group(2).upper()} {m.group(3)}")
        m = re.match(rf"(?:CREATE (?:OR REPLACE )?(?:CONSTRAINT )?TRIGGER {_N} .*? ON|DROP TRIGGER (?:IF EXISTS )?{_N} ON) ({_N})", s, re.I)
        if m and _key(m.group(1)) not in created:
            breaks(f"trigger change on {m.group(1)}")
        m = re.match(rf"CREATE UNIQUE INDEX (?:IF NOT EXISTS )?{_N} ON (?:ONLY )?({_N})", s, re.I)
        if m and _key(m.group(1)) not in created:
            breaks(f"unique index on existing table {m.group(1)}")
        m = re.match(r"REVOKE\b(.*?)(?: ON (.*?))? FROM (.*?)(?: (?:CASCADE|RESTRICT|GRANTED BY .*))?$", s, re.I)
        if m:
            roles = [r.strip().strip('"') for r in re.sub(r"(?i)^GROUP ", "", m.group(3)).split(",")]
            objs = [re.sub(r"(?i)^(TABLE|FUNCTION|PROCEDURE|SCHEMA|SEQUENCE) ", "", o.strip()).split("(")[0] for o in re.split(r",(?![^(]*\))", m.group(2) or "")]
            housekeeping = (re.fullmatch(r"(?i)CREATE", m.group(1).strip()) and (m.group(2) or "").upper().startswith("SCHEMA ")
                            and all(re.fullmatch(r"(?i)pipeshub_vetted_\w+", r) for r in roles)) \
                or (m.group(2) is None and roles == ["pipeshub_owner"]
                       and all(re.fullmatch(r"(?i)pipeshub_vetted_\w+", r.strip()) for r in m.group(1).split(",")))
            if any(r.lower() != "public" for r in roles) and not housekeeping and not all(_key(o) in created | fns for o in objs):
                breaks(f"REVOKE from {', '.join(roles)}")
        m = re.match(rf"CREATE (?:OR REPLACE )?RULE {_N} AS ON \w+ TO ({_N})", s, re.I)
        if m and _key(m.group(1)) not in created:
            breaks(f"rule on {m.group(1)}")
        if u.startswith("DO ") and re.search(r"\bEXECUTE\b(?!\s+ON\b)", raw, re.I) and not any("dynamic EXECUTE" in b for b in bad):
            breaks("dynamic EXECUTE in a DO block (not parsed)")
        if not full:
            continue
        if re.match(r"CREATE (UNIQUE )?INDEX CONCURRENTLY", u):
            flag("hand-written CREATE INDEX CONCURRENTLY (use lib.ddl.ensure_index)")
        m = re.match(rf"CREATE (?:UNIQUE )?INDEX (?:IF NOT EXISTS )?{_N} ON (?:ONLY )?({_N})", s, re.I)
        if m and _key(m.group(1)) not in created:
            flag(f"CREATE INDEX on existing table {m.group(1)} (use lib.ddl.ensure_index)")
        m = re.match(rf"ALTER TABLE (?:(?:IF EXISTS|ONLY) )*({_N})", s, re.I)
        if m and _key(m.group(1)) not in created and re.search(r"ADD (CONSTRAINT (\"[^\"]+\"|\S+) )?(FOREIGN KEY|CHECK)\b", u) \
                and "NOT VALID" not in u:
            flag(f"constraint on existing table {m.group(1)} without NOT VALID")
        m = re.match(rf"CREATE (?:UNLOGGED )?TABLE (?:IF NOT EXISTS )?({_N})(.*)", s, re.I)
        if m and re.search(r"\borg_id\b", m.group(2), re.I) and not re.search(
                rf"\bapply_rls\s*\(\s*(?:p_rel\s*=>\s*)?'{re.escape(_key(m.group(1)))}'", rls):
            flag(f"table {m.group(1)} has org_id but no kernel.apply_rls call in this file")
    if py_text and not compat_ok:
        for call in (n for n in ast.walk(ast.parse(py_text)) if isinstance(n, ast.Call)):
            f = call.func
            if (f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")) == "ensure_partitioned_index" \
                    and any(k.arg == "unique" and isinstance(k.value, ast.Constant) and k.value.value is True for k in call.keywords) \
                    and len(call.args) > 1 and (tbl := _const_str(call.args[1])) and _key(tbl) not in created:
                flag(f"unique index on existing table {tbl} can break older code: set min_code_epoch or older_code_compatible = \"<reason>\"")
    return bad


def _released() -> dict[str, int]:
    return json.loads((Path(__file__).parent / "released_heads.json").read_text())["epochs"]


def _edited() -> frozenset[str]:
    """Released revisions changed since that release (``released_heads.json``; ``--check-release`` holds it to git): still linted."""
    return frozenset(json.loads((Path(__file__).parent / "released_heads.json").read_text())["edited"])


def _online_indexes(text: str) -> set[tuple[str, str]]:
    """(table, name) of each entry of ``ONLINE_INDEXES`` written as literals."""
    online = _module_assign(text, "ONLINE_INDEXES")
    entries = [{k.value: _const_str(v) for k, v in zip(d.keys, d.values) if isinstance(k, ast.Constant)}
               for d in (online.elts if isinstance(online, ast.List) else []) if isinstance(d, ast.Dict)]
    return {(_key(e["table"]), e["name"]) for e in entries if e.get("table") and e.get("name")}


def _shipped(py_text: str, released: dict[str, int], edited: frozenset[str] = frozenset()) -> bool:
    """A revision a release shipped (epoch up to ``released``) and not ``edited`` since, or one without a readable ``<branch>_<epoch>`` id:
    neither is read."""
    rev = _module_assign(py_text, "revision")
    branch, _, epoch = rev.value.rpartition("_") if isinstance(rev, ast.Constant) and isinstance(rev.value, str) else ("", "", "")
    return not epoch.isdigit() or (int(epoch) <= released.get(branch, 0) and rev.value not in edited)


def lint_revision(py: Path, released: dict[str, int], edited: frozenset[str] = frozenset()) -> list[str]:
    """Index rules for a revision's .py, with or without a .sql. A revision a release shipped (epoch up to ``released``) is not read
    unless it is ``edited`` since: a database that ran it keeps what it built, but an edited one runs as edited on upgrades from older releases.
      - ``ensure_partitioned_index(..., blocking=True)`` on a table this revision does not create, unless the index is one of the
        ``ONLINE_INDEXES`` of the revision or of a later one of its branch (db.migrate builds those before the transaction) or the module
        sets ``blocking_index_ok = "<why>"`` (an index on a column the revision adds cannot be built ahead): a blocking build keeps the table's writers waiting until the upgrade commits;
      - without ``min_code_epoch``, SQL in ``upgrade()`` that is a DROP INDEX or that is not constant text (an f-string, a non-constant ``+``,
        ``%``, ``.format``, a call, a name other than a module constant): a drop inside the upgrade's transaction keeps every reader of the
        table waiting until the commit, and SQL built at run time may be one."""
    text = py.read_text(encoding="utf-8")
    if _shipped(text, released, edited):
        return []
    epoch = _module_assign(text, "revision").value.rpartition("_")[2]
    sql_file = py.with_suffix(".sql")
    runtime: list[str] = []
    const_sql, _ = _upgrade_sql(text, runtime)
    earlier = _earlier_tables(sql_file)
    stmts = [s for q in [sql_file.read_text(encoding="utf-8") if sql_file.is_file() else "", *const_sql] for s in statements(q)]
    created = {_key(m.group(2)) for s in stmts + [sub for s in stmts for sub in _do_statements(s)]          # as lint_file: statements, not comments or strings
               if (m := re.match(rf"CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(IF NOT EXISTS\s+)?({_N})", s, re.I))
               and not (m.group(1) and _key(m.group(2)) in earlier)}
    # a later revision of the branch is pending whenever this one is, so the online step builds its ONLINE_INDEXES ahead of this one's call too
    later = [f.read_text(encoding="utf-8") for f in py.parent.glob("[0-9]*.py") if f.name[:4].isdigit() and int(f.name[:4]) > int(epoch)]
    online = {ix for t in (text, *later) for ix in _online_indexes(t)}
    why = _module_assign(text, "blocking_index_ok")
    waived = isinstance(why, ast.Constant) and isinstance(why.value, str) and len(why.value.split()) >= 4
    tree = ast.parse(text)
    nodes = [n for f in tree.body if not (isinstance(f, ast.FunctionDef) and f.name == "downgrade") for n in ast.walk(f)]
    # a loop whose body binds its name again (a nested loop, an assignment) exempts nothing: which list a call reads is not followed
    from_online = {id(c) for f in nodes if isinstance(f, ast.For) and isinstance(f.target, ast.Name) and isinstance(f.iter, ast.Name)
                   and f.iter.id == "ONLINE_INDEXES" and not any(isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id == f.target.id
                                                                for b in f.body for n in ast.walk(b))
                   for c in ast.walk(f) if isinstance(c, ast.Call)
                   and any(k.arg is None and isinstance(k.value, ast.Name) and k.value.id == f.target.id for k in c.keywords)}
    bad = []
    for call in (n for n in nodes if isinstance(n, ast.Call) and _call_name(n.func) == "ensure_partitioned_index"):
        if not any(k.arg == "blocking" and isinstance(k.value, ast.Constant) and k.value.value is True for k in call.keywords):
            continue
        if id(call) in from_online:
            continue
        table, name = (_const_str(n) if (n := _arg(call, i, kw)) is not None else None for i, kw in ((1, "table"), (2, "name")))
        if (table and _key(table) in created) or (table and name and (_key(table), name) in online) or waived:
            continue
        bad.append(f"{py.name}: index {name or '<built at run time>'} on {table or '<built at run time>'} is built inside the upgrade's transaction "
                   "(blocking=True): list it in ONLINE_INDEXES, or set blocking_index_ok = \"<why it cannot be built ahead>\"")
    if not _contract(text):
        # fail closed: SQL the lint cannot read to the end may be a DROP INDEX, wherever the unknown part is
        bad += [f"{py.name}: upgrade() may DROP INDEX without min_code_epoch: SQL built at run time: {s[:60]}" for s in runtime]
        if not sql_file.is_file():                                                          # a .sql's revision: lint_file reads its constant SQL
            stmts = [q for s in const_sql for q in statements(s)]
            bad += [f"{py.name}: upgrade() may DROP INDEX without min_code_epoch: {s[:60]}" for s in stmts
                    if re.search(r"\bDROP\s+INDEX\b", _strip_literals(_strip_bodies(s)), re.I)]
            bad += [f"{py.name}: upgrade() may DROP INDEX without min_code_epoch: a body it runs: {s[:60]}" for s in unsafe_bodies(stmts)]
    return bad


def retiring_violations() -> list[str]:
    """Indexes a revision lists in ``ONLINE_DROPS`` are dropped by db.migrate, so no SQL of the revision shows the DROP. The revision says which
    it is: ``min_code_epoch`` when older code plans with an index it drops, ``older_code_compatible = "<why>"`` when nothing does (a dropped
    index changes no answer, so a rollback keeps working)."""
    return [f"{f.name}: ONLINE_DROPS drops indexes: set min_code_epoch (older code plans with them) or older_code_compatible = \"<why nothing reads them>\""
            for d in version_locations() for f in sorted(Path(d).glob("*.py"))
            if _module_assign(t := f.read_text(encoding="utf-8"), "ONLINE_DROPS") is not None and not _marked(t)]


# ---- Portable subset: what every managed PostgreSQL (CloudNativePG, Aurora/RDS, Cloud SQL, AlloyDB, Azure Flexible Server) runs ----
# None of them gives a superuser, and Cloud SQL and AlloyDB let only their administrator role run CREATE EXTENSION. So a revision names
# an extension only with IF NOT EXISTS (a no-op where the administrator installed it), and only one that every one of them offers.
REVISION_EXTENSIONS = frozenset({"vector", "pg_trgm", "btree_gin"})
# pg_settings.context = 'superuser' on PostgreSQL 17 and 18; tests/test_managed_admin.py fails when the server lists one that is missing here.
SUPERUSER_SETTINGS = frozenset("""
    allow_in_place_tablespaces allow_system_table_mods backtrace_functions commit_delay composite_type_mismatch compute_query_id deadlock_timeout
    debug_discard_caches dynamic_library_path event_triggers extension_control_path extension_destdir ignore_checksum_failure jit_dump_bitcode
    lc_messages lo_compat_privileges log_duration log_error_verbosity log_executor_stats log_lock_failures log_lock_waits log_min_duration_sample
    log_min_duration_statement log_min_error_statement log_min_messages log_parameter_max_length log_parser_stats log_planner_stats
    log_replication_commands log_statement log_statement_sample_rate log_statement_stats log_temp_files log_transaction_sample_rate max_stack_depth
    output_plugin_libraries session_preload_libraries session_replication_role temp_file_limit track_activities track_cost_delay_timing track_counts
    track_functions track_io_timing track_wal_io_timing update_process_title wal_compression wal_consistency_checking wal_init_zero wal_recycle
    zero_damaged_pages""".split())
_SUPERUSER_PREFIXES = ("auto_explain.", "pg_stat_statements.")      # the settings of these libraries are superuser-only too
# rule: (pattern, message). Statement rules match the start of a statement (top level, or inside a DO or routine body); the others match
# anywhere in it (a function's body runs through the pooler, so each of its statements is checked as well). Comments, string data and
# dollar-quoted strings that are not a DO or routine body are never searched; quoted identifiers are read as names.
_PORTABLE_STATEMENT = {
    "portable-alter-system": (r"ALTER SYSTEM\b", "ALTER SYSTEM (managed services set server parameters through their own API)"),
    "portable-load": (r"LOAD\b", "LOAD of a library (superuser-only)"),
    "portable-server-file": (r"COPY\b.*\b(?:FROM|TO) (?:PROGRAM\b|'')", "COPY from or to a server file or PROGRAM (superuser-only)"),
    "portable-event-trigger": (r"CREATE (?:OR REPLACE )?EVENT TRIGGER\b", "event trigger (superuser-only)"),
    "portable-superuser-role": (r"(?:CREATE|ALTER) (?:ROLE|USER|GROUP)\b.*\b(?:SUPERUSER|REPLICATION)\b", "role with SUPERUSER or REPLICATION"),
    "portable-language": (r"CREATE (?:OR REPLACE )?(?:TRUSTED )?(?:PROCEDURAL )?LANGUAGE\b", "CREATE LANGUAGE (superuser-only)"),
}
_PORTABLE_ANYWHERE = {
    "portable-tablespace": (r"\bTABLESPACE\b", "tablespace (managed services have none to offer; Azure refuses them)"),
    "portable-leakproof": (r"(?<!\bNOT )\bLEAKPROOF\b", "LEAKPROOF (superuser-only)"),
    "portable-untrusted-language": (r"\bLANGUAGE\s+\"?(?:c|internal|plpython3u|plperlu|pltclu)\b\"?", "function in an untrusted language (superuser-only)"),
    "portable-parameter-privilege": (r"\bON\s+PARAMETER\b", "GRANT/REVOKE ON PARAMETER (managed services keep server parameters)"),
    "portable-session-advisory-lock": (r"\bpg_(?:try_)?advisory_(?:lock|unlock)(?:_shared|_all)?\s*\(",
                                       "session advisory lock (a pooler hands the session to others; use pg_advisory_xact_lock)"),
    "portable-timeout-off": (r"\bSET\s+(?:SESSION\s+|LOCAL\s+)?(?:lock|statement)_timeout\s*(?:=|TO)\s*'?0+(?:us|ms|s|min|h|d)?'?(?![\w.])"
                             r"|\bset_config\s*\(\s*'(?:lock|statement)_timeout'\s*,\s*'0+(?:us|ms|s|min|h|d)?'",
                             "turns off lock_timeout or statement_timeout (db.migrate sets both so DDL never queues behind a long query)"),
}


def _portable_text(stmt: str, *, values: bool) -> str:
    """``stmt`` as the portable rules read it: comments dropped, each quoted string ``''`` (with ``values``, a string that is one word,
    such as ``'0'`` or ``'lock_timeout'``, keeps its text: a setting's name or value, never a statement), each dollar-quoted string ``$$``
    (a DO or routine body, and what a dynamic EXECUTE is given, are read as statements of their own: _portable_units), quoted identifiers unquoted, whitespace one space."""
    out, i, n = [], 0, len(stmt)
    while i < n:
        c = stmt[i]
        if stmt.startswith("--", i):
            i = n if (j := stmt.find("\n", i)) < 0 else j
        elif stmt.startswith("/*", i):
            i = n if (j := stmt.find("*/", i + 2)) < 0 else j + 2
            out.append(" ")
        elif c == "'":
            j = _string_end(stmt, i)
            out.append(stmt[i:j] if values and re.fullmatch(r"'[\w.]*'", stmt[i:j]) else "''")
            i = j
        elif c == '"':
            j = stmt.find('"', i + 1)
            while j >= 0 and stmt[j + 1:j + 2] == '"':
                j = stmt.find('"', j + 2)
            out.append(stmt[i + 1:j if j >= 0 else n].replace('""', '"'))
            i = n if j < 0 else j + 1
        elif c == "$" and (m := _dollar_at(stmt, i)):
            i = n if (j := stmt.find(m.group(0), m.end())) < 0 else j + len(m.group(0))
            out.append("$$")
        else:
            out.append(c)
            i += 1
    return re.sub(r"\s+", " ", "".join(out)).strip()


_QUOTED = re.compile(r"(?<![\w$])[Ee]'((?:[^'\\]|\\.|'')*)'|'((?:[^']|'')*)'", re.S)
_DYNAMIC = re.compile(r"\bEXECUTE\b(?!\s+(?:ON|FUNCTION|PROCEDURE)\b)", re.I)     # not GRANT EXECUTE ON, nor a trigger's EXECUTE FUNCTION


def _string_texts(stmt: str) -> list[str]:
    """The text of every dollar-quoted and quoted string of ``stmt``."""
    return _mask(stmt)[1] + [(a or b).replace("''", "'") for a, b in _QUOTED.findall(_strip_bodies(stmt))]


def _portable_units(stmt: str) -> list[str]:
    """The statement and, nested, every statement of its DO or routine body, both as written (control expressions such as an IF's
    condition or a FOR's query included) and without its control words (for the statement rules). A body that is not exactly one
    dollar-quoted string (a quoted one, or more than one candidate: _code_body) is read from every string of the statement, and so are
    the strings of a dynamic EXECUTE: nothing they may run goes unchecked."""
    is_code, body = _code_body(stmt)
    if is_code and body:
        texts = [body]
    elif is_code or _DYNAMIC.search(_mask(stmt)[0]):
        texts = _string_texts(stmt)
    else:
        return [stmt]
    return [stmt, *(u for x in texts for q in {*_body_statements(x), *statements(x)} for u in _portable_units(q))]


def _portable_statement(raw: str) -> dict[str, str]:
    """{rule: message} for one top-level statement of a revision."""
    units = _portable_units(raw)
    heads = [_portable_text(u, values=False) for u in units]
    valued = [_portable_text(u, values=True) for u in units]
    found = {rule: msg for rule, (rx, msg) in _PORTABLE_STATEMENT.items() if any(re.match(rx, h, re.I) for h in heads)}
    found |= {rule: msg for rule, (rx, msg) in _PORTABLE_ANYWHERE.items()
              if any(re.search(rx, x, re.I) for x in (valued if rule == "portable-timeout-off" else heads))}
    for h in heads:
        m = re.match(r"CREATE EXTENSION (IF NOT EXISTS )?([\w-]+)", h, re.I)
        if m and not (m.group(1) and m.group(2).lower() in REVISION_EXTENSIONS):
            found["portable-extension"] = (f"CREATE EXTENSION {m.group(2)}: only {', '.join(sorted(REVISION_EXTENSIONS))}, with IF NOT EXISTS "
                                           "(every managed service offers these; Cloud SQL and AlloyDB let only their administrator create one)")
    names = [m.group(1) for v in valued for m in re.finditer(r"\b(?:SET (?:SESSION |LOCAL )?|RESET )([a-z_][\w.]*) ?(?:=|\bTO\b|$)", v, re.I)]
    names += [n for v in valued for n in re.findall(r"\bset_config ?\( ?'([\w.]+)'", v, re.I)]
    if bad := sorted({n.lower() for n in names if n.lower() in SUPERUSER_SETTINGS or n.lower().startswith(_SUPERUSER_PREFIXES)}):
        found["portable-superuser-setting"] = f"sets superuser-only {', '.join(bad)}"
    return found


def revision_sql(path: Path) -> str:
    """The SQL a revision file runs: a .sql file's text, or the constant SQL of a .py revision's upgrade() (as lint_file reads it)."""
    text = path.read_text(encoding="utf-8")
    return text if path.suffix == ".sql" else ";\n".join(_upgrade_sql(text)[0])


def portable_findings(sql: str) -> list[tuple[str, str]]:
    """(rule, message) per statement outside the portable subset, one per rule and statement."""
    return [(rule, f"{msg}: {re.sub(r'\s+', ' ', s)[:60]!r}") for s in statements(sql) for rule, msg in _portable_statement(s).items()]


def _literal(node: ast.expr) -> bool:
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)) or (
        isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and _literal(node.left) and _literal(node.right))


def _formatted(node: ast.expr, module: dict[str, ast.expr], seen: frozenset[str] = frozenset()) -> bool:
    if isinstance(node, ast.JoinedStr):
        return any(isinstance(v, ast.FormattedValue) for v in node.values)
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, ast.Mod) or (isinstance(node.op, ast.Add) and not _literal(node))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return True
    if isinstance(node, ast.Name) and node.id in module and node.id not in seen:
        return _formatted(module[node.id], module, seen | {node.id})
    return False


def formatted_sql(py_text: str) -> list[tuple[str, str]]:
    """("formatted-sql", message) for each SQL argument of an execute / exec_driver_sql / text call anywhere in a revision (``downgrade()``
    too) that is built by formatting: an f-string with a placeholder, ``%``, ``.format``, ``+`` with anything but literals, or a module name
    bound to one. Code scanners (Semgrep's formatted-sql-query and sqlalchemy-execute-raw-query) report each as possible SQL injection
    whatever the values are, so a revision writes its statements out in full. A call or a name bound in a function is not followed.
    The ratchet reads it for revisions no release has shipped only: a shipped one cannot change."""
    tree = ast.parse(py_text)
    module = {n.targets[0].id: n.value for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)}
    seen: set[int] = set()
    found = []
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call) and _call_name(n.func) in _EXEC_CALLS):
        arg = _sql_arg(call)
        if arg is call or id(arg) in seen:
            continue
        seen.add(id(arg))
        if _formatted(arg, module):
            found.append(("formatted-sql", f"line {arg.lineno}: SQL built by formatting, write the statement out: {ast.unparse(arg)[:60]!r}"))
    return found


# Squawk (https://squawkhq.com) checks the expand/contract rules. The rules left out are enforced here more precisely, or by the runner:
SQUAWK_VERSION = "2.76.0"          # requirements-test.lock pins the same (tests/test_unit.py)
SQUAWK_EXCLUDED = {
    "require-lock-timeout": "db.migrate sets lock_timeout on every migration session (env.py), and portable-timeout-off refuses turning it off",
    "require-statement-timeout": "db.migrate sets statement_timeout on every migration session (env.py)",
    "require-concurrent-index-creation": "an index on a table the revision did not create goes through lib.ddl.ensure_index / ONLINE_INDEXES (lint_file, lint_revision)",
    "require-concurrent-index-deletion": "a DROP INDEX needs min_code_epoch, and ONLINE_DROPS drops it after the commit (lint_file, retiring_violations)",
    "prefer-robust-stmts": "an upgrade is one transaction: a failed revision leaves nothing half done to re-run",
}
BASELINE = "portable-baseline.json"


def _squawk() -> str:
    exe = shutil.which("squawk", path=os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")]))
    if not exe:
        raise SystemExit("db.lint: squawk is not installed (pip install --require-hashes --no-deps -r backend/db/requirements-test.lock)")
    version = subprocess.run([exe, "--version"], capture_output=True, text=True, check=True).stdout.split()[-1]
    if version != SQUAWK_VERSION:
        raise SystemExit(f"db.lint: squawk {version} is installed, the baseline is for {SQUAWK_VERSION}")
    return exe


def squawk_findings(sql_by_file: dict[Path, str]) -> list[tuple[Path, str, str]]:
    """(file, rule, message) for each Squawk finding, with the SQL of each file as ``revision_sql`` gives it."""
    if not sql_by_file:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        names = {}
        for i, (f, sql) in enumerate(sql_by_file.items()):
            names[str(p := Path(tmp) / f"{i}.sql")] = f
            p.write_text(sql, encoding="utf-8")
        r = subprocess.run([_squawk(), "--reporter", "json", "--pg-version", "17.0", "--assume-in-transaction",
                            "--exclude", ",".join(SQUAWK_EXCLUDED), *names], capture_output=True, text=True)
        if r.returncode not in (0, 1) or not r.stdout.strip():
            raise SystemExit(f"db.lint: squawk failed ({r.returncode}): {r.stderr[:2000]}")
        return [(names[x["file"]], x["rule_name"], f"line {x['line'] + 1}: {x['message']}") for x in json.loads(r.stdout)]


def _baseline_root(path: Path) -> Path | None:
    """The directory whose ``portable-baseline.json`` holds this file's findings: the parent of its module location."""
    for loc in map(Path, version_locations()):
        if loc.resolve() in path.resolve().parents:
            return loc.resolve().parent
    return None


def portable_ratchet(files: list[Path], *, update: bool = False, root_of: Callable[[Path], Path | None] | None = None) -> list[str]:
    """The portable-subset rules, Squawk and ``formatted_sql`` over ``files`` (.sql, and .py revisions), against the baseline of each file's location root
    (``<root>/portable-baseline.json``: {file relative to the root: {rule: count}}). More findings of a rule in a file than its baseline fails;
    ``update`` (a run over every file) writes the counts found, and never raises one. ``root_of(file)`` gives the root (``_baseline_root``)."""
    root_of = root_of or _baseline_root
    roots = {f: (r.resolve() if (r := root_of(f)) else None) for f in files}
    keys = {f: str(f.resolve().relative_to(r)) if r else str(f) for f, r in roots.items()}
    sql = {f: s for f in files if (s := revision_sql(f)).strip()}
    counts: dict = {}
    found = [(f, rule, msg) for f, s in sql.items() for rule, msg in portable_findings(s)] + squawk_findings(sql)
    released, edited = _released(), _edited()
    found += [(f, rule, msg) for f in files if f.suffix == ".py" and not _shipped(text := f.read_text(encoding="utf-8"), released, edited)
              for rule, msg in formatted_sql(text)]
    for f, rule, msg in found:
        counts.setdefault(roots[f], {}).setdefault(keys[f], {}).setdefault(rule, []).append(msg)
    bad = []
    for root in set(roots.values()):
        base_file = root / BASELINE if root else None
        base = json.loads(base_file.read_text(encoding="utf-8")) if base_file and base_file.is_file() else {}
        scope = {k for f, k in keys.items() if roots[f] == root}
        now = {k: {r: len(m) for r, m in sorted(v.items())} for k, v in sorted(counts.get(root, {}).items())}
        bad += [f"{k}: {r}: {n} found, baseline {base.get(k, {}).get(r, 0)}: " + "; ".join(counts[root][k][r])
                for k, rules in now.items() for r, n in rules.items() if n > base.get(k, {}).get(r, 0)]
        if base_file and update and not bad and now != base:
            base_file.write_text(json.dumps(now, indent=1) + "\n", encoding="utf-8")
            print(f"{base_file}: written ({sum(map(sum, (v.values() for v in now.values())))} findings)")
        elif any(now.get(k, {}).get(r, 0) < n for k, v in base.items() if k in scope for r, n in v.items()):
            print(f"{base_file}: fewer findings than the baseline: lower it with python -m db.lint --update-baseline")
    return bad


def main(argv: list[str]) -> int:
    update = "--update-baseline" in argv
    argv = [a for a in argv if a != "--update-baseline"]
    files = [Path(a) for a in argv] or sorted(f for d in version_locations() for g in ("*.sql", "vetted/*.sql") for f in Path(d).glob(g))
    sql_files = [f for f in files if f.suffix != ".py"]
    sql_files += [s for f in files if f.suffix == ".py" and (s := f.with_suffix(".sql")).is_file() and s not in sql_files]   # its upgrade()'s constant SQL
    bad = [msg for f in sql_files for msg in lint_file(f)]
    revisions = [f for f in files if f.suffix == ".py"] if argv else sorted(f for d in version_locations() for f in Path(d).glob("[0-9]*.py"))
    released, edited = _released(), _edited()
    bad += [msg for f in revisions for msg in lint_revision(f, released, edited)]
    if not argv:
        bad += retiring_violations()
        from db.lib import vetted
        bad += vetted.callers_violations(vetted.load_all(vetted.manifest_files()), Path(__file__).resolve().parents[1])
    if update and argv:
        print("db.lint: --update-baseline reads every revision; give no files")
        return 2
    bad += portable_ratchet(sorted({*sql_files, *revisions}), update=update)
    print("\n".join(bad) or "migration lint: OK")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
