/**
 * Ratchet for the Mongo driver helpers (libs/repositories/mongo.ts: `toDriverId`, `sessionOf`, ...). They hand out
 * MongoDB driver values (an ObjectId, a ClientSession), so code that imports them outside libs/repositories still
 * depends on MongoDB even when it imports no Mongoose. The list of such files may only shrink. The baseline is
 * mongo-driver-helpers-baseline.json; when a file stops importing them the test fails until it is re-recorded:
 *
 *   SEAM_RATCHET_UPDATE=1 npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --no-config --require ts-node/register --exit tests/libs/repositories/mongo-driver-helpers-ratchet.test.ts
 *
 * A type-only import is not counted: it loads nothing.
 *
 * Source files a downstream build adds under src/ are recorded in a file of the same name under the directories in
 * SEAM_BASELINE_DIRS (separated by the path delimiter; default none), as the Mongoose seam ratchet does; the committed
 * baseline lists only this repository's own files.
 */
import { expect } from 'chai';
import fs from 'fs';
import path from 'path';
import ts from 'typescript';

const SRC = path.resolve(__dirname, '../../../src');
const BASELINE = path.resolve(__dirname, 'mongo-driver-helpers-baseline.json');

const HELPERS = path.join(SRC, 'libs/repositories/mongo');

/** The files listed in a `mongo-driver-helpers-baseline.json` under any of `dirs` (a missing directory lists none). */
export function extraBaseline(dirs: string[], committed: string = BASELINE): string[] {
  const out = new Set<string>();
  const self = fs.existsSync(committed) ? fs.realpathSync(committed) : path.resolve(committed);
  const visit = (dir: string): void => {
    if (!fs.existsSync(dir)) return;
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) visit(full);
      // The committed baseline is never its own extra record, even when its directory is listed.
      else if (entry.name === path.basename(BASELINE) && fs.realpathSync(full) !== self) for (const f of JSON.parse(fs.readFileSync(full, 'utf8')) as string[]) out.add(f);
    }
  };
  for (const dir of dirs) visit(dir);
  return [...out].sort();
}

const extraDirs = (): string[] => (process.env.SEAM_BASELINE_DIRS ?? '').split(path.delimiter).filter(Boolean);

/** Whether an import in `fileName` names libs/repositories/mongo (a relative path, or through the `@/` alias). */
const isDriverHelpers = (spec: string, fileName: string): boolean => {
  if (spec.startsWith('@/')) return path.join(SRC, spec.slice(2)) === HELPERS;
  if (spec.startsWith('.')) return path.resolve(path.dirname(fileName), spec) === HELPERS;
  return false;
};

function walk(dir: string, out: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(full, out);
    else if (entry.name.endsWith('.ts') && !entry.name.endsWith('.d.ts')) out.push(full);
  }
  return out;
}

/** Whether a source file loads the driver helpers (a value import, not only types). */
export function importsDriverHelpers(text: string, fileName = path.join(SRC, 'modules/x/x.ts')): boolean {
  const sf = ts.createSourceFile(fileName, text, ts.ScriptTarget.Latest, true);
  let found = false;
  sf.forEachChild((node) => {
    if (!ts.isImportDeclaration(node) || !ts.isStringLiteral(node.moduleSpecifier)) return;
    if (!isDriverHelpers(node.moduleSpecifier.text, fileName)) return;
    const c = node.importClause;
    if (!c) return void (found = true); // import '.../mongo' runs the module
    if (c.isTypeOnly) return;
    if (c.name) return void (found = true);
    const b = c.namedBindings;
    if (b && ts.isNamespaceImport(b)) return void (found = true);
    if (b && ts.isNamedImports(b) && b.elements.some((e) => !e.isTypeOnly)) found = true;
  });
  return found;
}

