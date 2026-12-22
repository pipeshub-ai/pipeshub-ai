/**
 * Loaded via .mocharc.yaml `require`: root hooks for every test file.
 *
 * `Logger.getInstance()` is one root per process (named loggers inherit from it), and modules keep the instance they
 * were given at load. A test that
 * assigns `instance.warn = ...` (rather than stubbing `Logger.prototype`) leaves an own property that shadows the class
 * method for every later file in the same mocha worker, so a later `sinon.stub(Logger.prototype, 'warn')` never sees a
 * call. Such a test is named, the shared logger is put back so that the tests after it are spared, and the run fails once, when the tests are done.
 *
 * A test may give itself a fresh root (`Logger.instance = null`, then `getInstance()`) to check formats on a clean one.
 * The modules loaded before it keep their named loggers on the first root, so the first root is put back after the
 * test: left replaced, a later test that sets the level on `getInstance()` sets it on the new root only, and the lines
 * of those modules (the error middleware's `http.request.error`) stay at whatever level the first root was left at.
 *
 * The first root's level and transports go back to what they were before any file's own hooks ran, at the end of each
 * file: a file may set them in `before()` for all its tests (authtoken.service.test.ts sets `error`, a CLI test sends
 * the console to stderr), but the next file in the worker starts from the worker's first state. Parallel mode runs the
 * root `beforeAll` before each file; a serial run runs it once, so the restore also runs after a file's last test.
 */
import path from 'node:path';

const LEVELS = ['error', 'warn', 'info', 'debug'];
const offenders: string[] = [];
const loggerModule = (): { Logger?: { instance?: object } } | undefined => {
  const key = Object.keys(require.cache).find((k) =>
    k.endsWith(path.join('libs', 'services', 'logger.service.ts')),
  );
  return key ? (require.cache[key]?.exports as { Logger?: { instance?: object } }) : undefined;
};

type LoggerLike = Record<string, unknown> & { children?: Map<string, LoggerLike> };

type WinstonLike = { level: string; transports: object[]; add(t: object): unknown; remove(t: object): unknown };

/** The root the modules of this worker took their loggers from, with its level and transports before any file's hooks. */
let first: { root: object; level: string; transports: object[] } | undefined;

const captureFirstRoot = (): void => {
  const root = loggerModule()?.Logger?.instance as { logger?: Partial<WinstonLike> } | undefined;
  if (first || !root?.logger?.transports) return;
  first = { root, level: root.logger.level as string, transports: [...root.logger.transports] };
};

const restoreFirstRootState = (): void => {
  if (!first) return;
  const { level, transports } = first;
  const winston = (first.root as { logger: WinstonLike }).logger;
  winston.level = level;
  for (const t of winston.transports.filter((t) => !transports.includes(t))) winston.remove(t);
  for (const t of transports.filter((t) => !winston.transports.includes(t))) winston.add(t);
};

const lastTestOfFile = new WeakMap<Mocha.Suite, Map<string | undefined, Mocha.Test>>();
const isLastTestOfItsFile = (test: Mocha.Test | undefined): boolean => {
  let root = test?.parent;
  while (root?.parent) root = root.parent;
  if (!test || !root) return false;
  let last = lastTestOfFile.get(root);
  if (!last) {
    const found = new Map<string | undefined, Mocha.Test>();
    // Mocha runs a suite's tests before its child suites; a pending test runs no hooks.
    const walk = (suite: Mocha.Suite): void => {
      for (const t of suite.tests) if (!t.isPending()) found.set(t.file, t);
      suite.suites.forEach(walk);
    };
    walk(root);
    lastTestOfFile.set(root, (last = found));
  }
  return last.get(test.file) === test;
};

export const mochaHooks = {
  beforeAll(): void {
    captureFirstRoot();
    restoreFirstRootState();
  },
  beforeEach(): void {
    captureFirstRoot();
  },
  afterEach(this: Mocha.Context): void {
    const logger = loggerModule()?.Logger;
    const roots = new Set([logger?.instance, first?.root].filter(Boolean) as LoggerLike[]);
    // Every named logger inherits from the root, so a plain assignment on any of them shadows the class method too.
    for (const instance of [...roots].flatMap((root) => [root, ...(root.children?.values() ?? [])])) {
      // A sinon stub is restored by whoever made it (often in an `after` hook); a plain assignment never is.
      const replaced = LEVELS.filter(
        (level) =>
          Object.prototype.hasOwnProperty.call(instance, level) &&
          !(instance[level] as { isSinonProxy?: boolean } | undefined)?.isSinonProxy,
      );
      if (replaced.length === 0) continue;
      for (const level of replaced) delete instance[level];
      // Not thrown here: a failing afterEach hook makes mocha skip the rest of the suite. It is reported once, below.
      offenders.push(
        `"${this.currentTest?.fullTitle()}" left ${replaced.join(', ')} replaced on the shared logger instance; ` +
          "stub Logger.prototype (sinon restores it) instead of assigning to the instance",
      );
    }
    if (logger && first) logger.instance = first.root;
    if (isLastTestOfItsFile(this.currentTest)) restoreFirstRootState();
  },
  afterAll(): void {
    if (offenders.length === 0) return;
    throw new Error(offenders.splice(0).join('\n'));
  },
};
