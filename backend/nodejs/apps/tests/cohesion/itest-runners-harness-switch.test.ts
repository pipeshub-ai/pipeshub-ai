import { expect } from 'chai';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

/**
 * The store itests run with `mocha --no-config`, so the suite's harness-on helper
 * (tests/helpers/harness-switch-env-global.ts) never loads, and the harness is off unless
 * an install turns it on. A runner that left the switch unset ran the harness itests with
 * the harness off: no worker credential was provisioned and no `/review` was expanded.
 *
 * The same holds for telemetry: its metrics backend is chosen when the first module loads, and where the
 * edition default is off it is a no-op that serializes to nothing, so the helper that turns it on is
 * required, and before the harness helper (which loads the harness config and with it the backend).
 */
const APPS = join(__dirname, '../..');
const REPO = join(APPS, '../../..');

const runners: Array<[string, string]> = [
  ['package.json test:itest', (JSON.parse(readFileSync(join(APPS, 'package.json'), 'utf8')) as { scripts: Record<string, string> }).scripts['test:itest'] ?? ''],
  [
    'deployment/docker-compose/tests/agent_harness_replset_test.sh',
    readFileSync(join(REPO, 'deployment/docker-compose/tests/agent_harness_replset_test.sh'), 'utf8'),
  ],
];

/** The helpers a runner's mocha command requires, in order; comment lines are not part of the command. */
const requiredHelpers = (text: string): string[] => {
  const code = text
    .split('\n')
    .filter((line) => !line.trimStart().startsWith('#'))
    .join('\n');
  const mocha = code.slice(Math.max(code.indexOf('mocha '), 0));
  return [...mocha.matchAll(/--require\s+\S*?\/([\w.-]+\.ts)/g)].map((m) => m[1]!);
};

describe('the store itest runners turn the harness on', () => {
  for (const [name, text] of runners) {
    it(`${name} sets AGENT_HARNESS_WORKER_ENABLED=true beside its --no-config mocha`, () => {
      expect(text).to.include('--no-config');
      expect(text).to.include('require-itest-stores.ts');
      expect(text).to.match(/(^|\s)AGENT_HARNESS_WORKER_ENABLED=true(\s|$)/m);
    });
  }

  for (const [name, text] of runners) {
    it(`${name} turns telemetry on before the harness helper loads`, () => {
      const order = requiredHelpers(text);
      expect(order, 'telemetry-env-global.ts is required by the mocha command').to.include('telemetry-env-global.ts');
      expect(order.indexOf('telemetry-env-global.ts')).to.be.lessThan(order.indexOf('harness-switch-env-global.ts'));
    });
  }

  it('reads the helpers the mocha command requires, not words in a comment', () => {
    const commented = '# --require ./tests/helpers/telemetry-env-global.ts\nnpx mocha --no-config \\\n  --require ./tests/helpers/harness-switch-env-global.ts \\\n  --exit\n';
    expect(requiredHelpers(commented)).to.deep.equal(['harness-switch-env-global.ts']);
  });
});