export function scan(): string[] {
  const out: string[] = [];
  for (const file of walk(SRC).sort()) {
    const rel = path.relative(SRC, file).split(path.sep).join('/');
    // The repositories are where the helpers belong.
    if (/(^|\/)libs\/repositories\//.test(rel)) continue;
    if (importsDriverHelpers(fs.readFileSync(file, 'utf8'), file)) out.push(rel);
  }
  return out;
}

describe('repository seam ratchet: Mongo driver helpers outside the repositories', function () {
  this.timeout(60000);

  it('only shrinks against the committed baseline', () => {
    const now = scan();
    const extra = extraBaseline(extraDirs());
    if (process.env.SEAM_RATCHET_UPDATE === '1') {
      const committed: string[] = fs.existsSync(BASELINE) ? JSON.parse(fs.readFileSync(BASELINE, 'utf8')) : [];
      if (fs.existsSync(BASELINE)) {
        const grew = now.filter((f) => !committed.includes(f) && !extra.includes(f));
        if (grew.length) throw new Error(`refusing to record growth:\n${grew.join('\n')}`);
      }
      // Only this repository's own files: the extra directories keep their own record, and an entry
      // already committed stays committed even when an extra record repeats it.
      fs.writeFileSync(BASELINE, JSON.stringify(now.filter((f) => committed.includes(f) || !extra.includes(f)), null, 2) + '\n');
      return;
    }
    const base: string[] = [...JSON.parse(fs.readFileSync(BASELINE, 'utf8')), ...extra];
    expect(
      now.filter((f) => !base.includes(f)),
      'New use of the Mongo driver helpers outside libs/repositories. Call a repository method instead.',
    ).to.deep.equal([]);
    expect(
      base.filter((f) => !now.includes(f) && !extra.includes(f)),
      'Use of the Mongo driver helpers shrank. Lock it in: SEAM_RATCHET_UPDATE=1 (see the header of this file)',
    ).to.deep.equal([]);
    expect(
      extra.filter((f) => !now.includes(f)),
      'Use of the Mongo driver helpers shrank in a file recorded under SEAM_BASELINE_DIRS. Remove it from that ' +
        'directory\'s mongo-driver-helpers-baseline.json (SEAM_RATCHET_UPDATE writes only the committed baseline)',
    ).to.deep.equal([]);
  });

  it('sees value imports and ignores type-only ones', () => {
    // written from src/modules/x/x.ts
    expect(importsDriverHelpers("import { toDriverId } from '../../libs/repositories/mongo';")).to.equal(true);
    expect(importsDriverHelpers("import { sessionOf } from '@/libs/repositories/mongo';")).to.equal(true);
    expect(importsDriverHelpers("import * as m from '../../libs/repositories/mongo';")).to.equal(true);
    expect(importsDriverHelpers("import { type X, toDriverId } from '../../libs/repositories/mongo';")).to.equal(true);
    expect(importsDriverHelpers("import type { X } from '../../libs/repositories/mongo';")).to.equal(false);
    expect(importsDriverHelpers("import { type X } from '../../libs/repositories/mongo';")).to.equal(false);
    expect(importsDriverHelpers("import { a } from '../../libs/repositories/mongo-ish';")).to.equal(false);
    expect(importsDriverHelpers("import { a } from './mongo';")).to.equal(false);
    expect(walk(SRC).length).to.be.greaterThan(500);
  });

  it('adds the files recorded under SEAM_BASELINE_DIRS to the committed baseline', () => {
    const dir = fs.mkdtempSync(path.join(process.env.TMPDIR ?? '.', 'driver-baseline-'));
    try {
      fs.mkdirSync(path.join(dir, 'nested'));
      fs.writeFileSync(path.join(dir, 'nested', path.basename(BASELINE)), JSON.stringify(['x/b.ts', 'x/a.ts']));
      fs.writeFileSync(path.join(dir, 'other-baseline.json'), JSON.stringify(['ignored.ts']));
      expect(extraBaseline([dir])).to.deep.equal(['x/a.ts', 'x/b.ts']);
      expect(extraBaseline([path.join(dir, 'missing')])).to.deep.equal([]);
      expect(extraBaseline([])).to.deep.equal([]);
      // The committed file is never read back as an extra record, also through a symlinked directory.
      const own = path.join(dir, 'own');
      fs.mkdirSync(own);
      fs.writeFileSync(path.join(own, path.basename(BASELINE)), JSON.stringify(['x/own.ts']));
      fs.symlinkSync(path.resolve(own), path.join(dir, 'own-link'));
      const committed = path.join(own, path.basename(BASELINE));
      expect(extraBaseline([own, path.join(dir, 'own-link')], committed)).to.deep.equal([]);
      expect(extraBaseline([dir], committed)).to.deep.equal(['x/a.ts', 'x/b.ts']);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
