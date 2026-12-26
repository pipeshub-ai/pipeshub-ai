// CI's Node gate: node scripts/coverage-gate.mjs UNIT ITEST CHECK, as test:coverage-gate in package.json calls it. Runs the
// unit tests and the store itests side by side, then one threshold check on the coverage of both. Together they take
// about 14 minutes on a 4-core runner where one after the other took 20.
//
// The itests write their coverage to a directory of their own until the unit run is over: npm test empties .c8_output when
// it starts and holds a floor for the unit tests alone (coverage:logic) when it ends. Both runs always finish, so a failing
// unit test does not hide a failing itest.
import { spawn } from 'node:child_process';
import { closeSync, cpSync, openSync, readFileSync, rmSync } from 'node:fs';

const ITEST_COVERAGE = '.c8_itest';
const ITEST_LOG = '.c8_itest.log';

const run = (command, args = [], options = {}) =>
  new Promise((resolve, reject) => {
    const child = spawn(command, args, { stdio: 'inherit', ...options });
    child.on('error', reject);
    child.on('close', (code) => resolve(code ?? 1));
  });

const [unitCommand, itestCommand, checkCommand] = process.argv.slice(2);
const itestScript = JSON.parse(readFileSync('package.json', 'utf8')).scripts[itestCommand.replace('npm run ', '')];
const redirected = itestScript.replace('NODE_V8_COVERAGE=.c8_output ', `NODE_V8_COVERAGE=${ITEST_COVERAGE} `);
if (redirected === itestScript) throw new Error(`${itestCommand} no longer sets NODE_V8_COVERAGE=.c8_output: update coverage-gate.mjs`);

for (const path of [ITEST_COVERAGE, ITEST_LOG]) rmSync(path, { recursive: true, force: true });
const log = openSync(ITEST_LOG, 'w');
// npm run puts node_modules/.bin on the PATH, so the script's own text runs as it is.
const itests = run(redirected, [], { shell: true, stdio: ['ignore', log, log] });
const unit = await run(unitCommand, [], { shell: true });
const itest = await itests;
closeSync(log);
const outcome = (code) => (code === 0 ? 'passed' : `failed (${code})`);
console.log(`\n=== Store itests (${itestCommand}) ===`);
process.stdout.write(readFileSync(ITEST_LOG));
console.log(`\n=== Unit tests: ${outcome(unit)}. Store itests: ${outcome(itest)}. ===`);

if (unit !== 0 || itest !== 0) {
  process.exitCode = 1;
} else {
  cpSync(ITEST_COVERAGE, '.c8_output', { recursive: true });
  process.exitCode = await run(checkCommand, [], { shell: true });
}
