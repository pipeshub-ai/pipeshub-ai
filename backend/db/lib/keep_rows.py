"""A downgrade that would drop rows nothing can bring back refuses while there are any."""
import re

from alembic import op

from db.lib.ddl import _ident

_STAY = "An earlier release runs on this schema, so leave it as it is"
_REVISION = re.compile(r"^[a-z]+_[0-9]{4}[a-z0-9_]*$")
_PREDICATE = re.compile(r"^(true|[a-z_]+( IS NULL)?)$")
_HOLE = re.compile(r"<<(\w+)>>")


def _matched(pattern: re.Pattern[str], value: str) -> str:
    if not pattern.fullmatch(value):
        raise ValueError(f"not allowed in a statement: {value!r}")
    return value


def _quoted(value: str) -> str:
    """``value`` as it stands inside a string literal of the ``DO $$`` block."""
    if "$$" in value or "\\" in value:
        raise ValueError(f"not allowed in a statement: {value!r}")
    return value.replace("'", "''")


def _fill(statement: str, **parts: str) -> str:
    """``statement`` with each ``<<name>>`` replaced by ``parts[name]``; the caller has checked or quoted every part."""
    return _HOLE.sub(lambda m: parts[m[1]], statement)


def refuse_while_rows(revision: str, table: str, lost: str, *, where: str = "true", name_orgs: bool = False, advice: str = _STAY) -> None:
    """Raises when ``table`` has a row for ``where``, in any organisation; ``name_orgs`` adds the ids of the first 20. The arguments are
    constants of the revision.

    Row security is lifted for the look alone: under it the migrate login would see no row and drop everything."""
    parts = {"table": _ident(table), "where": _matched(_PREDICATE, where)}
    orgs = (_fill("(SELECT ' (organisations: ' || string_agg(org_id, ', ' ORDER BY org_id) || ')' "
                  "FROM (SELECT DISTINCT org_id FROM <<table>> WHERE <<where>> ORDER BY 1 LIMIT 20) o)", **parts)
            if name_orgs else "''")
    # Every argument is checked before the first statement is sent.
    look = _fill("""DO $$ BEGIN
  IF row_security_active('<<table>>') THEN
    RAISE EXCEPTION '<<revision>> downgrade: row security hides the rows of <<table>>';
  END IF;
  IF EXISTS (SELECT 1 FROM <<table>> WHERE <<where>>) THEN
    RAISE EXCEPTION USING MESSAGE = '<<revision>> downgrade refused, it would lose <<lost>>' || <<orgs>> || '. <<advice>>';
  END IF;
END $$""", **parts, revision=_matched(_REVISION, revision), lost=_quoted(lost), orgs=orgs, advice=_quoted(advice))
    op.execute(_fill("ALTER TABLE <<table>> NO FORCE ROW LEVEL SECURITY", **parts))
    op.execute(look)
    op.execute(_fill("ALTER TABLE <<table>> FORCE ROW LEVEL SECURITY", **parts))
