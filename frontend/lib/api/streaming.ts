/**
 * Streaming API module using native fetch
 *
 * WHY NOT AXIOS?
 * ==============
 * Axios does not support Server-Sent Events (SSE) or streaming responses.
 * Axios is built on XMLHttpRequest (in browsers) which buffers the entire
 * response before making it available. This means:
 *
 * 1. No access to response.body.getReader() - Axios doesn't expose the
 *    ReadableStream interface needed to read chunks as they arrive
 *
 * 2. No incremental processing - With axios, you must wait for the complete
 *    response, defeating the purpose of streaming for real-time chat
 *
 * 3. Memory issues - For long streams (like AI chat responses), buffering
 *    the entire response wastes memory and delays the first visible token
 *
 * Native fetch() with ReadableStream API allows us to:
 * - Process chunks immediately as they arrive from the server
 * - Display tokens to the user in real-time (better UX)
 * - Cancel streams mid-flight with AbortController
 * - Handle backpressure properly
 *
 * Note: We still use axios for regular API calls (see axios-instance.ts)
 * where its interceptors, error handling, and request/response transforms
 * are valuable.
 */

import { useAuthStore } from '@/config';
import {
  CHAT_STREAM_ERROR_MESSAGES,
  STREAM_ERROR_MESSAGES,
  StreamError,
  StreamIdleError,
  sessionExpiredError,
  streamFailure,
  streamHttpError,
} from './stream-errors';
import {
  isTokenExpired,
  isRefreshInProgress,
  refreshOrSignOut,
  accountChanged,
  sessionOver,
} from './token-refresh';
import { quietStop, renewForRefusedStream } from './app-session-renewal';
import { captureSession } from './session-cache';
import { getApiBaseUrl } from '@/lib/utils/api-base-url';
import { streamingFetch, isElectron } from '@/lib/electron';
import { generateRequestId } from '@/lib/utils/request-id';
import { uiLanguageHeader } from './ui-language';
import { i18n } from '@/lib/i18n';
import { busyMessage, parseRetryAfter } from './api-error';
import { noteSettingsSaved, watchSetupResponse } from './setup-required';
import { sessionUnavailableMessage } from './session-notice';

/**
 * WP-100: the revision of the durable stream's frames this app reads (`projection/frame-version.ts`): version 2 adds
 * the typed outcome to a run's failure and pushes its spend. A server that does not know the header ignores it.
 */
export const FRAMES_HEADER = 'X-PipesHub-Frames';
export const FRAMES_VERSION = '2';

/**
 * What every stream request says of this app: the person's PipesHub language (G-52, C20.53), which a run answers in
 * unless they write in another, and the frames it reads (WP-100).
 */
export function streamClientHeaders(): Record<string, string> {
  return { ...uiLanguageHeader(), [FRAMES_HEADER]: FRAMES_VERSION };
}

// Default to '' (same origin) rather than `undefined`, because template-string
// concatenation like `${API_BASE_URL}${url}` would otherwise stringify
// `undefined` and produce URLs like `/chat/undefined/api/v1/...`. In our
// standard deployment the Next.js static export is served by the Node.js
// backend, so the API is always same-origin and an empty prefix is correct.
// Override with `NEXT_PUBLIC_API_BASE_URL` at build time for split deployments.
const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? '';

/**
 * Error thrown when an upload fails at the HTTP layer — i.e. the request is
 * rejected BEFORE the SSE stream starts (e.g. a 429 from the rate limiter, a
 * 413 payload-too-large, or a 5xx). Carries the server's structured fields so
 * the UI can show the EXACT reason instead of a generic "upload failed" /
 * "timed out", and so callers can honour `Retry-After` on a 429.
 */
export class UploadHttpError extends Error {
  readonly status: number;
  readonly code?: string;
  /** Seconds to wait before retrying, when the server provided it. */
  readonly retryAfter?: number;

  constructor(opts: {
    status: number;
    message: string;
    code?: string;
    retryAfter?: number;
  }) {
    super(opts.message);
    this.name = 'UploadHttpError';
    this.status = opts.status;
    this.code = opts.code;
    this.retryAfter = opts.retryAfter;
  }
}

