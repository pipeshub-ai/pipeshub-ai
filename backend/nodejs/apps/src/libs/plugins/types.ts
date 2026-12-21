import type { RequestHandler, Router } from 'express';
import type { onPlatformEvent } from '../platform-events';
import type { PlatformCapabilities } from './capabilities';

export type PluginHook = () => void | Promise<void>;

/** What a plug-in may do while it registers. Nothing here outlives `register`. */
export interface PluginContext {
  /** Same as `onPlatformEvent`; the listener is removed if `register` throws. */
  onEvent: typeof onPlatformEvent;
  /** Adds an Express middleware to every request, after the rate limiter. */
  useHttpMiddleware(middleware: RequestHandler): void;
  /**
   * Mounts an Express router at `path`, next to the application's own routes.
   * Routes may still be added to it from a start hook, once the application's
   * services exist; the plug-in authenticates its own routes.
   */
  useRouter(path: string, router: Router): void;
  /** Runs once the application has configured its routes; in registration order. */
  /**
   * Fills a router this plug-in mounted (with `useRouter`). Runs at start before
   * the start hooks, and on its own when the route inventory is built
   * (scripts/route-inventory), so the routes it adds are listed there too.
   */
  onRoutes(hook: PluginHook): void;
  onStart(hook: PluginHook): void;
  /** Runs when the application stops; in reverse registration order. */
  onShutdown(hook: PluginHook): void;
  /** Answers application code that asks `getCapability(name)`. */
  provideCapability<K extends keyof PlatformCapabilities>(
    name: K,
    capability: PlatformCapabilities[K],
  ): void;
}

/**
 * An optional part of the platform. The application never imports one: the
 * build lists the plug-ins it ships in `src/plugins.generated.ts`, and
 * `loadPlugins()` registers that list.
 */
export interface PlatformPlugin {
  name: string;
  register(ctx: PluginContext): void | Promise<void>;
}

/** A router a plug-in asked to have mounted, and where. */
export interface PluginRouter {
  path: string;
  router: Router;
}

export interface PluginFailure {
  plugin: string;
  /** Which step failed. */
  phase: 'register' | 'start' | 'shutdown';
  error: unknown;
}

export interface PluginLoadReport {
  loaded: string[];
  failed: PluginFailure[];
}
