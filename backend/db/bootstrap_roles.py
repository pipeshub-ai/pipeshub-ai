"""Create the role layout the migrations and the catalog check expect: ``python -m db.bootstrap_roles [--vetted a,b]``.

The vetted owners are those of the shipped schemas, of every schema an extra migration location's manifest defines functions in
(``location_vetted_schemas``), and of the ``--vetted`` schemas.

Idempotent and additive: a missing role is created, a missing membership is granted, an existing role is never
altered (passwords included). Needs an administrative credential (``PG_ADMIN_URL``: CREATEROLE, and database
ownership for the REVOKEs). No role created here has SUPERUSER, CREATEROLE or BYPASSRLS.

Every login that is about to be created needs its password variable (``PG_NODE_PASSWORD``, ``PG_MIGRATE_PASSWORD`` ...), or the run stops with
an error before it creates anything. ``PG_BOOTSTRAP_ALLOW_NO_PASSWORD=1`` waives that for peer, trust or certificate authentication.
A password never reaches the server: each is sent as its SCRAM-SHA-256 verifier, computed here.
``pipeshub_ro`` and ``pipeshub_restore`` never get a password here (a restore window sets its own).
``PG_BOOTSTRAP_EXTENSIONS`` (comma list, e.g. ``vector,pg_trgm``) installs extensions into schema ``ext``.
``PG_MONITOR_PASSWORD`` (optional) creates ``pipeshub_monitor``, the metrics exporter's login: a member of ``pg_monitor`` and nothing else.
"""
import contextlib
import os
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

import psycopg
from psycopg import sql

from db import tls

SERVICES = ("node", "connectors", "indexing", "query", "kv")   # kv: key-value table only, for the processes that just read configuration
PASSWORD_VARS = {"pipeshub_migrate": "PG_MIGRATE_PASSWORD", "pipeshub_jobs": "PG_JOBS_PASSWORD",
                 "pipeshub_backup": "PG_BACKUP_PASSWORD", **{f"pipeshub_{s}_login": f"PG_{s.upper()}_PASSWORD" for s in SERVICES}}
# (role, can log in)
ROLES = [("pipeshub_owner", False), ("pipeshub_migrate", True), ("pipeshub_app", False),
         *[(f"pipeshub_{s}", False) for s in SERVICES], *[(f"pipeshub_{s}_login", True) for s in SERVICES],
         ("pipeshub_jobs", True), ("pipeshub_ro", True), ("pipeshub_backup", True), ("pipeshub_restore", False),
         ("pipeshub_import", False)]   # the import role logs in only while an operator is moving data (the move script enables it)
# (role, member, inherit, set): service roles inherit the policy group but cannot become it; a login can only
# SET into its own service role, so it holds no privileges until the unit of work switches role.
GRANTS = [("pipeshub_owner", "pipeshub_migrate", True, True), ("pipeshub_app", "pipeshub_ro", True, False),
          *[("pipeshub_app", f"pipeshub_{s}", True, False) for s in SERVICES],
          *[(f"pipeshub_{s}", f"pipeshub_{s}_login", False, True) for s in SERVICES]]
# Server-side large objects have no org: any role that may call these reads and writes them across orgs.
LARGE_OBJECTS_SQL = """DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p WHERE p.pronamespace = 'pg_catalog'::regnamespace
           AND p.proname ~ '^(lo_|lo(read|write)$)' LOOP
    EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', f);
  END LOOP; END $$"""
MONITOR = "pipeshub_monitor"   # opt-in: made only with a password; kernel_0019 accepts its one membership, pg_monitor
SHIPPED_VETTED = ("kernel", "platform", "identity", "retrieval", "graph", "kg")      # schemas of the shipped revisions that own SECURITY DEFINER functions


def location_vetted_schemas() -> list[str]:
    """The schemas whose SECURITY DEFINER functions an extra migration location defines (its ``vetted/manifest.yaml``): each needs
    its vetted owner, which a migration cannot create (no migrate login has CREATEROLE). None without extra locations."""
    from db.lib.vetted import load
    from db.locations import extra_locations
    return list(dict.fromkeys(f.schema for loc in extra_locations()
                              if (m := Path(loc) / "vetted" / "manifest.yaml").is_file() for f in load(m)))


def _verifier(conn: psycopg.Connection, role: str, password: str) -> str:
    """The SCRAM-SHA-256 verifier of ``password``, computed by libpq on this side (PQencryptPasswordConn): what the server stores."""
    return conn.pgconn.encrypt_password(password.encode(), role.encode(), b"scram-sha-256").decode()


class MissingPassword(ValueError):
    pass


# a schema name as a vetted manifest names it (db.lib.vetted: lower case, digits, underscores, not starting with a digit), short enough
# that its owner's name pipeshub_vetted_<schema> fits PostgreSQL's 63-byte identifiers (a longer one would be cut and not match)
_SCHEMA = re.compile(r"^[a-z_][a-z0-9_]{0,46}$")