/**
 * Build a precise error from a non-OK upload response by reading the JSON error
 * body the API returns (`{ error: { code, message, retryAfter } }`). This is why
 * the user sees the real reason — "Too many requests. Please try again later."
 * — rather than a bare status code or a misleading timeout. Falls back to the
 * `Retry-After` header, then to the status text.
 */
async function readUploadHttpError(response: Response): Promise<UploadHttpError> {
  let message = '';
  let code: string | undefined;
  let retryAfter: number | undefined;
  try {
    const body = await response.clone().json();
    const err = body?.error ?? body;
    if (err && typeof err === 'object') {
      if (typeof err.message === 'string') message = err.message;
      if (typeof err.code === 'string') code = err.code;
      if (typeof err.retryAfter === 'number') retryAfter = err.retryAfter;
    }
  } catch {
    /* non-JSON body — fall back below */
  }
  if (retryAfter == null) {
    // Callers honour any wait the server asks for; only the message caps it.
    retryAfter = parseRetryAfter(response.headers.get('retry-after') ?? undefined, Date.now(), Infinity);
  }
  if (!message) {
    message = [429, 503, 504].includes(response.status)
      ? busyMessage(parseRetryAfter(retryAfter))
      : i18n.t('apiError.uploadFailed');
  }
  return new UploadHttpError({ status: response.status, message, code, retryAfter });
}

/**
 * Resolve a fresh access token before issuing a stream.
 *
 * Native `fetch` bypasses the axios request interceptor, so this is the
 * one place where stream callers coordinate with the proactive refresh
 * scheduler:
 * - if the token is past the 90 s buffer, refresh first
 * - if a refresh is already in flight (timer or 401 retry), await the
 *   shared promise so we don't send the about-to-be-rotated token
 *
 * Returns the token (possibly refreshed), or `{ sessionExpired: true }` when
 * the refresh failed (the person has been signed out) or the session ended
 * while it was out. Caller should `onError` and bail. Throws an `AbortError`
 * (a quiet stop) when the refresh handed over another account's token, or the
 * session ended just after it: the stream is never sent as them.
 */
async function ensureFreshToken(): Promise<
  { token: string | null; sessionExpired: false } | { token: null; sessionExpired: true }
> {
  let token = useAuthStore.getState().accessToken;
  if (!token) {
    return { token: null, sessionExpired: false };
  }

  if (isRefreshInProgress() || isTokenExpired(token)) {
    const current = captureSession();
    const outcome = await refreshOrSignOut(token);
    if (sessionOver(outcome)) {
      return { token: null, sessionExpired: true };
    }
    // No answer keeps the token we have; one that has run out fails this stream, not the session.
    if (outcome === 'unreachable' && isTokenExpired(token, 0)) throw new StreamError(sessionUnavailableMessage());
    // Read and checked in one step: since refreshOrSignOut checked, the store may have changed, and the session
    // may have ended, also when the same person signed in again.
    const refreshed = useAuthStore.getState().accessToken;
    if (outcome === 'account-changed' || !current() || accountChanged(token, refreshed)) {
      const stop = new Error('The signed-in account changed.');
      stop.name = 'AbortError';
      throw stop;
    }
    token = refreshed;
  }

  return { token, sessionExpired: false };
}

/**
 * Throws what `renewForRefusedStream` said about a refused stream; returns for any other refusal. Not
 * async, and called in the step the renewal ends in, so a sign-out cannot come between the check of
 * `live` and the caller hearing it. The words are shown as they are (`serverText`), without the
 * refusal's code, which screens word as "sign in again".
 */
function throwIfRenewed(
  message: string | null,
  live: () => boolean,
  asError: (message: string) => Error,
): void {
  if (!message) return;
  throw live() ? asError(message) : quietStop();
}

const renewedStreamError = (status: number) => (message: string): Error =>
  new StreamError(message, status, undefined, { serverText: true });

export interface StreamingOptions {
  onChunk: (chunk: string) => void;
  onComplete: () => void;
  onError: (error: Error) => void;
  signal?: AbortSignal;
}

/**
 * Make a streaming request using native fetch
 *
 * @param url - API endpoint path (relative to base URL)
 * @param body - Request body to send
 * @param options - Streaming callbacks and options
 */
