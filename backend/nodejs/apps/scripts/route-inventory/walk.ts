/**
 * Reads the routes an Express app serves from its layer stack: method, full
 * path, and the names of the middleware that run before the handler.
 *
 * Express 4 keeps a mount path only as a compiled pattern, so
 * `recordMountPaths()` must run before any router is built: it notes the path
 * each `use` was given on the layers it adds. A middleware that serves a
 * router of its own (a switch, a lazily built router) exposes it as `routes`
 * (`servingRouter` in src/libs/http/serving-router.ts) so the walk can follow it;
 * one that serves no route says so (`servesNoRoute`).
 */
import type { Router } from 'express';

export interface InventoryRoute {
  method: string;
  path: string;
  /** Middleware names in the order they run, the handler left out. */
  middleware: string[];
}

export interface InventoryHandler {
  /** A function `use`d at a path that is not a router: it may answer requests under that path. */
  path: string;
  name: string;
}

export interface Inventory {
  routes: InventoryRoute[];
  handlers: InventoryHandler[];
}

interface Layer {
  route?: { path: string | string[]; methods: Record<string, boolean>; stack: Layer[] };
  handle: ((...args: unknown[]) => unknown) & {
    stack?: Layer[];
    routes?: { stack?: Layer[] };
    servesNoRoute?: string;
  };
  __mount?: unknown;
}

const MOUNT = '__mount';
// The middleware Express puts at the top of every app's router.
const EXPRESS_OWN = new Set(['query', 'expressInit']);
let restore: (() => void) | undefined;

/** Patch Router.prototype.use (Express 4) to keep the path of every mount. Idempotent; returns an undo. */
export function recordMountPaths(): () => void {
  if (restore) return restore;
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const proto = require('express/lib/router') as { use: (...args: unknown[]) => unknown };
  const original = proto.use;
  proto.use = function use(this: { stack: Layer[] }, ...args: unknown[]) {
    const before = this.stack.length;
    const result = original.apply(this, args);
    const first = args[0];
    const isPath = typeof first === 'string' || first instanceof RegExp ||
      (Array.isArray(first) && first.length > 0 && typeof first[0] !== 'function');
    for (const layer of this.stack.slice(before)) layer[MOUNT] = isPath ? first : '/';
    return result;
  };
  restore = () => {
    proto.use = original;
    restore = undefined;
  };
  return restore;
}

/** A middleware's name as the inventory lists it. */
export function middlewareName(fn: (...args: never[]) => unknown): string {
  const name = fn.name.replace(/^(bound )+/, '');
  return name || '<anonymous>';
}

function pathsOf(value: unknown): string[] {
  const list = Array.isArray(value) ? value : [value ?? '/'];
  return list.map((item) => String(item));
}

function join(prefix: string, path: string): string {
  const joined = prefix.replace(/\/+$/, '') + (path === '/' ? '' : '/' + path.replace(/^\/+/, ''));
  return joined || '/';
}

function under(path: string, mount: string): boolean {
  return mount === '/' || path === mount || path.startsWith(mount.replace(/\/+$/, '') + '/');
}

function innerRouter(layer: Layer): { stack: Layer[] } | undefined {
  const handle = layer.handle;
  if (Array.isArray(handle.stack)) return handle as { stack: Layer[] };
  if (handle.routes && Array.isArray(handle.routes.stack)) return handle.routes as { stack: Layer[] };
  return undefined;
}

interface Applied {
  name: string;
  mount: string;
}

function walk(stack: Layer[], prefixes: string[], inherited: Applied[], out: Inventory, root = false): void {
  const applied = [...inherited];
  for (const layer of stack) {
    if (root && EXPRESS_OWN.has(layer.handle.name)) continue;
    const mounts = prefixes.flatMap((prefix) => pathsOf(layer[MOUNT]).map((mount) => join(prefix, mount)));
    if (layer.route) {
      const own = layer.route.stack.slice(0, -1).map((l) => middlewareName(l.handle));
      for (const prefix of prefixes) {
        for (const routePath of pathsOf(layer.route.path)) {
          const path = join(prefix, routePath);
          const before = applied.filter((a) => under(path, a.mount)).map((a) => a.name);
          for (const method of Object.keys(layer.route.methods).filter((m) => layer.route?.methods[m])) {
            out.routes.push({ method: method === '_all' ? 'ALL' : method.toUpperCase(), path, middleware: [...before, ...own] });
          }
        }
      }
      continue;
    }
    const inner = innerRouter(layer);
    if (inner) {
      walk(inner.stack, mounts, applied, out);
    } else {
      const name = middlewareName(layer.handle);
      for (const mount of mounts) {
        applied.push({ name, mount });
        const listed = mount !== '/' && !prefixes.includes(mount) && layer.handle.servesNoRoute === undefined;
        if (listed) out.handlers.push({ path: mount, name });
      }
    }
  }
}

/** Every route `app` serves, sorted, and the path-mounted handlers that are not routers. */
export function routeInventory(app: { _router?: { stack: Layer[] } } | Router): Inventory {
  const root = (app as { _router?: { stack: Layer[] } })._router ?? (app as unknown as { stack: Layer[] });
  const out: Inventory = { routes: [], handlers: [] };
  walk(root.stack, ['/'], [], out, true);
  const key = (r: { method?: string; path: string }) => `${r.path} ${r.method ?? ''}`;
  out.routes.sort((a, b) => key(a).localeCompare(key(b)) || a.middleware.join().localeCompare(b.middleware.join()));
  out.handlers.sort((a, b) => key(a).localeCompare(key(b)) || a.name.localeCompare(b.name));
  return out;
}

export interface ModeRoute extends InventoryRoute {
  modes: string[];
}

/**
 * The routes of several builds, one per mode: a route served the same way (method, path and middleware) in several
 * modes is listed once, with each mode that serves it in the order the builds are given.
 */
export function unionByMode(builds: readonly { mode: string; routes: readonly InventoryRoute[] }[]): ModeRoute[] {
  const byKey = new Map<string, ModeRoute>();
  for (const { mode, routes } of builds) {
    for (const route of routes) {
      const key = JSON.stringify([route.method, route.path, route.middleware]);
      const known = byKey.get(key) ?? { ...route, middleware: [...route.middleware], modes: [] };
      if (!known.modes.includes(mode)) known.modes.push(mode);
      byKey.set(key, known);
    }
  }
  const key = (r: InventoryRoute): string => `${r.path} ${r.method} ${r.middleware.join()}`;
  return [...byKey.values()].sort((a, b) => key(a).localeCompare(key(b)));
}