def bootstrap(conn: psycopg.Connection, vetted_schemas: Iterable[str] = (), passwords: Mapping[str, str] | None = None,
              extensions: Iterable[str] = (), *, allow_no_password: bool = True) -> list[str]:
    """Apply the layout on an autocommit admin connection; returns what it created.

    ``extensions`` are installed into schema ``ext`` (created here when missing, owned by the owner role): an extension such as
    pgvector needs a superuser, or a managed service's administrator, so it is the administrator's step, never a migration's.

    ``allow_no_password=False`` (what the command line passes unless waived) refuses to create a password-less login."""
    passwords = passwords or {}
    vetted_schemas = [*location_vetted_schemas(), *vetted_schemas]
    vetted = [f"pipeshub_vetted_{s}" for s in dict.fromkeys([*SHIPPED_VETTED, *vetted_schemas])]   # the shipped schemas' functions need theirs
    if bad := [s for s in vetted_schemas if not _SCHEMA.match(s)]:
        raise ValueError(f"not a schema name: {bad}")
    existing = {r[0] for r in conn.execute("SELECT rolname FROM pg_roles")}
    if not allow_no_password and (bare := [v for r, v in PASSWORD_VARS.items() if r not in existing and not passwords.get(r)]):
        raise MissingPassword(
            f"no password for a login role that would be created: set {', '.join(bare)}, "
            "or set PG_BOOTSTRAP_ALLOW_NO_PASSWORD=1 if these roles use peer, trust or certificate authentication")
    made = []
    # Statements carrying a verifier stay out of the statement log, the statistics and pg_stat_activity (which pg_monitor reads) where this
    # login may switch them off; the server never gets a password in any case, only its SCRAM verifier (_verifier).
    for setting in ("SET log_statement = 'none'", "SET log_min_error_statement = 'panic'", "SET track_activities = off",
                    "SET pg_stat_statements.track = 'none'"):
        with contextlib.suppress(psycopg.errors.InsufficientPrivilege):
            conn.execute(setting)
    for name, login in [*ROLES, *[(v, False) for v in vetted]]:
        if name in existing:
            continue
        stmt = sql.SQL("CREATE ROLE {} {}").format(sql.Identifier(name), sql.SQL("LOGIN" if login else "NOLOGIN"))
        if login and passwords.get(name):
            stmt += sql.SQL(" PASSWORD {}").format(sql.Literal(_verifier(conn, name, passwords[name])))
        conn.execute(stmt)
        made.append(name)
    # The owner may only hand out membership of a vetted role (ADMIN), never use it: a revision that creates
    # that schema's SECURITY DEFINER functions grants itself SET for its own transaction and revokes it.
    grants = [*GRANTS, *[(v, "pipeshub_owner", False, False) for v in vetted]]
    for role, member, inherit, set_ in grants:
        conn.execute(sql.SQL("GRANT {} TO {} WITH {} INHERIT {}, SET {}").format(
            sql.Identifier(role), sql.Identifier(member), sql.SQL("ADMIN TRUE," if role in vetted else ""),
            sql.SQL(str(inherit).upper()), sql.SQL(str(set_).upper())))
    if passwords.get(MONITOR):     # granting pg_monitor needs an administrator, so a migration cannot
        if MONITOR not in existing:
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(MONITOR),
                                                                             sql.Literal(_verifier(conn, MONITOR, passwords[MONITOR]))))
            made.append(MONITOR)
        conn.execute(sql.SQL("GRANT pg_monitor TO {} WITH INHERIT TRUE, SET FALSE").format(sql.Identifier(MONITOR)))
    db = sql.Identifier(conn.info.dbname)
    conn.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO pipeshub_owner").format(db))
    conn.execute(sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM PUBLIC").format(db))   # a warning unless we own the database
    conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    with contextlib.suppress(psycopg.errors.InsufficientPrivilege):
        conn.execute(LARGE_OBJECTS_SQL)       # needs the owner of the system functions; the catalog check reports it otherwise
    if extensions := list(extensions):
        if bad := [e for e in extensions if not _SCHEMA.match(e)]:
            raise ValueError(f"not an extension name: {bad}")
        _install_extensions(conn, extensions)
    return made


def _give_ext_away(*, own: bool, may_set: bool, new_from: str | None) -> str:
    """The commands that hand schema ext to the owner role. They leave this login's memberships as they were: changing the owner
    takes SET on the new one. ``new_from`` is the grantor of the grant that has to be made for it, which goes away again as a
    whole (the catalog check refuses an empty one); without it a grant is there already, and only its SET is switched."""
    alter = "ALTER SCHEMA ext OWNER TO pipeshub_owner;"
    if not own:
        return f"As a superuser: {alter}"
    if may_set:
        return f"Run: {alter}"
    if new_from is None:
        return (f"Run: BEGIN; GRANT pipeshub_owner TO CURRENT_USER WITH SET TRUE; {alter} "
                "REVOKE SET OPTION FOR pipeshub_owner FROM CURRENT_USER; COMMIT;")
    return (f"Run: BEGIN; GRANT pipeshub_owner TO CURRENT_USER WITH INHERIT FALSE, SET TRUE; {alter} "
            f"REVOKE pipeshub_owner FROM CURRENT_USER GRANTED BY {new_from}; COMMIT;")


def _install_extensions(conn: psycopg.Connection, extensions: list[str]) -> None:
    """Schema ``ext``, owned by the owner role, and the extensions in it; nothing when all of them are there.

    An administrator that is not a superuser holds only ADMIN on the role it created (PostgreSQL 16+), while creating a schema
    for that role takes SET and creating in it takes INHERIT. It grants itself both for this one transaction, so no committed
    state has the membership the catalog check refuses (37)."""
    present = {r[0] for r in conn.execute("SELECT extname FROM pg_extension")}
    if set(extensions) <= present and conn.execute("SELECT to_regnamespace('ext') IS NOT NULL").fetchone()[0]:
        return
    held = "SELECT grantor, grantor::regrole::text, inherit_option, set_option FROM pg_auth_members" \
           " WHERE roleid = 'pipeshub_owner'::regrole AND member = (SELECT oid FROM pg_roles WHERE rolname = current_user)"
    with conn.transaction():
        may_set, may_use = conn.execute("SELECT pg_has_role('pipeshub_owner', 'SET'), pg_has_role('pipeshub_owner', 'USAGE')").fetchone()
        borrow = not (may_set and may_use)
        before, lent = {}, []
        if borrow:
            # The REVOKE changes nothing (no role is a member of itself), but locks the role's memberships until the commit: nobody
            # can revoke one between the reading here and the restoring at the end. Its warning is not for the operator.
            conn.execute("SET LOCAL client_min_messages = error")
            conn.execute("REVOKE pipeshub_owner FROM pipeshub_owner")
            conn.execute("SET LOCAL client_min_messages TO DEFAULT")
            before = {oid: options for oid, _, *options in conn.execute(held)}
            # the server picks the grantor: this login, or a role it inherits ADMIN from
            conn.execute("GRANT pipeshub_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE")
            lent = conn.execute(held).fetchall()
        conn.execute("CREATE SCHEMA IF NOT EXISTS ext AUTHORIZATION pipeshub_owner")
        # Read after the CREATE, which leaves a schema that is already there, or that someone else just made, as it is.
        owner, ours, own = conn.execute("SELECT nspowner::regrole::text, nspowner = 'pipeshub_owner'::regrole,"
                                        " pg_has_role(nspowner, 'USAGE') FROM pg_namespace WHERE nspname = 'ext'").fetchone()
        if not ours:
            new_from = next((grantor for oid, grantor, *_ in lent if oid not in before), None)
            raise ValueError(f"schema ext belongs to {owner}, and the migrations need it to belong to pipeshub_owner. Drop it if it is "
                             f"empty, or give it away, and start this again. {_give_ext_away(own=own, may_set=may_set, new_from=new_from)}")
        for ext in extensions:
            conn.execute(sql.SQL("CREATE EXTENSION IF NOT EXISTS {} WITH SCHEMA ext").format(sql.Identifier(ext)))
        for oid, grantor, *options in lent:      # back to what it was, for the one membership that changed
            if oid not in before:
                revoke = ["REVOKE pipeshub_owner FROM CURRENT_USER GRANTED BY {}"]
            else:
                revoke = [f"REVOKE {name} OPTION FOR pipeshub_owner FROM CURRENT_USER GRANTED BY {{}}"
                          for name, now, was in zip(("INHERIT", "SET"), options, before[oid], strict=True) if now and not was]
            for statement in revoke:
                # fixed statements; the grantor is the catalog's own text of a role, already quoted as an identifier
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                conn.execute(sql.SQL(statement).format(sql.SQL(grantor)))


def main(argv: list[str]) -> int:
    url = os.environ.get("PG_ADMIN_URL", "").replace("postgresql+psycopg://", "postgresql://")
    if not url:
        print("bootstrap_roles: PG_ADMIN_URL is not set", file=sys.stderr)
        return 2
    tls.note_plaintext("PG_ADMIN_URL", url)
    schemas = argv[1].split(",") if len(argv) == 2 and argv[0] == "--vetted" else []
    if argv and not schemas:
        print("usage: python -m db.bootstrap_roles [--vetted schema,schema]   (PG_BOOTSTRAP_EXTENSIONS=vector,pg_trgm installs extensions)", file=sys.stderr)
        return 2
    extensions = [e for e in os.environ.get("PG_BOOTSTRAP_EXTENSIONS", "").split(",") if e]
    passwords = {role: os.environ[var] for role, var in {**PASSWORD_VARS, MONITOR: "PG_MONITOR_PASSWORD"}.items() if os.environ.get(var)}
    waived = os.environ.get("PG_BOOTSTRAP_ALLOW_NO_PASSWORD") == "1"
    with psycopg.connect(url, autocommit=True) as conn:
        try:
            made = bootstrap(conn, schemas, passwords, extensions, allow_no_password=waived)
        except MissingPassword as e:
            print(f"bootstrap_roles: {e}", file=sys.stderr)
            return 2
    print("bootstrap_roles: created " + (", ".join(made) or "nothing (layout already in place)"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