export async function streamRequest(
  url: string,
  body: Record<string, unknown>,
  options: StreamingOptions
): Promise<void> {
  const { onChunk, onComplete, onError, signal } = options;

  let responseStarted = false;
  try {
    const current = captureSession();
    const { token, sessionExpired } = await ensureFreshToken();
    if (sessionExpired) {
      onError(sessionExpiredError());
      return;
    }

    const requestInit: RequestInit = {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'x-request-id': generateRequestId(),
        ...streamClientHeaders(),
        ...(token && { Authorization: `Bearer ${token}` }),
      },
      body: JSON.stringify(body),
      signal,
    };

    const response = isElectron()
      ? await streamingFetch(`${getApiBaseUrl()}${url}`, requestInit)
      : await fetch(`${API_BASE_URL}${url}`, requestInit);

    if (!response.ok) {
      const live = () => current() && !signal?.aborted;
      throwIfRenewed(await renewForRefusedStream(response, token, live), live, renewedStreamError(response.status));
      await watchSetupResponse(response);
      throw await streamHttpError(response);
    }
    noteSettingsSaved(url, body);
    responseStarted = true;

    const reader = response.body?.getReader();
    if (!reader) {
      throw new Error('No response body available for streaming');
    }

    const decoder = new TextDecoder();

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      const chunk = decoder.decode(value, { stream: true });
      onChunk(chunk);
    }

    onComplete();
  } catch (error) {
    // Don't report abort errors as actual errors
    if (error instanceof Error && error.name === 'AbortError') {
      return;
    }
    onError(streamFailure(error, responseStarted));
  }
}

/**
 * Create an abort controller for cancelling streaming requests
 */
export function createStreamController(): {
  controller: AbortController;
  signal: AbortSignal;
  abort: () => void;
} {
  const controller = new AbortController();
  return {
    controller,
    signal: controller.signal,
    abort: () => controller.abort(),
  };
}

/**
 * SSE Event structure
 */
export interface SSEEvent<T = unknown> {
  event: string;
  data: T;
  /** The frame's `id:` line, when the server sent one (resume with `Last-Event-ID`). */
  id?: string;
}

/**
 * SSE Streaming options
 */
export interface SSEStreamingOptions<T = unknown> {
  onEvent: (event: SSEEvent<T>) => void;
  onError: (error: Error) => void;
  /** Called once with the response of a successful request, before its body is read. */
  onResponse?: (response: Response) => void;
  signal?: AbortSignal;
  /** POST unless the route answers another method with a stream (`PUT /ai-mode`). */
  method?: 'POST' | 'PUT';
  /** Called for every chunk of the body, comments (`: keep-alive`) included: proof the stream is alive. */
  onChunk?: () => void;
  /** Called just before the request is handed to `fetch`: a failure before it means nothing was sent. */
  onRequest?: () => void;
}

/**
 * Parse SSE buffer into complete events and remaining buffer
 *
 * SSE format:
 * event: event_name
 * data: {"json": "data"}
 *
 * (blank line separates events)
 */
function parseSSEBuffer(buffer: string): {
  complete: SSEEvent[];
  remaining: string;
} {
  const complete: SSEEvent[] = [];
  const lines = buffer.split('\n');

  let currentEvent: { event?: string; data?: string; id?: string } = {};
  let i = 0;
  let lastCompleteLineIndex = -1;

  // The last split entry is incomplete until another newline arrives.
  while (i < lines.length - 1) {
    const rawLine = lines[i];
    const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;

    // Empty line marks end of event
    if (line === '') {
      if (currentEvent.data) {
        try {
          complete.push({
            event: currentEvent.event || 'message',
            data: JSON.parse(currentEvent.data),
            ...(currentEvent.id !== undefined ? { id: currentEvent.id } : {}),
          });
        } catch (e) {
          console.error('Failed to parse SSE data:', currentEvent.data, e);
        }
      }
      currentEvent = {};
      lastCompleteLineIndex = i;
      i++;
      continue;
    }

    const colonIndex = line.indexOf(':');
    const field = colonIndex >= 0 ? line.substring(0, colonIndex) : line;
    const rawValue = colonIndex >= 0 ? line.substring(colonIndex + 1) : '';
    const value = rawValue.startsWith(' ') ? rawValue.substring(1) : rawValue;

    if (field === 'event') {
      currentEvent.event = value;
      i++;
      continue;
    }

    if (field === 'data') {
      // A frame may carry several data lines; the SSE format joins them with a newline.
      currentEvent.data = currentEvent.data === undefined ? value : `${currentEvent.data}\n${value}`;
      i++;
      continue;
    }

    if (line.startsWith('id:')) {
      currentEvent.id = line.substring(line.startsWith('id: ') ? 4 : 3).trim();
      i++;
      continue;
    }

    // Skip comments (lines starting with ':')
    if (line.startsWith(':')) {
      i++;
      continue;
    }

    // Skip unrecognized lines
    i++;
  }

  // Calculate remaining buffer (incomplete event)
  // Keep everything after the last complete event
  const remaining = lastCompleteLineIndex >= 0
    ? lines.slice(lastCompleteLineIndex + 1).join('\n')
    : buffer;

  return { complete, remaining };
}

