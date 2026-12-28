import { io, type Socket } from 'socket.io-client';
import { getApiBaseUrl } from '@/lib/utils/api-base-url';

/**
 * Reconnect timing mirrors the desktop socket (electron/local-sync/transport/desktop-socket.ts:
 * RECONNECT_DELAY_MS 2 s, RECONNECT_DELAY_MAX_MS 60 s, and `retryRefusedHandshake` for a
 * handshake the server refused, which socket.io does not retry on its own).
 */
export const RECONNECT_DELAY_MS = 2_000;
export const RECONNECT_DELAY_MAX_MS = 60_000;

/** The one refusal code that means "try again later": the server could not check the session. */
const SESSION_CHECK_UNAVAILABLE_CODE = 'SESSION_CHECK_UNAVAILABLE';
/** The server's whole refusal text for it, for servers that send no `data` with their refusals. */
const SESSION_CHECK_UNAVAILABLE_MESSAGE = 'Unable to check the session right now';

/**
 * True when a refused handshake may succeed later without a new token. Fails
 * closed: when the server sends `data` (`{ code, retryable }`), only the
 * temporary code with `retryable: true` is retried, so an auth code, an unknown
 * code or a flag that disagrees with its code never is. Without `data`, only the
 * exact session-check text is retried.
 */
function isRetryableRefusal(error: unknown): boolean {
  const data = (error as { data?: unknown } | null)?.data;
  if (data !== null && typeof data === 'object' && ('code' in data || 'retryable' in data)) {
    const { code, retryable } = data as { code?: unknown; retryable?: unknown };
    return code === SESSION_CHECK_UNAVAILABLE_CODE && retryable === true;
  }
  const message = (error as { message?: unknown } | null)?.message;
  return typeof message === 'string' && message.trim() === SESSION_CHECK_UNAVAILABLE_MESSAGE;
}

let socket: Socket | null = null;
/** Access token used for the current socket handshake (detect stale reuse). */
let connectedWithToken: string | null = null;
/** Pending retry of a refused handshake; at most one, always cleared on teardown. */
let retryTimer: ReturnType<typeof setTimeout> | null = null;
let refusedHandshakes = 0;
/** The connection was lost, or a try failed, and nothing has asked for a new one since: socket.io tries by itself. */
let lineLost = false;

function getSocketBaseUrl(): string {
  if (typeof window === 'undefined') return '';
  // The desktop app's own origin is app://, so the server URL must come from the
  // same source the HTTP client uses.
  const base = getApiBaseUrl();
  if (base && base.length > 0) {
    return base.replace(/\/$/, '');
  }
  return window.location.origin;
}

/**
 * Socket.IO reads a URL path as a namespace, and the server only serves the root
 * one. A server behind a sub-path (https://host/pipes) serves its socket at
 * https://host/pipes/socket.io, so connect to the origin and move the path into
 * the engine `path`.
 */
function getSocketEndpoint(baseUrl: string): { origin: string; path: string } {
  const url = new URL(baseUrl, window.location.origin);
  return { origin: url.origin, path: `${url.pathname.replace(/\/+$/, '')}/socket.io` };
}

function bearerAuth(accessToken: string): { token: string } {
  return { token: `Bearer ${accessToken}` };
}

type SocketListener = (current: Socket | null) => void;
const socketListeners = new Set<SocketListener>();

function announceSocket(): void {
  for (const listener of [...socketListeners]) listener(socket);
}

function clearRetryTimer(): void {
  if (retryTimer !== null) {
    clearTimeout(retryTimer);
    retryTimer = null;
  }
}

