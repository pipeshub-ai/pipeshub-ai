/**
 * `PUT /ai-mode` through the shared SSE client. Pre-stream refusals are
 * JSON 4xx; every 200 is an event stream with `progress`, then `done` or `error`, and `: keep-alive`
 * comments between. Only `fetch` is faked.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  installMemoryStorage,
  jsonResponse,
  jwtExpiringIn,
  sseFrame,
  sseResponse,
} from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: () => undefined };
});

const { useAuthStore } = await import('@/config');
const { AiModeApi, AI_MODE_IDLE_TIMEOUT_MS } = await import('../api');

const fetchMock = vi.fn<typeof fetch>();
const REQUEST = { mode: 'cpu', overrides: {}, contractVersion: 1, confirmDiffHash: 'sha256:abc' };

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600) });
  vi.spyOn(console, 'error').mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('AiModeApi.apply', () => {
  it('sends a PUT with the confirmed hash and reads progress, keep-alives and done', async () => {
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        sseFrame('progress', { step: 'validating' }),
        ': keep-alive\n\n',
        sseFrame('progress', { step: 'health_check' }),
        ': keep-alive\n\n: keep-alive\n\n',
        sseFrame('progress', { step: 'saving' }),
        sseFrame('progress', { step: 'publishing' }),
        sseFrame('done', { changed: true, mode: 'cpu', docDigest: 'sha256:new' }),
      ]),
    );
    const steps: string[] = [];

    const outcome = await AiModeApi.apply(REQUEST, { onProgress: (p) => steps.push(p.step) });

    expect(outcome).toEqual({ kind: 'done', changed: true, mode: 'cpu', reconciled: false });
    expect(steps).toEqual(['validating', 'health_check', 'saving', 'publishing']);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/api\/v1\/configurationManager\/ai-mode$/);
    expect(init?.method).toBe('PUT');
    expect(JSON.parse(String(init?.body))).toEqual(REQUEST);
  });

  it('reads the no-op 200 as a stream with a single done{changed:false}', async () => {
    fetchMock.mockResolvedValueOnce(sseResponse([sseFrame('done', { changed: false, mode: 'cpu' })]));
    expect(await AiModeApi.apply(REQUEST)).toEqual({ kind: 'done', changed: false, mode: 'cpu', reconciled: false });
  });

  it('reports a reconciled save as done', async () => {
    fetchMock.mockResolvedValueOnce(sseResponse([sseFrame('done', { changed: true, reconciled: true, mode: 'cpu' })]));
    expect(await AiModeApi.apply(REQUEST)).toMatchObject({ kind: 'done', reconciled: true });
  });

  it('reads an error event as a refusal with its code', async () => {
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        sseFrame('progress', { step: 'health_check' }),
        sseFrame('error', { code: 'HEALTH_CHECK_FAILED', model: 'Local model' }),
      ]),
    );
    expect(await AiModeApi.apply(REQUEST)).toEqual({
      kind: 'refused',
      refusal: { code: 'HEALTH_CHECK_FAILED', rawCode: 'HEALTH_CHECK_FAILED', message: null, reasons: [], model: 'Local model' },
    });
  });

  it('reads the model key a failed health check names, as the server sends it', async () => {
    fetchMock.mockResolvedValueOnce(sseResponse([sseFrame('error', { code: 'HEALTH_CHECK_FAILED', modelKey: 'k-local' })]));
    expect(await AiModeApi.apply(REQUEST)).toMatchObject({
      kind: 'refused',
      refusal: { code: 'HEALTH_CHECK_FAILED', modelKey: 'k-local' },
    });
  });

  it('reads a failed save as its own refusal', async () => {
    fetchMock.mockResolvedValueOnce(sseResponse([sseFrame('progress', { step: 'saving' }), sseFrame('error', { code: 'AI_MODE_SAVE_FAILED' })]));
    expect(await AiModeApi.apply(REQUEST)).toMatchObject({ kind: 'refused', refusal: { code: 'AI_MODE_SAVE_FAILED' } });
  });

  it('reads the reasons of the error middleware envelope', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(409, { error: { code: 'AI_MODE_CARD_BLOCKED', message: 'This mode is blocked.', details: { reasons: ['NO_LOCAL_LLM'] } } }),
    );
    expect(await AiModeApi.apply(REQUEST)).toMatchObject({
      kind: 'refused',
      refusal: { code: 'AI_MODE_CARD_BLOCKED', reasons: ['NO_LOCAL_LLM'], status: 409 },
    });
  });

  it.each([
    ['documented envelope', { code: 'AI_MODE_DIFF_CHANGED', message: 'The settings changed since the preview.' }],
    ['error middleware envelope', { error: { code: 'AI_MODE_DIFF_CHANGED', message: 'The settings changed since the preview.' } }],
  ])('reads a pre-stream 409 JSON refusal (%s)', async (_name, body) => {
    fetchMock.mockResolvedValueOnce(jsonResponse(409, body));
    const outcome = await AiModeApi.apply(REQUEST);
    expect(outcome).toMatchObject({
      kind: 'refused',
      refusal: { code: 'AI_MODE_DIFF_CHANGED', status: 409, message: 'The settings changed since the preview.' },
    });
  });

  it('reads a pre-stream refusal with reasons', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse(409, { code: 'AI_MODE_CARD_BLOCKED', message: 'This mode is blocked.', reasons: ['NO_LOCAL_LLM'] }),
    );
    expect(await AiModeApi.apply(REQUEST)).toMatchObject({
      kind: 'refused',
      refusal: { code: 'AI_MODE_CARD_BLOCKED', reasons: ['NO_LOCAL_LLM'] },
    });
  });

  it('reads an unknown code as unavailable and keeps the raw code', async () => {
    fetchMock.mockResolvedValueOnce(sseResponse([sseFrame('error', { code: 'AI_MODE_SOMETHING_NEW', message: 'Not today.' })]));
    expect(await AiModeApi.apply(REQUEST)).toEqual({
      kind: 'refused',
      refusal: { code: 'unavailable', rawCode: 'AI_MODE_SOMETHING_NEW', message: 'Not today.', reasons: [] },
    });
  });

  it('reads an unknown progress step as unavailable', async () => {
    fetchMock.mockResolvedValueOnce(
      sseResponse([sseFrame('progress', { step: 'warming', message: 'Warming the model' }), sseFrame('done', { changed: true })]),
    );
    const seen: unknown[] = [];
    await AiModeApi.apply(REQUEST, { onProgress: (p) => seen.push(p) });
    expect(seen).toEqual([{ step: 'unavailable', rawStep: 'warming', message: 'Warming the model' }]);
  });

  it('reads a stream that ends without done or error as interrupted, never as success', async () => {
    fetchMock.mockResolvedValueOnce(sseResponse([sseFrame('progress', { step: 'saving' }), ': keep-alive\n\n']));
    expect(await AiModeApi.apply(REQUEST)).toMatchObject({ kind: 'interrupted', cause: 'dropped' });
  });

  it('reads a dropped connection as interrupted', async () => {
    fetchMock.mockResolvedValueOnce(
      sseResponse({ chunks: [sseFrame('progress', { step: 'saving' })], failWith: new TypeError('network error') }),
    );
    expect(await AiModeApi.apply(REQUEST)).toMatchObject({ kind: 'interrupted' });
  });

  it('keeps the first terminal event', async () => {
    fetchMock.mockResolvedValueOnce(
      sseResponse([sseFrame('error', { code: 'AI_MODE_DIFF_CHANGED' }), sseFrame('done', { changed: true })]),
    );
    expect(await AiModeApi.apply(REQUEST)).toMatchObject({ kind: 'refused', refusal: { code: 'AI_MODE_DIFF_CHANGED' } });
  });
});

describe('AiModeApi.apply before the request goes out', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.spyOn(console, 'log').mockImplementation(() => {});
  });
  afterEach(() => vi.useRealTimers());

  it('reports a session that cannot be refreshed as a failure to retry, not as a save in doubt', async () => {
    // The token ran out while the preview was open, and the refresh gets no answer.
    useAuthStore.setState({ accessToken: jwtExpiringIn(-1), isAuthenticated: true });
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));

    const outcome = AiModeApi.apply(REQUEST);
    await vi.advanceTimersByTimeAsync(120_000);

    expect(await outcome).toMatchObject({ kind: 'refused', refusal: { code: 'unavailable' } });
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/ai-mode'))).toBe(false);
  });
});

/** A stream the test feeds by hand; it errors like a browser's body when the request aborts. */
function handFedStream(signal: AbortSignal | null | undefined) {
  let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
      signal?.addEventListener('abort', () => c.error(new DOMException('The operation was aborted.', 'AbortError')), {
        once: true,
      });
    },
  });
  return {
    response: new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
    push: (text: string) => controller?.enqueue(new TextEncoder().encode(text)),
    close: () => controller?.close(),
  };
}