/**
 * Make a streaming SSE request using native fetch
 * Parses Server-Sent Events format and emits structured events
 *
 * @param url - API endpoint path (relative to base URL)
 * @param body - Request body to send
 * @param options - SSE streaming callbacks and options
 */
export async function streamSSERequest<T = unknown>(
  url: string,
  body: Record<string, unknown>,
  options: SSEStreamingOptions<T>
): Promise<void> {
  const { onEvent, onError, onResponse, onChunk, onRequest, signal, method = 'POST' } = options;

  let responseStarted = false;
  let offline = false;
  try {
    const current = captureSession();
    const { token, sessionExpired } = await ensureFreshToken();
    if (sessionExpired) {
      onError(sessionExpiredError());
      return;
    }

    const requestInit: RequestInit = {
      method,
      headers: {
        'x-request-id': generateRequestId(),
        ...streamClientHeaders(),
        'Content-Type': 'application/json',
        'Accept': 'text/event-stream',
        'client-name': 'pipeshub-ai',
        ...(token && { Authorization: `Bearer ${token}` }),
      },
      body: JSON.stringify(body),
      signal,
    };

    onRequest?.();
    // Sent all the same: a server on this very machine answers without any connection.
    offline = navigator.onLine === false;
    const response = isElectron()
      ? await streamingFetch(`${getApiBaseUrl()}${url}`, requestInit)
      : await fetch(`${API_BASE_URL}${url}`, requestInit);

    if (!response.ok) {
      const live = () => current() && !signal?.aborted;
      throwIfRenewed(await renewForRefusedStream(response, token, live), live, renewedStreamError(response.status));
      // A regenerate or an answer to a card can be refused for missing setup too.
      await watchSetupResponse(response);
      throw await streamHttpError(response, CHAT_STREAM_ERROR_MESSAGES);
    }
    responseStarted = true;
    onResponse?.(response);

    const reader = response.body?.getReader();
    if (!reader) {
      throw new Error('No response body available for streaming');
    }

    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      onChunk?.();

      buffer += decoder.decode(value, { stream: true });

      // Parse SSE events from buffer
      const { complete, remaining } = parseSSEBuffer(buffer);

      // Process complete events
      for (const event of complete) {
        onEvent(event as SSEEvent<T>);
      }

      // Keep incomplete data in buffer
      buffer = remaining;
    }

    // Flush TextDecoder internal state; parse one more time so a trailing
    // complete event is not stranded across the final chunk boundary.
    buffer += decoder.decode(undefined, { stream: false });
    const { complete: tailEvents } = parseSSEBuffer(buffer);
    for (const event of tailEvents) {
      onEvent(event as SSEEvent<T>);
    }
  } catch (error) {
    // Don't report abort errors as actual errors
    if (error instanceof Error && error.name === 'AbortError') {
      return;
    }
    onError(streamFailure(error, responseStarted, CHAT_STREAM_ERROR_MESSAGES, offline));
  }
}

export interface SSEGetOptions<T = unknown> {
  onEvent: (event: SSEEvent<T>) => void;
  onError: (error: Error) => void;
  /** Extra request headers, e.g. `Last-Event-ID` for resume on reconnect. */
  headers?: Record<string, string>;
  signal?: AbortSignal;
  /** The server accepted the stream (2xx), before any frame arrives. `streamSSEGet` only. */
  onOpen?: () => void;
  /**
   * Abort the stream if no bytes arrive for this long ONCE STREAMING HAS BEGUN
   * (i.e. between SSE events, after the response headers arrive). The server
   * heartbeats every ~15s during long work, so silence beyond this means the
   * connection died mid-stream. This deliberately does NOT bound the upload /
   * time-to-first-byte phase — see the note in `streamSSEUpload`. Surfaced via
   * `onError` so the caller can fail/retry instead of hanging forever.
   */
  idleTimeoutMs?: number;
}

