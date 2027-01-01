import { AsyncLocalStorage } from 'async_hooks';
import { randomUUID } from 'crypto';
import type { CallerClient, ClientChannel } from '../platform-events/events';
import {
  applyOutboundContextCarriers,
  hasOutboundContextCarriers,
} from './outbound-carriers';

/**
 * Ambient request-id context (AsyncLocalStorage). Mirrors the Python side
 * (`app/utils/request_context.py`): same header name and envelope key.
 */

export interface RequestContextStore {
  rootId: string;
  /**
   * Set by the auth layer once the token is verified (context middleware runs
   * before auth, so org is unknown at store-creation time). The logging
   * provider decides how, or whether, it is shown on a record.
   */
  orgId?: string;
  /**
   * The relay header of the /mcp call this request belongs to. Forwarded on calls to the other
   * services, so the role lookup they make with the same bearer can show it came from /mcp.
   */
  mcpRelay?: string;
  /** The channel of the edge request that started the chain, passed on by another service; for logs only. */
  originChannel?: ClientChannel;
  /** Set with `orgId`, from the same verified token, and shown the same way. */
  userId?: string;
  /**
   * The sources the verified token may reach (a connected app's or a personal access token's knowledge limit), set
   * by the auth layer with `userId`. Absent for a session or a token with no limit.
   */
  knowledgeLimit?: KnowledgeLimitClaim;
  /** Ids bound with `bindLogContext`, added to every later line of this context. */
  logFields?: LogContextFields;
  /** What kind of client sent the request, from its headers (see `classifyCaller`). */
  client?: CallerClient;
  /**
   * Set by `markRequestFailed`: the error class of a failure the response does not show in its status (a chat
   * stream that answered 200, then failed). A tracing plug-in ends the request's span in error with it.
   */
  failure?: string;
  /** Set by `leaveTimeOutOfLogs`. */
  untimed?: true;
}

export const HEADER_MCP_RELAY = 'x-pipeshub-mcp-relay';

/** A token's knowledge limit as it is signed (`KnowledgeLimit` in the API): ids of apps, record groups and records. */
export interface KnowledgeLimitClaim {
  apps: string[];
  recordGroups: string[];
  records: string[];
}

/**
 * The ids a request may add to its log lines; the names match the Python
 * side's. `org_id`, `user_id` and `request_id` are not here: only the context
 * and auth layers set those.
 */
export const LOG_CONTEXT_KEYS = [
  'conversation_id',
  'agent_id',
  'run_id',
  'connector_id',
  'connector_type',
  'record_id',
  'kb_id',
  'tool',
  'tool_call_id',
  'mcp_server_id',
  'toolset_id',
  // A /mcp request: the client's Mcp-Session-Id (a stateless server keeps none of its own) and JSON-RPC id.
  'mcp_session',
  'jsonrpc_id',
  // the request that set up this scheduled or deferred work, which runs under its own sys- root
  'caused_by_request_id',
] as const;

export type LogContextFields = Partial<
  Record<(typeof LOG_CONTEXT_KEYS)[number], string | number>
>;

const LOG_CONTEXT_KEY_SET: ReadonlySet<string> = new Set(LOG_CONTEXT_KEYS);

export const HEADER_REQUEST_ID = 'x-request-id';
export const ENVELOPE_REQUEST_ID = 'requestId';
export const ENVELOPE_ORG_ID = 'orgId';
/** The kind of client that started the chain, passed on to every service (see `currentChannel`). */
// Not `x-pipeshub-channel`, which usage classification reads: a passed-on channel is for logs only.
export const HEADER_CHANNEL = 'x-pipeshub-origin-channel';
export const ENVELOPE_CHANNEL = 'channel';
/** The channels a service may pass on (the client channels). */
const CHANNELS: ReadonlySet<string> = new Set<ClientChannel>([
  'web',
  'sdk',
  'mcp',
  'api',
  'slack',
  'cli',
]);

/** A passed-on channel, or undefined for anything else (`system` included). */
export function knownChannel(value: unknown): ClientChannel | undefined {
  return typeof value === 'string' && CHANNELS.has(value)
    ? (value as ClientChannel)
    : undefined;
}
export const NO_CONTEXT = '-';

