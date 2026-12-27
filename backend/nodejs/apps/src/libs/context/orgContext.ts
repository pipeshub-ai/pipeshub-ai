import { AsyncLocalStorage } from 'node:async_hooks';
import { Logger } from '../services/logger.service';
import {
  getRootId,
  newSystemRoot,
  runWithRequestContext,
} from './request-context';

/**
 * Ambient org identity for the work in flight (AsyncLocalStorage). Mirrors
 * the Python module `app/core/org_context.py`: same names, same semantics.
 *
 * Set only at trusted entry points: verified JWT / scoped token (auth
 * middleware), the consumer envelope wrapper, and jobs (`forOrg` / `system`).
 * Never from a request body, query string or header other than `Authorization`.
 *
 * Missing context fails closed: `currentOrgContext()` throws. Long-lived work
 * (timers, emitters, consumers, lazily created clients) must start inside
 * `spawnDetached`, because AsyncLocalStorage propagates into everything created
 * inside `run()` and such work would otherwise serve every later event as that
 * request's org.
 */
export type OrgContextKind = 'user' | 'service' | 'job' | 'system';

export interface OrgContext {
  /** null only for kind === 'system' */
  orgId: string | null;
  userId: string | null;
  kind: OrgContextKind;
  /** 'jwt' | 'scoped_jwt' | 'envelope' | 'legacy-payload' | 'job:<name>' | 'system:<reason>' */
  source: string;
  requestId: string;
}

export class MissingOrgContext extends Error {
  constructor(message = 'no org context is bound') {
    super(message);
    this.name = 'MissingOrgContext';
  }
}

export class SystemContextNotAllowed extends Error {
  constructor(source: string) {
    super(`system context (${source}) cannot act for one org`);
    this.name = 'SystemContextNotAllowed';
  }
}

export class OrgMismatch extends Error {
  constructor(want: string | null, have: string | null) {
    super(`cannot bind ${want} inside ${have}`);
    this.name = 'OrgMismatch';
  }
}

export const orgContextStorage = new AsyncLocalStorage<OrgContext>();

export function makeOrgContext(
  c: Omit<OrgContext, 'requestId'> & { requestId?: string },
): OrgContext {
  if ((c.kind === 'system') !== (c.orgId === null)) {
    throw new Error("orgId is required unless kind === 'system'");
  }
  return { ...c, requestId: c.requestId ?? getRootId() ?? '-' };
}

/** The ambient context, including a system one. Jobs only. */
export function currentOrgContextOrSystem(): OrgContext {
  const ctx = orgContextStorage.getStore();
  if (!ctx) throw new MissingOrgContext();
  return ctx;
}

export function currentOrgContext(): OrgContext {
  const ctx = currentOrgContextOrSystem();
  if (ctx.kind === 'system') throw new SystemContextNotAllowed(ctx.source);
  return ctx;
}

export function getCurrentOrgId(): string | undefined {
  return orgContextStorage.getStore()?.orgId ?? undefined;
}

/** Bind `ctx` for the async subtree of `fn`. A nested bind must keep the org. */
export function runWithOrgContext<T>(ctx: OrgContext, fn: () => T): T {
  const outer = orgContextStorage.getStore();
  if (outer?.orgId && ctx.orgId !== outer.orgId) {
    throw new OrgMismatch(ctx.orgId, outer.orgId);
  }
  return orgContextStorage.run(ctx, fn);
}

/** Per-org iteration inside a job. Binds from the job's own enumeration, never from input. */
export function forOrg<T>(
  orgId: string | null | undefined,
  job: string,
  fn: () => T,
): T {
  if (!orgId) throw new MissingOrgContext(`job '${job}' has no org id`);
  return runWithOrgContext(
    makeOrgContext({ orgId, userId: null, kind: 'job', source: `job:${job}` }),
    fn,
  );
}

/**
 * Per-org work for a row a cross-org read found (a sweep's page, an instance-wide control's runs): bound to the row's
 * org from whatever context the caller has, the request's included, since the row, not the caller, names the org.
 */
export function forEnumeratedOrg<T>(
  orgId: string,
  job: string,
  fn: () => T,
): T {
  if (orgContextStorage.getStore()?.orgId === orgId) return fn();
  return orgContextStorage.exit(() => forOrg(orgId, job, fn));
}

/**
 * Work for an account the server itself resolved before any request carried a token: from a stored sign-in session, a
 * signed link, an address lookup it ran, or the organisation it is creating. Never from request input. A nested bind must
 * keep the org.
 */
export function asAccount<T>(
  orgId: string,
  userId: string,
  source: string,
  fn: () => T,
): T {
  return runWithOrgContext(
    makeOrgContext({ orgId, userId, kind: 'user', source }),
    fn,
  );
}

/**
 * `fn` for an account the server itself resolved (see `asAccount`), as its own org when no org is bound yet: a sign-in that
 * exchanges an address-verified session, a claim. Inside a request or job of an org, `fn` runs as that org.
 */
export function inAccountOrg<T>(
  orgId: string,
  userId: string,
  source: string,
  fn: () => T,
): T {
  if (getCurrentOrgId() !== undefined) return fn();
  // an account that names no org is read as no org's: fail closed
  if (typeof orgId !== 'string' || orgId === '')
    throw new MissingOrgContext(`'${source}' has no org id`);
  return asAccount(orgId, userId, source, fn);
}

/** Explicit cross-org scope (enumeration, boot). A read of one org's data must still be inside `forOrg`. */
export function system<T>(reason: string, fn: () => T): T {
  return runWithOrgContext(
    makeOrgContext({
      orgId: null,
      userId: null,
      kind: 'system',
      source: `system:${reason}`,
    }),
    fn,
  );
}