const DEFAULT_UPLOAD_IDLE_TIMEOUT_MS = 60_000;

/**
 * An abort signal chained to the caller's, plus a timer that aborts it when no
 * bytes arrive for `idleTimeoutMs`. Callers arm it only once streaming has begun.
 */
function idleWatchdog(signal: AbortSignal | undefined, idleTimeoutMs: number | undefined) {
  const controller = new AbortController();
  let timedOut = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const onExternalAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener('abort', onExternalAbort, { once: true });
  }
  const clear = () => {
    if (timer) clearTimeout(timer);
    timer = undefined;
  };
  return {
    signal: controller.signal,
    abort: () => controller.abort(),
    timedOut: () => timedOut,
    reset: () => {
      if (idleTimeoutMs === undefined) return;
      clear();
      timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, idleTimeoutMs);
    },
    dispose: () => {
      clear();
      if (signal) signal.removeEventListener('abort', onExternalAbort);
    },
  };
}

/**
 * POST a multipart upload and consume its Server-Sent Events response. The KB
 * upload endpoints stream a per-file outcome (`file:succeeded` / `file:failed`)
 * and a final `done` on the SAME response, so the upload and its progress are a
 * single request. `FormData` is sent as the body; do NOT set `Content-Type` (the
 * browser adds the multipart boundary).
 */
export async function streamSSEUpload<T = unknown>(
  url: string,
  formData: FormData,
  options: SSEGetOptions<T>,
): Promise<void> {
  const {
    onEvent,
    onError,
    headers: extraHeaders,
    signal,
    idleTimeoutMs = DEFAULT_UPLOAD_IDLE_TIMEOUT_MS,
  } = options;

  const watchdog = idleWatchdog(signal, idleTimeoutMs);

  let responseStarted = false;
  let callbackFailed = false;
  const dispatch = (event: SSEEvent) => {
    try {
      onEvent(event as SSEEvent<T>);
    } catch (callbackError) {
      callbackFailed = true;
      throw callbackError;
    }
  };

  try {
    const current = captureSession();
    const { token, sessionExpired } = await ensureFreshToken();
    if (sessionExpired) {
      onError(sessionExpiredError());
      return;
    }

    const requestInit: RequestInit = {
      method: 'POST',
      headers: {
        'x-request-id': generateRequestId(),
        ...streamClientHeaders(),
        Accept: 'text/event-stream',
        ...(extraHeaders || {}),
        ...(token && { Authorization: `Bearer ${token}` }),
      },
      body: formData,
      signal: watchdog.signal,
    };

    // Do NOT arm the idle watchdog here. Until the server emits its first SSE
    // byte NO response bytes flow, and it cannot do so until multer has
    // buffered the ENTIRE multipart body. A large upload over real bandwidth
    // (or through Cloudflare) easily exceeds `idleTimeoutMs` during this
    // window, so arming the timer around `fetch` would abort a perfectly
    // healthy upload — the "times out after 60s on the cloud" regression. The
    // upload / time-to-first-byte phase is intentionally left unbounded here,
    // matching the previous axios `timeout: 0` behaviour that worked.
    const response = isElectron()
      ? await streamingFetch(`${getApiBaseUrl()}${url}`, requestInit)
      : await fetch(`${API_BASE_URL}${url}`, requestInit);

    if (!response.ok) {
      const live = () => current() && !signal?.aborted;
      throwIfRenewed(await renewForRefusedStream(response, token, live), live,
        (message) => new UploadHttpError({ status: response.status, message }));
      // Rate limit / payload-too-large / 5xx arrive as a normal JSON response
      // (the rate limiter short-circuits before the SSE handler). Surface the
      // server's exact error so the user knows the real cause.
      const refused = await readUploadHttpError(response.clone());
      // `fetch` skips the API client, so the setup card is opened here.
      await watchSetupResponse(response);
      throw refused;
    }

    responseStarted = true;
    const reader = response.body?.getReader();
    if (!reader) {
      throw new Error('No response body available for streaming');
    }

    // Streaming has begun (200 + readable body). NOW arm the idle watchdog:
    // from here the server heartbeats every ~15s, so silence beyond
    // `idleTimeoutMs` means the stream died. This bounds the headers->first-byte
    // gap and every inter-event gap, but never the upload itself.
    watchdog.reset();

    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      watchdog.reset();
      buffer += decoder.decode(value, { stream: true });
      const { complete, remaining } = parseSSEBuffer(buffer);
      for (const event of complete) {
        dispatch(event);
      }
      buffer = remaining;
    }

    buffer += decoder.decode(undefined, { stream: false });
    const { complete: tailEvents } = parseSSEBuffer(buffer);
    for (const event of tailEvents) {
      dispatch(event);
    }
  } catch (error) {
    // The caller's own handler failed, not the connection: close the stream
    // and hand that error back as it is.
    if (callbackFailed) {
      watchdog.abort();
      onError(error instanceof Error ? error : new Error(String(error)));
      return;
    }
    // A real HTTP error (rate limit, payload too large, 5xx) always takes
    // precedence over the idle watchdog — never report it as a timeout.
    if (error instanceof UploadHttpError) {
      onError(error);
      return;
    }
    if (watchdog.timedOut()) {
      // Shown per file in the upload tracker.
      onError(new StreamError(i18n.t('apiError.stream.uploadStalled')));
      return;
    }
    // External (caller) abort — silent, like the other streamers.
    if (error instanceof Error && error.name === 'AbortError') {
      return;
    }
    // Each file's row shows this message, so never the browser's own
    // "Failed to fetch" / "network error" text.
    onError(streamFailure(error, responseStarted));
  } finally {
    watchdog.dispose();
  }
}