describe('AiModeApi.apply idle watchdog', () => {
  let stream: ReturnType<typeof handFedStream>;
  let signal: AbortSignal | null | undefined;

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    fetchMock.mockImplementationOnce(async (_url, init) => {
      signal = init?.signal;
      stream = handFedStream(signal);
      return stream.response;
    });
  });
  afterEach(() => vi.useRealTimers());

  it('closes a stream silent for 45 s and reports the connection lost', async () => {
    expect(AI_MODE_IDLE_TIMEOUT_MS).toBe(45_000);
    let settled = false;
    const outcome = AiModeApi.apply(REQUEST).finally(() => {
      settled = true;
    });
    await vi.advanceTimersByTimeAsync(0);
    stream.push(sseFrame('progress', { step: 'health_check' }));
    await vi.advanceTimersByTimeAsync(AI_MODE_IDLE_TIMEOUT_MS - 1);
    expect(settled).toBe(false);

    await vi.advanceTimersByTimeAsync(1);
    expect(await outcome).toEqual({ kind: 'interrupted', cause: 'idle', message: null });
    expect(signal?.aborted).toBe(true);
  });

  it('counts a keep-alive comment as life', async () => {
    let settled = false;
    const outcome = AiModeApi.apply(REQUEST).finally(() => {
      settled = true;
    });
    await vi.advanceTimersByTimeAsync(0);
    stream.push(sseFrame('progress', { step: 'health_check' }));
    await vi.advanceTimersByTimeAsync(40_000);
    stream.push(': keep-alive\n\n');
    await vi.advanceTimersByTimeAsync(40_000);
    expect(settled).toBe(false);

    stream.push(sseFrame('done', { changed: true, mode: 'cpu' }));
    stream.close();
    expect(await outcome).toEqual({ kind: 'done', changed: true, mode: 'cpu', reconciled: false });
    expect(signal?.aborted).toBe(false);
  });
});
