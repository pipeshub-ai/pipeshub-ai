/**
 * CIT-03: only the verifier writes a citation's verification row. Nothing outside the repository reaches its writer,
 * its stores or its model; only the verifier's write path (CIT-3) is in `VERIFIERS`.
 */
import { expect } from 'chai';
import { readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';

const SRC = join(__dirname, '../../../src');
const REPOSITORY = 'libs/repositories/citation-verification/';
const MODEL = 'modules/enterprise_search/schema/citation.verification.schema.ts';
/** Modules that act as the verifier: it records the Python verifier's results. */
const VERIFIERS: readonly string[] = [
  'modules/enterprise_search/services/citation-verifier.service.ts',
  // MEM-V2-CIT-3b: the triggers record results through the service and delete the sweep's orphan rows.
  'modules/enterprise_search/services/citation-verification-triggers.ts',
];

const WRITE_PATHS =
  /\b(getCitationVerificationWriter|MongoCitationVerificationStore|PgCitationVerificationStore|CitationVerificationModel|recordVerification)\b|citation_verifications|citationVerifications|citation\.verification\.schema|['"`]CitationVerification['"`]/;
/** Name the collection or table only to copy the rows as stored (the docstore migration, its table types), to delete them with the org, or to say a backup leaves them out. */
const COPIES = new Set([
  'scripts/docstore-migrate/mapping/conversation.ts',
  'libs/repositories/org-erase/pg.ts',
  'modules/agent-harness/domain/principal-erasure.ts',
  'modules/agent-harness/domain/session-erasure.ts',
  'modules/agent-harness/domain/session-backup.ts',
  'libs/repositories/generated/docstore-tables.ts',
]);

const sources = (directory: string): string[] =>
  readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) return sources(path);
    return entry.name.endsWith('.ts') ? [path] : [];
  });

export const writersOf = (files: ReadonlyArray<{ path: string; text: string }>): string[] =>
  files
    .filter(({ path }) => !path.startsWith(REPOSITORY) && path !== MODEL && !COPIES.has(path) && !VERIFIERS.includes(path))
    .filter(({ text }) => text.split('\n').some((line) => !/^\s*(\/\/|\*|\/\*)/.test(line) && WRITE_PATHS.test(line)))
    .map(({ path }) => path)
    .sort();

describe('CIT-03: only the verifier writes citation verification rows', () => {
  it('no module outside the repository reaches its writer, stores, model or table', () => {
    const files = sources(SRC).map((file) => ({ path: relative(SRC, file), text: readFileSync(file, 'utf8') }));
    expect(writersOf(files)).to.deep.equal([]);
  });

  it('would name a module that reached the writer, the model or the table (negative control)', () => {
    expect(
      writersOf([
        { path: 'modules/x/a.ts', text: "import { getCitationVerificationWriter } from '../../libs/repositories/citation-verification';" },
        { path: 'modules/x/b.ts', text: "await db.collection('citationVerifications').updateOne(f, u);" },
        { path: 'modules/x/c.ts', text: "await k.query('UPDATE conversation.citation_verifications SET status = $1');" },
        { path: 'modules/x/d.ts', text: "import { getCitationVerificationReader } from '../../libs/repositories/citation-verification';" },
        { path: 'modules/x/e.ts', text: "await mongoose.model('CitationVerification').updateOne(f, u);" },
        { path: `${REPOSITORY}pg.ts`, text: 'recordVerification(' },
      ]),
    ).to.deep.equal(['modules/x/a.ts', 'modules/x/b.ts', 'modules/x/c.ts', 'modules/x/e.ts']);
  });
});
