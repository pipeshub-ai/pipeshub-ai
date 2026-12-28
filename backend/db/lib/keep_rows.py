"""A downgrade that would drop rows nothing can bring back refuses while there are any."""
from alembic import op

_STAY = "An earlier release runs on this schema, so leave it as it is"


def refuse_while_rows(revision: str, table: str, lost: str, *, where: str = "true", name_orgs: bool = False, advice: str = _STAY) -> None:
    """Raises when ``table`` has a row for ``where``, in any organisation; ``name_orgs`` adds the ids of the first 20. The arguments are
    constants of the revision.

    Row security is lifted for the look alone: under it the migrate login would see no row and drop everything."""
    orgs = (f"(SELECT ' (organisations: ' || string_agg(org_id, ', ' ORDER BY org_id) || ')' "
            f"FROM (SELECT DISTINCT org_id FROM {table} WHERE {where} ORDER BY 1 LIMIT 20) o)") if name_orgs else "''"
    op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""DO $$ BEGIN
  IF row_security_active('{table}') THEN
    RAISE EXCEPTION '{revision} downgrade: row security hides the rows of {table}';
  END IF;
  IF EXISTS (SELECT 1 FROM {table} WHERE {where}) THEN
    RAISE EXCEPTION USING MESSAGE = '{revision} downgrade refused, it would lose {lost}' || {orgs} || '. {advice}';
  END IF;
END $$""")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
