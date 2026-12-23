import { expect } from 'chai';
import { spawnSync } from 'child_process';
import { join } from 'path';
import type { PolicyUse } from './support/memory-policy-analysis';

/**
 * Memory policy stays out of persistence: the memory module decides what a run is given and may write (the pin for
 * each audience), and a store only persists what it is handed. No file under the repositories or the adapters may use
 * a memory policy function, however it reaches it. The analysis uses the TypeScript compiler and its type checker
 * (`support/memory-policy-analysis.ts`).
 */

const APPS = join(__dirname, '..', '..', '..');
const SRC = join(APPS, 'src');
const SCOPES = ['libs/repositories', 'modules/agent-harness/adapters'];
const FIX = join(SRC, 'libs', 'repositories', '__memory_policy_fixtures__');
const D = "'../../../modules/agent-harness/domain/memory'";

/** The memory rules that decide what a run is given or may write: the memory module's alone. */
const POLICY = [
  'memoryPin',
  'memoryPins',
  'writeScopes',
  'recallCandidates',
  'currentRecallable',
  'recallableFor',
  'learnedFromNothing',
  'settlement',
];

/** Ways a store could reach a policy function: each must be found. */
const BYPASSES: Record<string, string> = {
  named_import: `import { memoryPin } from ${D};\nexport const f = () => memoryPin(undefined, true);`,
  alias_import: `import { writeScopes as scopes } from ${D};\nexport const f = scopes;`,
  namespace_import: `import * as m from ${D};\nexport const f = () => m.memoryPins(undefined);`,
  import_equals: `import m = require(${D});\nexport const f = () => m.settlement;`,
  require_call: `const m = require(${D});\nexport const f = () => m.memoryPin;`,
  dynamic_import: `export const f = async () => (await import(${D})).recallCandidates;`,
  barrel_reexport: `import { memoryPin as p } from './barrel';\nexport const f = p;`,
  local_alias: `import { recallableFor } from ${D};\nconst check = recallableFor;\nexport const f = check;`,
  element_access: `import * as m from ${D};\nexport const f = () => m['memoryPin'](undefined, true);`,
  wildcard_reexport: `export * from ${D};`,
  namespace_reexport: `export * as memory from ${D};`,
};

/** What a store may take from the memory domain: types and data, never a rule. */
const ALLOWED: Record<string, string> = {
  type_import: `import type { MemoryPin, MemoryEntry } from ${D};\nexport type T = [MemoryPin, MemoryEntry];`,
  ordering: `import { newestFirst, MEMORY_SCOPES } from ${D};\nexport const f = [newestFirst, MEMORY_SCOPES];`,
  element_access_data: `import * as m from ${D};\nexport const f = m['MEMORY_SCOPES'];`,
  type_reexport: `export type * from ${D};`,
};

const fixtures = (): Record<string, string> => ({
  [join(FIX, 'barrel.ts')]: `export { memoryPin } from ${D};\n`,
  ...Object.fromEntries(
    Object.entries({ ...BYPASSES, ...ALLOWED }).map(([name, text]) => [join(FIX, `${name}.ts`), `${text}\nexport {};\n`]),
  ),
});

describe('memory policy stays out of persistence', function () {
  // One type-checked program of the stores and what they import, in a child process.
  this.timeout(180_000);
  let uses: PolicyUse[] = [];

  before(() => {
    const run = spawnSync(process.execPath, ['-r', 'ts-node/register', join(__dirname, 'support', 'memory-policy-analysis.cli.ts')], {
      cwd: APPS,
      input: JSON.stringify({
        src: SRC,
        tsconfig: join(APPS, 'tsconfig.json'),
        scopes: SCOPES,
        policyModule: 'modules/agent-harness/domain/memory',
        policy: POLICY,
        extra: fixtures(),
      }),
      env: { ...process.env, TS_NODE_PROJECT: join(APPS, 'tsconfig.test.json'), TS_NODE_TRANSPILE_ONLY: 'true' },
      maxBuffer: 16 * 1024 * 1024,
      encoding: 'utf8',
    });
    if (run.status !== 0) throw new Error(`the memory policy analysis failed (${String(run.status)}): ${run.stderr.slice(0, 2000)}`);
    uses = JSON.parse(run.stdout) as PolicyUse[];
  });

  const fixture = (name: string): string => `libs/repositories/__memory_policy_fixtures__/${name}.ts`;

  it('no repository or adapter uses a memory policy function: stores persist the pin they are handed', () => {
    const offenders = uses
      .filter((use) => !use.file.startsWith('libs/repositories/__memory_policy_fixtures__/'))
      .map((use) => `${use.file}:${String(use.line)} ${use.what}`);
    expect(offenders, 'decide memory policy in the memory module (application/memory-service.ts, the admission step)').to.deep.equal([]);
  });

  describe('the analysis (negative controls)', () => {
    for (const name of Object.keys(BYPASSES)) {
      it(`finds the use in ${name}`, () => {
        expect(uses.filter((use) => use.file === fixture(name)), BYPASSES[name]).to.not.be.empty;
      });
    }
    for (const name of Object.keys(ALLOWED)) {
      it(`finds no use in ${name}`, () => {
        expect(uses.filter((use) => use.file === fixture(name)), ALLOWED[name]).to.deep.equal([]);
      });
    }
  });
});