// `web-<nanoid:21>`; a legacy `<objectId:24>-<nanoid:21>` fits too
const MAX_ROOT_ID_LEN = 64;
const UNSAFE_ID_CHARS = /[^A-Za-z0-9._:-]/g;

// An older client's id put the user id in it: `<userId>-<nanoid>`, `prelogin-<nanoid>`, and
// `<sdk-py|sdk-ts|sdk-go|mcp>-<userId>-<random>`. The edge collector applies the same two rules.
const LEGACY_WEB_ID =
  /^(?:[0-9a-f]{24}|sha256:[0-9a-f]{64}|prelogin)-([A-Za-z0-9_-]{21})$/;
const LEGACY_CLIENT_ID =
  /^(mcp|sdk-(?:py|ts|go))-(?:[0-9a-f]{24}|sha256:[0-9a-f]{64})-(.+)$/;

/** A legacy id without the user id in it (`web-<nanoid>`, `<prefix>-<random>`); any other id unchanged. */
export function withoutUserId(id: string): string {
  return id.replace(LEGACY_WEB_ID, 'web-$1').replace(LEGACY_CLIENT_ID, '$1-$2');
}

/** Strip a client-supplied id to a safe charset + length. `undefined` if empty. */
export function sanitizeRootId(
  raw: string | undefined | null,
): string | undefined {
  if (!raw) return undefined;
  const cleaned = raw.replace(UNSAFE_ID_CHARS, '').slice(0, MAX_ROOT_ID_LEN);
  return cleaned || undefined;
}

const storage = new AsyncLocalStorage<RequestContextStore>();

/** Run `fn` with the given context bound for its entire async subtree. */
export function runWithRequestContext<T>(
  ctx: RequestContextStore,
  fn: () => T,
): T {
  return storage.run(ctx, fn);
}

export function getRequestContext(): RequestContextStore | undefined {
  return storage.getStore();
}

export function getRootId(): string | undefined {
  return storage.getStore()?.rootId;
}

/**
 * Attach the verified org and user to the in-flight context (no-op without a context). Called by the auth layer
 * after the token is verified; mutates the current store in place so every later line of the request, the
 * error middleware's included, carries them without re-binding. Empty or non-string values are ignored.
 */
export function setContextIdentity(ids: {
  orgId?: unknown;
  userId?: unknown;
}): void {
  const ctx = storage.getStore();
  if (!ctx) return;
  const orgId =
    typeof ids.orgId === 'string' ? sanitizeRootId(ids.orgId) : undefined;
  const userId =
    typeof ids.userId === 'string' ? sanitizeRootId(ids.userId) : undefined;
  if (orgId) ctx.orgId = orgId;
  if (userId) ctx.userId = userId;
}

const idList = (value: unknown): string[] =>
  Array.isArray(value)
    ? value.filter((v): v is string => typeof v === 'string' && v !== '')
    : [];

/**
 * Attach the verified token's knowledge limit to the in-flight context (no-op without a context or a limit). Called by
 * the auth layer with `setContextIdentity`, from the same verified token. A limit that names nothing, or can't be read, is
 * kept as such: it lets the token reach nothing, never everything.
 */
export function setContextKnowledgeLimit(limit: unknown): void {
  const ctx = storage.getStore();
  if (!ctx || limit === undefined || limit === null) return;
  const claim = limit as Record<string, unknown>;
  ctx.knowledgeLimit = {
    apps: idList(claim.apps),
    recordGroups: idList(claim.recordGroups),
    records: idList(claim.records),
  };
}

/**
 * The knowledge limit of the request in flight when it is `userId`'s own: a check made in it for someone else (who is
 * told of a notice, for example) is not bound by the caller's token.
 */
export function knowledgeLimitOf(
  userId: string,
): KnowledgeLimitClaim | undefined {
  const ctx = storage.getStore();
  return ctx?.knowledgeLimit !== undefined && ctx.userId === userId
    ? ctx.knowledgeLimit
    : undefined;
}

/** The knowledge limit of the request in flight, whoever it is checked for. */
export function requestKnowledgeLimit(): KnowledgeLimitClaim | undefined {
  return storage.getStore()?.knowledgeLimit;
}

/**
 * `fn` held to the knowledge limit of the request it is bound in, or to none when that has none, whatever context calls
 * it: a timer's tick has no request, and a reader many requests share has the one that started it.
 */
