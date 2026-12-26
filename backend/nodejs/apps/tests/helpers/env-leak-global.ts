/**
 * Loaded by .mocharc.yaml `require` (last, so the other global helpers' settings are the starting point): fails a test
 * file that leaves `process.env` changed after it ends.
 *
 * A key a file sets, changes or deletes and does not put back is seen by every later file in the same worker, so a
 * test then passes or fails by the order the files ran in (an `ENVELOPE_SIGN` left set made a later file publish the
 * signed message shape and fail). Each file's environment at its end is compared with the one the file found when it
 * was loaded (the previous file's end in that worker), so a change made at load time counts too; a difference fails
 * the file's root `afterAll`, naming the file and the keys. Values are never printed: they can be secrets.
 *
 * In parallel mode (the default) each file is its own run and is named. A serial run (`--no-parallel`) has one root
 * `afterAll`: the change is reported for the run, with how many files it ran. A file with no test to run gets no hooks,
 * so its change is reported with the next file that runs one.
 *
 * Restore what a test changes with `tests/helpers/env-guard.ts` (`envGuard`), or save and put back the keys it sets.
 * A file that cannot do that yet is listed in `KNOWN_LEAKS` with the keys and the reason; the list only shrinks.
 */
import path from 'node:path';
import type { Context } from 'mocha';

type Env = Record<string, string | undefined>;
type KnownLeaks = Readonly<Record<string, { keys: readonly string[]; reason: string }>>;

/** Files that still leave keys behind, by path from `backend/nodejs/apps`, with why. Shrink it; never add silently. */
export const KNOWN_LEAKS: KnownLeaks = {};

const ROOT = path.resolve(__dirname, '../..');

/** Keys no test file sets, so none is to blame, each with who sets it. */
const NOT_A_TEST_FILE: Readonly<Record<string, string>> = {
  STRAY_ASYNC_ERRORS_DIR: "the runner: stray-async-errors-global's mochaGlobalSetup, for the whole run",
  VIPSHOME: 'libvips, from native code, the first time sharp is loaded in a process',
};

const snapshot = (): Env => ({ ...process.env });

/** The keys whose value differs between *before* and *after*, each with what happened to it. */
export const changedKeys = (before: Env, after: Env): string[] =>
  [...new Set([...Object.keys(before), ...Object.keys(after)])]
    .filter((key) => before[key] !== after[key])
    .sort()
    .map((key) => `${key} (${before[key] === undefined ? 'set' : after[key] === undefined ? 'deleted' : 'changed'})`);

/** The keys *files* left changed that no entry of theirs in *leaks* lists. */
export const unlistedChanges = (
  files: readonly string[],
  before: Env,
  after: Env,
  leaks: KnownLeaks = KNOWN_LEAKS,
): string[] => {
  const known = new Set([...Object.keys(NOT_A_TEST_FILE), ...files.flatMap((file) => leaks[file]?.keys ?? [])]);
  return changedKeys(before, after).filter((entry) => !known.has(entry.slice(0, entry.indexOf(' '))));
};

/** Root hooks with their own state; `mochaHooks` is the suite's. */
export const createEnvLeakHooks = () => {
  // What the environment was when the next test file was loaded: these hooks' creation, then each file's end.
  let baseline: Env = snapshot();
  let files: string[] = [];
  return {
    beforeAll(): void {
      files = [];
    },
    beforeEach(this: Context): void {
      const file = this.currentTest?.file;
      if (file === undefined) return;
      const name = path.relative(ROOT, file);
      if (files[files.length - 1] !== name) files.push(name);
    },
    afterAll(): void {
      const before = baseline;
      baseline = snapshot();
      const keys = unlistedChanges(files, before, baseline);
      if (keys.length === 0) return;
      // A serial run has one root afterAll: name the count, not thousands of files.
      const where = files.length === 1 ? files[0] : `one of the ${files.length} files of this run`;
      throw new Error(
        `${where} left process.env changed: ${keys.join(', ')}. ` +
          'Restore what a test sets (tests/helpers/env-guard.ts) before the file ends. ' +
          'Mocha runs no hooks for a file with no test to run (all skipped, or none matching --grep), so the key may ' +
          'come from such a file that ran just before.',
      );
    },
  };
};

export const mochaHooks = createEnvLeakHooks();
