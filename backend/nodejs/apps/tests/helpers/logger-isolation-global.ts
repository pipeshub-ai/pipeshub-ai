/**
 * Loaded via .mocharc.yaml `require`: root hooks for every test file.
 *
 * `Logger.getInstance()` is one root per process (named loggers inherit from it), and modules keep the instance they
 * were given at load. A test that
 * assigns `instance.warn = ...` (rather than stubbing `Logger.prototype`) leaves an own property that shadows the class
 * method for every later file in the same mocha worker, so a later `sinon.stub(Logger.prototype, 'warn')` never sees a
 * call. Such a test is named, the shared logger is put back so that the tests after it are spared, and the run fails once, when the tests are done.
 *
 * The level is process-wide too: `Logger.getInstance({ level })` or `root.logger.level = ...` changes it for every module
 * holding that root. Left changed, it drops later files' lines; and once a later file replaces the root, a module that kept
 * the old one (`ErrorMiddleware`'s logger) stays at that level out of reach of a test that raises the new root's. A root
 * that was current when a file started or ended must be at the run's level when the file ends; one that is not is named,
 * put back, and fails the run the same way. A parallel worker runs root `afterAll` after each file; a serial run runs it
 * once, at its end, so there `mochaGlobalSetup` checks at each file's last top-level suite end instead.
 */
import path from 'node:path';

const LEVELS = ['error', 'warn', 'info', 'debug'];
const offenders: string[] = [];
type LoggerModule = { Logger?: { instance?: object }; getLogLevel?: () => string };
const loggerModule = (): LoggerModule | undefined => {
  const key = Object.keys(require.cache).find((k) =>
    k.endsWith(path.join('libs', 'services', 'logger.service.ts')),
  );
  return key ? (require.cache[key]?.exports as LoggerModule) : undefined;
};

type LoggerLike = Record<string, unknown> & { children?: Map<string, LoggerLike>; logger?: { level?: string } };

// Every root that was current at a file's start or end: modules loaded by then may hold it for the rest of the worker.
const sharedRoots = new Set<{ level?: string }>();
let runLevel: string | undefined;
const noteCurrentRoot = (): void => {
  const mod = loggerModule();
  const winstonRoot = (mod?.Logger?.instance as LoggerLike | undefined)?.logger;
  if (!winstonRoot) return;
  runLevel ??= mod?.getLogLevel?.();
  sharedRoots.add(winstonRoot);
};
// A parallel worker runs each file as its own root suite; a serial run has one root suite for every file.
const fileOf = (ctx?: Mocha.Context): string => {
  const files = new Set(ctx?.test?.parent?.suites.map((s) => s.file));
  return files.size === 1 ? String([...files][0]) : 'a test file of this run';
};

const checkLevels = (file: string): void => {
  noteCurrentRoot();
  for (const winstonRoot of sharedRoots) {
    if (runLevel === undefined || winstonRoot.level === runLevel) continue;
    offenders.push(
      `${file} left a shared logger root at level "${winstonRoot.level}" (the run's is "${runLevel}"); ` +
        'put the level back in an after hook, or capture lines with captureLogRecords instead of raising the level',
    );
    winstonRoot.level = runLevel;
  }
};

// Runs in the main process only (workers skip global fixtures), with the runner as `this`.
export function mochaGlobalSetup(this: Mocha.Runner & { isParallelMode(): boolean }): void {
  if (this.isParallelMode()) return;
  this.on('suite', (suite: Mocha.Suite) => {
    if (suite.parent?.root) noteCurrentRoot();
  });
  // Emitted after the suite's own `after` hooks, so a leak from a describe-level `after()` is caught too.
  this.on('suite end', (suite: Mocha.Suite) => {
    const siblings = suite.parent?.root ? suite.parent.suites : undefined;
    if (siblings && siblings[siblings.indexOf(suite) + 1]?.file !== suite.file) {
      checkLevels(suite.file ?? 'a test file of this run');
    }
  });
}

export const mochaHooks = {
  // The error middleware takes its logger when it loads. Loaded here, before any test can stub `Logger.getInstance`, so a
  // file that first loads it under such a stub does not leave it silent for the later files in this worker.
  beforeAll(): void {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    require('../../src/libs/middlewares/error.middleware');
    noteCurrentRoot();
  },
  afterEach(this: Mocha.Context): void {
    const root = loggerModule()?.Logger?.instance as LoggerLike | undefined;
    if (!root) return;
    // Every named logger inherits from the root, so a plain assignment on any of them shadows the class method too.
    for (const instance of [root, ...(root.children?.values() ?? [])]) {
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
  },
  afterAll(this: Mocha.Context): void {
    checkLevels(fileOf(this));
    if (offenders.length === 0) return;
    throw new Error(offenders.splice(0).join('\n'));
  },
};