/**
 * GET variant of {@link streamSSERequest} for long-lived, reconnectable streams.
 * EventSource cannot send an Authorization header, so we use fetch +
 * ReadableStream like the chat stream, and let callers supply `Last-Event-ID` to
 * resume after a drop. Returns when the stream ends; the caller decides
 * whether/when to reconnect. (Upload progress is served by the POST-response
 * stream in `streamSSEUpload`, not by this helper.)
 */
export async function streamSSEGet<T = unknown>(
  url: string,
  options: SSEGetOptions<T>,
): Promise<void> {
  const { onEvent, onError, onOpen, headers: extraHeaders, signal, idleTimeoutMs } = options;
  const watchdog = idleWatchdog(signal, idleTimeoutMs);

  let responseStarted = false;
  try {
    const current = captureSession();
    const { token, sessionExpired } = await ensureFreshToken();
    if (sessionExpired) {
      onError(sessionExpiredError());
      return;
    }

    const requestInit: RequestInit = {
      method: 'GET',
      headers: {
        'x-request-id': generateRequestId(),
        ...streamClientHeaders(),
        Accept: 'text/event-stream',
        ...(extraHeaders || {}),
        ...(token && { Authorization: `Bearer ${token}` }),
      },
      signal: watchdog.signal,
    };

    const response = isElectron()
      ? await streamingFetch(`${getApiBaseUrl()}${url}`, requestInit)
      : await fetch(`${API_BASE_URL}${url}`, requestInit);

    if (!response.ok) {
      const live = () => current() && !signal?.aborted;
      throwIfRenewed(await renewForRefusedStream(response, token, live), live, renewedStreamError(response.status));
      await watchSetupResponse(response);
      throw await streamHttpError(response);
    }
    responseStarted = true;

    const reader = response.body?.getReader();
    if (!reader) {
      throw new Error('No response body available for streaming');
    }
    onOpen?.();
    watchdog.reset();

    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      watchdog.reset();
      buffer += decoder.decode(value, { stream: true });
      const { complete, remaining } = parseSSEBuffer(buffer);
      for (const event of complete) {
        onEvent(event as SSEEvent<T>);
      }
      buffer = remaining;
    }

    buffer += decoder.decode(undefined, { stream: false });
    const { complete: tailEvents } = parseSSEBuffer(buffer);
    for (const event of tailEvents) {
      onEvent(event as SSEEvent<T>);
    }
  } catch (error) {
    if (watchdog.timedOut()) {
      onError(new StreamIdleError(STREAM_ERROR_MESSAGES.interrupted));
      return;
    }
    if (error instanceof Error && error.name === 'AbortError') {
      return;
    }
    onError(streamFailure(error, responseStarted));
  } finally {
    watchdog.dispose();
  }
}
