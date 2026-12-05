/**
 * The PostgreSQL org erase classifies every table of the document store that holds an organisation's rows: removed with it,
 * or kept for a stated reason. Read from the checked-in schema surface (backend/db/surface.snapshot.txt), so a migration
 * that adds such a table fails here until someone decides what an erase does with it.
 */
import { expect } from 'chai';
import fs from 'node:fs';
import path from 'node:path';
import { DOC_SCHEMAS, ORG_TABLES } from '../../../../src/libs/repositories/org-erase/pg';

const SNAPSHOT = path.resolve(__dirname, '../../../../../../db/surface.snapshot.txt');

function orgTablesInSurface(): string[] {
  const tables = new Set<string>();
  for (const line of fs.readFileSync(SNAPSHOT, 'utf8').split('\n')) {
    const col = /^column (\w+)\.(\w+)\.org_id /.exec(line);
    if (col && DOC_SCHEMAS.includes(col[1] as string)) tables.add(`${col[1]}.${col[2]}`);
  }
  return [...tables].sort();
}

describe('PostgreSQL org erase: table classification', () => {
  it('every document-store table with an org_id is erased or kept with a reason', () => {
    const surface = orgTablesInSurface();
    expect(surface.length, 'the snapshot lists the tables').to.be.greaterThan(20);
    expect(surface.filter((t) => !(t in ORG_TABLES)), 'unclassified tables').to.deep.equal([]);
  });

  it('gives each kept table a reason', () => {
    for (const [table, what] of Object.entries(ORG_TABLES))
      if (what !== 'erase') expect(what.keep.length, table).to.be.greaterThan(20);
  });

  it('keeps the tombstone and the change log a rollback reads', () => {
    expect(ORG_TABLES['identity.orgs']).to.not.equal('erase');
    expect(ORG_TABLES['platform.docstore_changes']).to.not.equal('erase');
  });
});
