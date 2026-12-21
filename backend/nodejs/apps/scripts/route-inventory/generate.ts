/**
 * Writes the inventory of routes the Node API serves: integration-tests/helper/node_routes.json.
 * The admin-route suite reads it to find admin-gated routes and to tell whether a route is served.
 *
 *   npm run routes:inventory              write it
 *   npm run routes:inventory -- --check   fail when it is out of date (CI)
 *
 * It builds the routers the way `Application.configureRoutes` does, with every
 * optional switch on, but with no store, broker or network: each container is a
 * stub, so a router factory gets stand-ins for the services it asks for. Nothing
 * listens. A route this lists is one some install can serve.
 */
import 'reflect-metadata';
import * as fs from 'fs';
import * as path from 'path';
import { spawnSync } from 'child_process';
import * as os from 'os';
import { BUILD_MODES, prepareRoutesOfThisBuild } from './routes-of-this-build';
import { recordMountPaths, routeInventory, unionByMode } from './walk';
import type { InventoryRoute, ModeRoute } from './walk';

const SUITE = path.resolve(__dirname, '../../../../../integration-tests');
/** helper/node_routes.json, or the suite extension's copy when a build has one (helper/suite_extensions.py). */
function outputPath(): string {
  const extensions = fs
    .readdirSync(SUITE, { withFileTypes: true })
    .filter((entry) => entry.isDirectory() && fs.existsSync(path.join(SUITE, entry.name, 'suite_extensions')))
    .map((entry) => path.join(SUITE, entry.name, 'suite_extensions', 'node_routes.json'));
  if (extensions.length > 1) throw new Error(`more than one suite extension: ${extensions.join(', ')}`);
  return extensions[0] ?? path.join(SUITE, 'helper', 'node_routes.json');
}
// Every switch that adds routes, on: the inventory lists what an install can serve.
const SWITCHES_ON: Record<string, string> = {
  AGENT_HARNESS_WORKER_ENABLED: 'true',
};
// Read by router factories at build time; the value is never used to sign or encrypt anything here.
const BUILD_ONLY_ENV: Record<string, string> = {
  SECRET_KEY: '0'.repeat(64),
};

/**
 * Functions mounted at a path that are not routers and serve no route: each
 * refuses, or does its work and passes the request on. Any other such function
 * fails the build, since its routes would be missing from the inventory: wrap
 * it with `servingRouter` or `routerBuiltOnFirstUse` (src/libs/http/serving-router.ts),
 * or list it here with what it does.
 */
const SERVES_NO_ROUTE: Record<string, string> = {
  noStore: 'sets Cache-Control: no-store and passes on',
  harnessNamespaceWhileOff: 'refuses with 404 while the agent harness is off, otherwise passes on',
  harnessNamespaceUnmatched: 'answers 404 for a harness path no harness route matched',
  internalRoutesElsewhere: "refuses with 404: the harness's internal routes are served on their own port",
};

/** A stand-in for any service: every property, call or construction gives another stand-in. */
function stub(name: string): unknown {
  const target = function stand() {
    return undefined;
  };
  const proxy: unknown = new Proxy(target, {
    get(_t, key) {
      if (key === 'then') return undefined;
      // `service.method.bind(service)` is the method itself.
      if (key === 'bind') return () => proxy;
      if (key === Symbol.toPrimitive || key === 'toString' || key === 'valueOf') return () => name;
      if (key === Symbol.iterator) return function* empty() {};
      // A middleware taken from a stand-in service is named after the method that made it.
      if (key === 'name') return name.replace(/\(\)$/, '').split('.').pop();
      return stub(`${name}.${String(key)}`);
    },
    apply: () => stub(`${name}()`),
    construct: () => stub(`new ${name}`) as object,
  });
  return proxy;
}

/** Containers resolve to stubs: `XContainer.initialize()` and `getInstance()` never reach a store. */
function stubContainers(): void {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const Module = require('module') as { _load: (...args: unknown[]) => unknown };
  const load = Module._load;
  Module._load = function loadWithStubbedContainers(this: unknown, ...args: unknown[]) {
    const exported = load.apply(this, args) as Record<string, unknown> | undefined;
    const request = String(args[0]);
    if (exported && typeof exported === 'object' && (request.startsWith('.') || request.startsWith('/'))) {
      for (const key of Object.keys(exported)) {
        const value = Object.getOwnPropertyDescriptor(exported, key)?.value as
          | { initialize?: unknown; getInstance?: unknown; __stubbed?: boolean }
          | undefined;
        if (!/Container$/.test(key) || typeof value !== 'function' || value.__stubbed) continue;
        Object.assign(value, {
          initialize: async () => stub(key),
          getInstance: () => stub(key),
          __stubbed: true,
        });
      }
    }
    return exported;
  };
}

