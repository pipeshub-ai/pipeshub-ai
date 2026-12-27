import { expect } from 'chai';
import { readdirSync, readFileSync, statSync } from 'fs';
import { join } from 'path';
import { schemaRequirements } from '../../../src/libs/repositories/doc-store';

const VERSIONS = join(__dirname, '../../../../../db/versions');

/** The head revision number of a schema branch, and the highest `min_code_epoch` any of its revisions sets. */
function branchOf(name: string): { head: number; minCode: number } {
  const files = readdirSync(join(VERSIONS, name)).filter((f) =>
    /^\d{4}_.*\.py$/.test(f),
  );
  let head = 0,
    minCode = 0;
  for (const f of files) {
    head = Math.max(head, Number(f.slice(0, 4)));
    const m = /^min_code_epoch\s*=\s*(\d+)/m.exec(
      readFileSync(join(VERSIONS, name, f), 'utf8'),
    );
    if (m) minCode = Math.max(minCode, Number(m[1]));
  }
  return { head, minCode };
}

describe('doc-store schema epochs follow the migrations', () => {
  const saved = process.env.DOC_STORE_MONGO_REPOS;
  before(() => delete process.env.DOC_STORE_MONGO_REPOS);
  after(() => {
    if (saved === undefined) delete process.env.DOC_STORE_MONGO_REPOS;
    else process.env.DOC_STORE_MONGO_REPOS = saved;
  });

  it('no branch needs a revision it does not have, and no code epoch is below a revision min_code_epoch', () => {
    for (const [name, req] of Object.entries(schemaRequirements())) {
      let branch: { head: number; minCode: number };
      try {
        branch = branchOf(name);
      } catch {
        continue; // a branch this build does not ship (an edition's own location)
      }
      expect(req.requires, `${name}: requires`).to.be.at.most(branch.head);
      expect(req.code, `${name}: code`).to.be.at.least(branch.minCode);
      expect(req.code, `${name}: code`).to.be.at.least(req.requires);
    }
  });

  it('the conversation code needs the conversation head: it reads every column up to it', () => {
    expect(schemaRequirements().conversation?.requires).to.equal(
      branchOf('conversation').head,
    );
  });

  it('so does the dashboards code: its store reads and writes every column of its tables', () => {
    expect(schemaRequirements().dashboards?.requires).to.equal(
      branchOf('dashboards').head,
    );
  });

  it('the conversation epoch covers every column a conversation revision adds that the PostgreSQL store names', () => {
    const dir = join(VERSIONS, 'conversation');
    const addedBy = new Map<string, number>();
    for (const f of readdirSync(dir).filter((x) => /^\d{4}_.*\.sql$/.test(x))) {
      const text = readFileSync(join(dir, f), 'utf8');
      for (const m of text.matchAll(/ADD COLUMN(?: IF NOT EXISTS)?\s+([a-z_]+)/gi)) {
        addedBy.set(m[1], Math.max(addedBy.get(m[1]) ?? 0, Number(f.slice(0, 4))));
      }
    }
    const pg = readFileSync(
      join(__dirname, '../../../src/libs/repositories/conversation/pg.ts'),
      'utf8',
    );
    const required = schemaRequirements().conversation?.requires ?? 0;
    expect(addedBy.size, 'the revisions add columns').to.be.greaterThan(0);
    expect(addedBy.has('is_temporary'), 'the parse sees the temporary chat columns').to.equal(true);
    for (const [col, revision] of addedBy) {
      if (new RegExp(`\\b${col}\\b`).test(pg)) {
        expect(required, `a store that names ${col} needs epoch ${revision}`).to.be.at.least(revision);
      }
    }
  });

  it('the harness epoch covers every table a harness revision creates that the Node code names', () => {
    const dir = join(VERSIONS, 'harness');
    const createdBy = new Map<string, number>();
    for (const f of readdirSync(dir).filter((x) => /^\d{4}_.*\.sql$/.test(x))) {
      const text = readFileSync(join(dir, f), 'utf8');
      for (const m of text.matchAll(/CREATE TABLE(?: IF NOT EXISTS)?\s+harness\.([a-z_]+)/gi)) {
        createdBy.set(m[1]!, Number(f.slice(0, 4)));
      }
    }
    const sources: string[] = [];
    const walk = (d: string): void => {
      for (const e of readdirSync(d)) {
        const full = join(d, e);
        if (statSync(full).isDirectory()) walk(full);
        else if (e.endsWith('.ts')) sources.push(readFileSync(full, 'utf8'));
      }
    };
    walk(join(__dirname, '../../../src'));
    const code = sources.join('\n');
    const required = schemaRequirements().harness?.requires ?? 0;
    expect(createdBy.has('memories'), 'the parse sees the harness tables').to.equal(true);
    for (const [table, revision] of createdBy) {
      if (new RegExp(`\\bharness\\.${table}\\b`).test(code)) {
        expect(required, `code that names harness.${table} needs epoch ${revision}`).to.be.at.least(revision);
      }
    }
  });
});
