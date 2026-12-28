/**
 * Loaded via .mocharc.yaml `require`: unloads the process's plug-ins when a test file ends.
 *
 * `Application.preInitMigration()` and `initialize()` load the build's plug-ins into the one host of the process, which
 * subscribes them to the platform events. A file that starts the application and does not unload them leaves them
 * listening for the later files in the same worker: a telemetry test then saw its event handled twice, or handled with
 * telemetry off, by how `--parallel` spread the files.
 *
 * A file's end, not each test: a `describe` may load plug-ins once in `before`. A parallel worker runs root `afterAll`
 * after each file; a serial run runs it once, at its end, so there `mochaGlobalSetup` acts at each file's last top-level
 * suite end instead.
 */
import path from 'node:path';

type PluginsModule = { resetPlugins?: () => void };

// Read from the cache, never loaded here: a file that starts no application must not pay for every plug-in.
const unload = (): void => {
  const key = Object.keys(require.cache).find((k) => k.endsWith(path.join('src', 'libs', 'plugins', 'index.ts')));
  if (key) (require.cache[key]?.exports as PluginsModule).resetPlugins?.();
};

// Runs in the main process only (workers skip global fixtures), with the runner as `this`.
export function mochaGlobalSetup(this: Mocha.Runner & { isParallelMode(): boolean }): void {
  if (this.isParallelMode()) return;
  this.on('suite end', (suite: Mocha.Suite) => {
    const siblings = suite.parent?.root ? suite.parent.suites : undefined;
    if (siblings && siblings[siblings.indexOf(suite) + 1]?.file !== suite.file) unload();
  });
}

export const mochaHooks = {
  afterAll(): void {
    unload();
  },
};