async function build(): Promise<InventoryRoute[]> {
  for (const [key, value] of Object.entries({ ...BUILD_ONLY_ENV, ...SWITCHES_ON })) {
    if (key in SWITCHES_ON || process.env[key] === undefined) process.env[key] = value;
  }
  recordMountPaths();
  stubContainers();
  /* eslint-disable @typescript-eslint/no-require-imports */
  // The application first, as the server loads it: its modules register models a plug-in's imports may also touch.
  const { Application } = require('../../src/app') as typeof import('../../src/app');
  const plugins = require('../../src/libs/plugins') as typeof import('../../src/libs/plugins');
  /* eslint-enable @typescript-eslint/no-require-imports */
  await plugins.loadPlugins();
  const instance = new Application() as unknown as Record<string, unknown>;
  // Fields `initialize()` would set: containers and the logger, as stubs.
  const view = new Proxy(instance, {
    get(target, key, receiver) {
      if (key in target && target[key as string] !== undefined) return Reflect.get(target, key, receiver);
      if (typeof key === 'string' && (/Container$/.test(key) || key === 'logger')) return stub(key);
      return Reflect.get(target, key, receiver);
    },
  });
  await plugins.buildPluginRoutes();
  await prepareRoutesOfThisBuild(stub);
  (instance.configureRoutes as () => void).call(view);
  const { routes, handlers } = routeInventory(instance.app as never);
  const unknown = handlers.filter((h) => !(h.name in SERVES_NO_ROUTE));
  if (unknown.length > 0) {
    throw new Error(
      `functions mounted at a path that are not routers, so their routes cannot be listed: ${JSON.stringify(unknown)}. ` +
        'Wrap each with servingRouter or routerBuiltOnFirstUse, or add it to SERVES_NO_ROUTE.',
    );
  }
  return routes;
}

/** One build per mode, each in its own process (a build changes module state), and their union. */
function unionOfModes(): ModeRoute[] {
  const builds = BUILD_MODES.map((mode) => {
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'route-inventory-')), 'routes.json');
    const run = spawnSync(process.execPath, [...process.execArgv, __filename, '--routes-to', file], {
      env: { ...process.env, ...mode.env },
      stdio: ['ignore', 'ignore', 'inherit'],
    });
    if (run.status !== 0) throw new Error(`the ${mode.name} build failed (exit ${String(run.status)})`);
    return { mode: mode.name, routes: JSON.parse(fs.readFileSync(file, 'utf-8')) as InventoryRoute[] };
  });
  return unionByMode(builds);
}

async function main(): Promise<void> {
  const routesTo = process.argv[process.argv.indexOf('--routes-to') + 1];
  if (process.argv.includes('--routes-to') && routesTo) {
    // One mode's build, for unionOfModes.
    fs.writeFileSync(routesTo, JSON.stringify(await build()));
    process.exit(0);
  }
  const routes = BUILD_MODES.length === 0 ? await build() : unionOfModes();
  const text = `${JSON.stringify({ routes }, null, 1)}\n`;
  const OUTPUT = outputPath();
  if (process.argv.includes('--check')) {
    const current = fs.existsSync(OUTPUT) ? fs.readFileSync(OUTPUT, 'utf-8') : '';
    if (current !== text) {
      process.stderr.write(
        `${path.relative(process.cwd(), OUTPUT)} is out of date: run npm run routes:inventory in backend/nodejs/apps\n`,
      );
      process.exit(1);
    }
    process.stdout.write('route inventory is current\n');
  } else {
    fs.writeFileSync(OUTPUT, text);
    process.stdout.write(`wrote ${path.relative(process.cwd(), OUTPUT)}\n`);
  }
  // Router factories may start timers; nothing here needs them to finish.
  process.exit(0);
}

main().catch((error: unknown) => {
  process.stderr.write(`${error instanceof Error ? error.stack : String(error)}\n`);
  process.exit(2);
});