export function bindKnowledgeLimit<A extends unknown[], R>(
  fn: (...args: A) => R,
): (...args: A) => R {
  const bound = storage.getStore();
  return (...args) =>
    storage.run(
      {
        ...(storage.getStore() ?? { rootId: newSystemRoot() }),
        userId: bound?.userId,
        knowledgeLimit: bound?.knowledgeLimit,
      },
      () => fn(...args),
    );
}

/** Whether the request in flight came with a token limited to some sources. */
export function requestHasKnowledgeLimit(): boolean {
  return storage.getStore()?.knowledgeLimit !== undefined;
}

/**
 * Add ids to every later log line of the current context (no-op without one). Keys outside
 * `LOG_CONTEXT_KEYS` are dropped, so a caller can neither fake the identity nor overwrite a record's
 * `level` or `message`; null and undefined values are skipped so optional ids can be passed as they are.
 */
export function bindLogContext(fields: LogContextFields): void {
  const ctx = storage.getStore();
  if (!ctx) return;
  // Read as unknown: the types stop neither a JS caller nor an `as any` from passing other keys or null.
  const kept = Object.entries(fields as Record<string, unknown>).filter(
    ([key, value]) => LOG_CONTEXT_KEY_SET.has(key) && value != null,
  );
  if (kept.length > 0) {
    ctx.logFields = { ...ctx.logFields, ...Object.fromEntries(kept) };
  }
}

/** Records that the in-flight request failed although its status may say otherwise (no-op without a context). */
export function markRequestFailed(errorClass: string): void {
  const ctx = storage.getStore();
  if (ctx) ctx.failure = errorClass;
}

/**
 * How long this request takes stays off its log lines, its calls' included: for an answer whose time tells whether something
 * the person named is there for them.
 */
export function leaveTimeOutOfLogs(): void {
  const ctx = storage.getStore();
  if (ctx) ctx.untimed = true;
}

/** `ms` for a log line, or nothing for a request that keeps its time to itself. */
export function loggedDuration(ms: number): { duration_ms?: number } {
  return storage.getStore()?.untimed ? {} : { duration_ms: Math.round(ms) };
}

export function getOrgId(): string | undefined {
  return storage.getStore()?.orgId;
}

/**
 * The `sys-` prefix marks it as machine-originated work.
 */
export function newSystemRoot(name?: string): string {
  return `sys-${name ? `${name}-` : ''}${randomUUID().replace(/-/g, '')}`;
}

/**
 * A socket.io `socket.use` middleware: each packet the browser sends runs under its own `web-` root, so the
 * work it starts is one chain and never shares the id of the packet before it.
 */
export function webPacketContext(
  _packet: unknown,
  next: (err?: Error) => void,
): void {
  runWithRequestContext(
    {
      rootId: `web-${randomUUID().replace(/-/g, '')}`,
      client: { channel: 'web' },
    },
    () => next(),
  );
}

/**
 * `headers` with the current root id as `x-request-id` (unless one is there): for work stored now and
 * delivered later (an outbox row), so the delivery is still part of the chain that caused it.
 */
export function withRequestIdHeader(
  headers?: Record<string, string>,
): Record<string, string> | undefined {
  const rootId = storage.getStore()?.rootId;
  return rootId && headers?.[HEADER_REQUEST_ID] === undefined
    ? { ...headers, [HEADER_REQUEST_ID]: rootId }
    : headers;
}

/** Fallback root id when an inbound request carries none (mirrors Python `new_anon_root`). */
export function newAnonRoot(): string {
  return `anon-${randomUUID().replace(/-/g, '')}`;
}

/** The client channel that started the work in flight, for logs: passed on, else this request's own. Machine work has
 * none: its `sys-` id says so. */
export function currentChannel(): ClientChannel | undefined {
  const ctx = storage.getStore();
  return ctx?.originChannel ?? ctx?.client?.channel;
}

/** The id stamped into log lines: the root id, the same in every service. */
export function currentDisplayId(): string {
  return storage.getStore()?.rootId ?? NO_CONTEXT;
}

/**
 * Add the root id and any /mcp relay header to outbound HTTP headers (returns a copy, never mutates).
 * Registered outbound context carriers (`./outbound-carriers`) then add their headers to the copy.
 * With a context the root id replaces any request id already there (in any case): callers pass the
 * inbound headers on, and the service must get the sanitised root, not the client's raw id.
 */