/** `fromStep`: starts at least that many doublings in, for a wider spread. */
function retryRefusedHandshake(target: Socket, fromStep = 0): void {
  if (retryTimer !== null) return;
  refusedHandshakes = Math.max(refusedHandshakes, fromStep);
  const ceiling = Math.min(RECONNECT_DELAY_MS * 2 ** refusedHandshakes, RECONNECT_DELAY_MAX_MS);
  // 50-100 % jitter so many tabs do not come back in the same instant.
  const delay = Math.round(ceiling * (0.5 + Math.random() * 0.5));
  refusedHandshakes += 1;
  retryTimer = setTimeout(() => {
    retryTimer = null;
    if (socket !== target || target.connected) return;
    target.connect();
  }, delay);
}

function attachConnectionListeners(target: Socket): void {
  target.on('connect', () => {
    refusedHandshakes = 0;
    lineLost = false;
    clearRetryTimer();
  });

  target.on('connect_error', (error: Error) => {
    lineLost = true;
    if (isRetryableRefusal(error)) {
      // The server could not check the session for now. Not a sign-out:
      // the handshake was refused, which leaves socket.io inactive, so retry by hand.
      if (!target.active) retryRefusedHandshake(target);
      return;
    }
    // Anything else: a transport or network error is retried by socket.io itself
    // (target.active stays true). A refusal for a bad or expired token is not
    // retried here; the refreshed token reconnects through connectNotificationSocket.
  });

  target.on('disconnect', (reason: string) => {
    lineLost = true;
    // A server that stops (every update does) closes its connections itself, and socket.io never undoes that. Where the
    // server means it (the session ended) it sends `force_logout` first, and this socket is torn down by now. Every page
    // of that server is closed at once, and another server may be up to take them all: 4 to 8 s, not 1 to 2.
    if (reason === 'io server disconnect') retryRefusedHandshake(target, 2);
  });
}

function teardownSocket(): void {
  clearRetryTimer();
  refusedHandshakes = 0;
  lineLost = false;
  if (socket) {
    socket.disconnect();
    socket.removeAllListeners();
    socket = null;
    announceSocket();
  }
  connectedWithToken = null;
}

export function getNotificationSocket(): Socket | null {
  return socket;
}

/**
 * Calls `listener` with the current socket now and with each one that replaces it (a new token makes a new socket, and
 * `removeAllListeners` drops whatever was on the old one), `null` once there is none. Returns the unsubscribe.
 */
export function onNotificationSocket(listener: SocketListener): () => void {
  socketListeners.add(listener);
  listener(socket);
  return () => {
    socketListeners.delete(listener);
  };
}

export function connectNotificationSocket(accessToken: string | null): Socket | null {
  if (typeof window === 'undefined') return null;
  if (!accessToken) return null;

  // Reuse only when still connected with the same token.
  if (socket?.connected && connectedWithToken === accessToken) {
    return socket;
  }

  const url = getSocketBaseUrl();
  if (!url) return null;

  teardownSocket();

  const { origin, path } = getSocketEndpoint(url);
  const created = io(origin, {
    path,
    transports: ['websocket', 'polling'],
    auth: bearerAuth(accessToken),
    autoConnect: true,
    reconnection: true,
    reconnectionDelay: RECONNECT_DELAY_MS,
    reconnectionDelayMax: RECONNECT_DELAY_MAX_MS,
    randomizationFactor: 0.5,
  });
  socket = created;
  connectedWithToken = accessToken;
  attachConnectionListeners(created);
  announceSocket();
  return socket;
}

/**
 * Brings back a lost connection at once: the tab came back into view or the network came back, and waiting for the
 * next scheduled retry, up to a minute away, would miss what arrives meanwhile. A first connection still being made,
 * or one this has just asked for, goes on.
 */
export function ensureNotificationSocketConnected(): void {
  if (!socket || socket.connected || (socket.active && !lineLost)) return;
  clearRetryTimer();
  lineLost = false;
  // `active` while socket.io waits for its next try, or for one that hangs in the network that is gone: connect() alone
  // does nothing then.
  if (socket.active) socket.disconnect();
  socket.connect();
}

export function disconnectNotificationSocket(): void {
  teardownSocket();
}