/**
 * A function bound to the context it is created in (see `onBound`): every call runs in that org, or in none, whatever context
 * the caller has. The context is captured and re-entered explicitly: `AsyncLocalStorage.bind` only does so from Node 24 on
 * (before, a bound function called from inside `exit()` or from another request's callback kept the caller's context, which is
 * how a listener on a reused socket served the wrong org).
 */
export function bindOrgContext<F extends (...args: never[]) => unknown>(
  fn: F,
): F {
  const captured = orgContextStorage.getStore();
  const call = fn as unknown as (...args: unknown[]) => unknown;
  return ((...args: unknown[]) =>
    captured === undefined
      ? orgContextStorage.exit(call, ...args)
      : orgContextStorage.run(captured, call, ...args)) as unknown as F;
}

/**
 * `emitter.on(event, listener)` with the listener bound to the context it is registered in. A listener otherwise runs
 * in the context of whatever emits: a response stream on a socket that an earlier request opened and a keep-alive agent
 * reused carries that request's org.
 */
export function onBound<E extends NodeJS.EventEmitter>(
  emitter: E,
  event: string,
  listener: (...args: never[]) => unknown,
): E {
  return emitter.on(
    event,
    bindOrgContext(listener) as (...args: unknown[]) => void,
  );
}

/**
 * Start long-lived work with an empty context (timers, emitters, consumer
 * loops, lazily created clients). Request-scoped child work needs nothing:
 * it keeps the caller's context.
 */
export function spawnDetached<T>(fn: () => T): T {
  return orgContextStorage.exit(fn);
}

/** `tick`, run each time under a fresh `sys-<name>-` root: one id per tick of a timer, never the starter's. */
export function systemTick<A extends unknown[], R>(
  tick: (...args: A) => R,
  name?: string,
): (...args: A) => R {
  return (...args) =>
    runWithRequestContext({ rootId: newSystemRoot(name) }, () => tick(...args));
}

/**
 * A repeating timer started with an empty context (see `spawnDetached`): its ticks never carry the org of the request or job
 * that started it. Unref'd unless `keepAlive`, so a periodic job does not hold a process open. Every repeating timer starts
 * here, the one place the detached_work ratchet allows one.
 */
export function detachedInterval(
  tick: () => void,
  ms: number,
  opts: { keepAlive?: boolean; name?: string } = {},
): NodeJS.Timeout {
  const timer = spawnDetached(() =>
    setInterval(systemTick(tick, opts.name), ms),
  );
  if (!opts.keepAlive) timer.unref();
  return timer;
}

// --- shadow / enforce -------------------------------------------------------
// `enforce` (default) fails closed on an access with no context, or with one for a
// different org. `shadow` is the escape hatch: it logs and counts such an access
// and lets it through, with a warning that the mode is on.

/** pipeshub_org_context_violations_total{kind,site} */
export const orgContextViolations = new Map<string, number>();
const logged = new Set<string>();

let shadowWarned = false;

/** true in enforce mode (the default). An unknown ORG_CONTEXT_MODE throws (never silently shadow). */
export function validateMode(): boolean {
  const mode =
    (process.env.ORG_CONTEXT_MODE ?? '').trim().toLowerCase() || 'enforce';
  if (mode !== 'shadow' && mode !== 'enforce') {
    throw new Error(
      `ORG_CONTEXT_MODE must be 'shadow' or 'enforce', got '${mode}'`,
    );
  }
  if (mode === 'shadow' && !shadowWarned) {
    shadowWarned = true;
    Logger.getInstance().warn(
      'ORG_CONTEXT_MODE=shadow: an org-scoped access with no org or one of another org is logged and allowed, not refused',
      { component: 'OrgContext' },
    );
  }
  return mode === 'enforce';
}

export const enforcing = validateMode;

/** The org-less bootstrap token names the literal org "system": counted apart, still refused in enforce mode. */
export const SYSTEM_ORG_ID = 'system';

function callerSite(): string {
  const frame = new Error().stack?.split('\n')[3]?.trim();
  return frame ?? '?';
}

/**
 * Check an explicit org argument against the ambient context at an org-scoped choke point.
 * Returns the explicit org (or the ambient one when none was given). Enforce mode throws;
 * shadow mode never does; the first violation per (kind, site) is logged with the call site, every one is counted.
 */
export function ambientOrg(
  explicitOrgId: string | null | undefined,
  site: string,
): string | undefined {
  const ctx = orgContextStorage.getStore();
  let kind: 'missing' | 'mismatch' | 'system_token' | undefined;
  if (!ctx || ctx.orgId === null) kind = 'missing';
  else if (explicitOrgId != null && explicitOrgId !== ctx.orgId)
    kind = ctx.orgId === SYSTEM_ORG_ID ? 'system_token' : 'mismatch';
  if (kind === undefined) return explicitOrgId ?? ctx?.orgId ?? undefined;
  const label = `${kind}:${site}`;
  orgContextViolations.set(label, (orgContextViolations.get(label) ?? 0) + 1);
  if (enforcing()) {
    if (kind === 'missing')
      throw new MissingOrgContext(`${site}: no org context`);
    throw new OrgMismatch(explicitOrgId ?? null, ctx?.orgId ?? null);
  }
  if (!logged.has(label)) {
    logged.add(label);
    Logger.getInstance().warn(`org_context_${kind}`, {
      component: 'OrgContext',
      site,
      caller: callerSite(),
    });
  }
  return explicitOrgId ?? undefined;
}
