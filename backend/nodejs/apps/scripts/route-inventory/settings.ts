/**
 * What the route inventory build (generate.ts) is set up with, kept apart from it so tests can read it: generate.ts
 * builds the inventory as soon as it is loaded.
 */
import * as fs from 'fs';
import * as path from 'path';
import type { PluginFailure, PluginLoadReport } from '../../src/libs/plugins';

/**
 * Every switch that adds routes, on: the inventory lists what an install can serve. A mount in
 * `Application.configureRoutes` behind `if (switchFn())` needs its function in SWITCH_FUNCTIONS and its variable here
 * (tests/scripts/route-inventory.test.ts reads app.ts for them).
 */
export const SWITCHES_ON: Readonly<Record<string, string>> = {
  AGENT_HARNESS_WORKER_ENABLED: 'true',
  DATA_EXPLORER_ENABLED: 'true',
};

/** The switch functions `configureRoutes` mounts a router behind, and the variable each reads. */
export const SWITCH_FUNCTIONS: Readonly<Record<string, string>> = {
  dataExplorerEnabled: 'DATA_EXPLORER_ENABLED',
};

/**
 * Where the inventory goes: `helper/node_routes.json`, or a suite extension's copy when a build has one
 * (helper/suite_extensions.py), picked the way the suite's reader picks it (`admin_routes.node_routes`): the extension
 * directory that holds the file, else the only extension directory, else the suite's own.
 */
export function inventoryPath(suite: string): string {
  const dirs = fs
    .readdirSync(suite, { withFileTypes: true })
    .filter((entry) => entry.isDirectory() && fs.existsSync(path.join(suite, entry.name, 'suite_extensions')))
    .map((entry) => path.join(suite, entry.name, 'suite_extensions'));
  const holding = dirs.filter((dir) => fs.existsSync(path.join(dir, 'node_routes.json')));
  if (holding.length > 1) throw new Error(`more than one route inventory: ${holding.join(', ')}`);
  if (holding.length === 1) return path.join(holding[0]!, 'node_routes.json');
  if (dirs.length > 1) throw new Error(`more than one suite extension and no route inventory in any: ${dirs.join(', ')}`);
  return path.join(dirs[0] ?? path.join(suite, 'helper'), 'node_routes.json');
}

/**
 * A plug-in that failed to register or to build its routes leaves its routes out, and nothing else would notice: the
 * build stops instead of writing, or passing a check of, an inventory without them.
 */
export function requirePluginsBuilt(load: PluginLoadReport, routes: readonly PluginFailure[]): void {
  const failed = [...load.failed, ...routes];
  if (failed.length > 0) {
    throw new Error(`plug-ins failed, so their routes cannot be listed: ${failed.map((f) => `${f.plugin} (${f.phase})`).join(', ')}`);
  }
}
