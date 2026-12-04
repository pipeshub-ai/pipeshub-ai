import { expect } from 'chai';
import { readdirSync, readFileSync } from 'fs';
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

  it('the conversation epoch covers every column the PostgreSQL store reads, by the revision that adds it', () => {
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
    for (const col of ['is_temporary', 'expires_at', 'deleted_at', 'access_revoked_at']) {
      expect(addedBy.has(col), `${col} is added by a conversation revision`).to.equal(true);
      if (new RegExp(`\\b${col}\\b`).test(pg)) {
        expect(required, `a store that reads ${col} needs epoch ${addedBy.get(col)}`).to.be.at.least(
          addedBy.get(col) as number,
        );
      }
    }
  });
});