export function injectRequestHeaders(
  headers: Record<string, string> = {},
): Record<string, string> {
  const ctx = storage.getStore();
  // With a context, its id and channel replace whatever the caller sent (a proxied request carries the caller's own).
  const out = ctx
    ? Object.fromEntries(
        Object.entries(headers).filter(
          ([name]) =>
            name.toLowerCase() !== HEADER_REQUEST_ID &&
            name.toLowerCase() !== HEADER_CHANNEL,
        ),
      )
    : { ...headers };
  if (ctx) {
    out[HEADER_REQUEST_ID] = ctx.rootId;
  }
  const channel = currentChannel();
  if (channel) {
    out[HEADER_CHANNEL] = channel;
  }
  if (ctx?.mcpRelay && !hasHeader(out, HEADER_MCP_RELAY)) {
    out[HEADER_MCP_RELAY] = ctx.mcpRelay;
  }
  applyOutboundContextCarriers(out, 'http');
  return out;
}

/**
 * Stamp root id and org onto an outbound broker envelope (returns a copy).
 * Registered outbound context carriers add their fields to the same copy.
 */
export function injectEnvelope<T extends Record<string, unknown>>(
  message: T,
): T {
  const ctx = storage.getStore();
  if (!ctx && !hasOutboundContextCarriers()) return message;
  const out: Record<string, unknown> = { ...message };
  if (ctx && out[ENVELOPE_REQUEST_ID] === undefined) {
    out[ENVELOPE_REQUEST_ID] = ctx.rootId;
  }
  if (ctx?.orgId && out[ENVELOPE_ORG_ID] === undefined) {
    out[ENVELOPE_ORG_ID] = ctx.orgId;
  }
  const channel = currentChannel();
  if (channel && out[ENVELOPE_CHANNEL] === undefined) {
    out[ENVELOPE_CHANNEL] = channel;
  }
  applyOutboundContextCarriers(out, 'message');
  return out as T;
}

/**
 * A message sent as JSON text and unsigned, with `injectEnvelope`'s fields added inside the text (still text, so the wire
 * format is unchanged): consumers read the request id from the body, not from broker headers. Anything else as it is.
 */
export function injectEnvelopeText(value: unknown): unknown {
  if (typeof value !== 'string') return value;
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch {
    return value;
  }
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed))
    return value;
  const stamped = injectEnvelope(parsed as Record<string, unknown>);
  return stamped === parsed ? value : JSON.stringify(stamped);
}

/**
 * Build a consumer-side context from a broker envelope (mirrors Python
 * `context_from_envelope`). A message with no id gets a root from `newRoot`,
 * by default an `anon-` one — a propagation gap, not self-initiated machine work.
 */
export function contextFromEnvelope(
  value: unknown,
  newRoot: () => string = newAnonRoot,
): RequestContextStore {
  const env = envelopeOf(value);
  const orgId = sanitizeRootId(envelopeString(env, ENVELOPE_ORG_ID));
  const channel = knownChannel(envelopeString(env, ENVELOPE_CHANNEL));
  return {
    rootId:
      sanitizeRootId(envelopeString(env, ENVELOPE_REQUEST_ID)) ?? newRoot(),
    ...(orgId ? { orgId } : {}),
    ...(channel ? { originChannel: channel } : {}),
  };
}

/** The envelope: the value itself, or the JSON object a text message holds (see `injectEnvelopeText`). Read only. */
function envelopeOf(value: unknown): Record<string, unknown> {
  if (typeof value === 'string') {
    try {
      const parsed: unknown = JSON.parse(value);
      if (
        parsed !== null &&
        typeof parsed === 'object' &&
        !Array.isArray(parsed)
      )
        return parsed as Record<string, unknown>;
    } catch {
      // not JSON: no envelope
    }
    return {};
  }
  return (value ?? {}) as Record<string, unknown>;
}

/** An envelope field is producer-supplied: anything but a string is ignored. */
function envelopeString(
  env: Record<string, unknown>,
  key: string,
): string | undefined {
  const raw = env[key];
  return typeof raw === 'string' ? raw : undefined;
}

function hasHeader(headers: Record<string, string>, name: string): boolean {
  const lower = name.toLowerCase();
  return Object.keys(headers).some((k) => k.toLowerCase() === lower);
}
