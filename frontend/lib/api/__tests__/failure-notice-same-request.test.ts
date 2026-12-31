/**
 * A success ends only the notice about the same request: same method, address, parameters and body, in the same
 * session, sent after the failure. In every other case the notice stays. The backend is faked at the axios adapter,
 * and each answer is given when the test says so.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import type { AxiosRequestConfig, InternalAxiosRequestConfig } from 'axios';
import { installMemoryStorage, jwtExpiringIn } from './sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const refresh = vi.fn();
vi.mock('../token-refresh', async () => ({
  ...(await vi.importActual<object>('../token-refresh')),
  refreshOrSignOut: (...args: unknown[]) => refresh(...args),
}));

const { keptAboutNotices } = await import('../error-description');
const { useAuthStore } = await import('@/lib/store/auth-store');
const { apiClient } = await import('../axios-instance');
const { clearSessionCache } = await import('../session-cache');
const { toastApiFailure } = await import('../error-toast');
const { useToastStore } = await import('@/lib/store/toast-store');

/** Gives a sent request its answer: a status, and the server's words for a failure. */
type Answer = (status: number, message?: string) => Promise<void>;

const sent: Answer[] = [];
const tick = () => vi.advanceTimersByTimeAsync(1);

apiClient.defaults.adapter = (config: InternalAxiosRequestConfig) =>
  new Promise((resolve, reject) => {
    sent.push(async (status, message) => {
      const response = { data: message ? { message } : {}, status, statusText: '', headers: {}, config };
      const accepted = config.validateStatus ? config.validateStatus(status) : status < 300;
      if (accepted) resolve(response);
      else
        reject(
          Object.assign(new Error(`status ${status}`), { isAxiosError: true, config, response, toJSON: () => ({}) }),
        );
      await tick();
    });
  });

/** Sends a request and returns the way to answer it. */
async function send(
  config: AxiosRequestConfig,
  onError: (error: unknown) => void = () => {},
): Promise<Answer> {
  const at = sent.length;
  void apiClient.request(config).catch(onError);
  await tick();
  expect(sent.length).toBe(at + 1);
  return sent[at];
}

const notices = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting && t.variant === 'error')
    .map((t) => String(t.description));

const signIn = () => useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });

beforeEach(() => {
  vi.useFakeTimers();
  sent.length = 0;
  refresh.mockReset();
  clearSessionCache();
  useToastStore.getState().clearAll();
  signIn();
});

afterEach(() => {
  useToastStore.getState().clearAll();
  vi.useRealTimers();
});

describe('a success of another request', () => {
  it('leaves the notice when only the parameters differ, as for the two chat lists read at once', async () => {
    const owned = await send({ url: '/conversations', params: { source: 'owned' } });
    const shared = await send({ url: '/conversations', params: { source: 'shared' } });
    await owned(500, 'Owned chats failed');
    await shared(200);
    expect(notices()).toEqual(['Owned chats failed.']);
  });

  it('leaves the notice when only the body differs', async () => {
    const a = await send({ method: 'post', url: '/connectors', data: { name: 'A' } });
    await a(409, 'Name taken');
    const b = await send({ method: 'post', url: '/connectors', data: { name: 'B' } });
    await b(200);
    expect(notices()).toEqual(['Name taken.']);
  });

  it('leaves the notice when the same request was already under way when it failed', async () => {
    const first = await send({ url: '/jobs' });
    const second = await send({ url: '/jobs' });
    await first(500, 'Queue full');
    await second(200);
    expect(notices()).toEqual(['Queue full.']);
    await (await send({ url: '/jobs' }))(200);
    expect(notices()).toEqual([]);
  });

  it('leaves the notice for a body that cannot be compared', async () => {
    const upload = () => {
      const data = new FormData();
      data.append('file', new Blob(['x']), 'a.txt');
      return send({ method: 'post', url: '/upload', data, headers: { 'Content-Type': 'multipart/form-data' } });
    };
    await (await upload())(500, 'Upload failed');
    await (await upload())(200);
    expect(notices()).toEqual(['Upload failed.']);
  });

  it.each([['Range'], ['range']])('leaves the notice of a whole download when a part of the file arrives (%s)', async (name) => {
    const file = { url: '/record/r1', params: { textLayer: 'true' } };
    await (await send(file))(500, 'Download failed');
    await (await send({ ...file, headers: { [name]: 'bytes=0-99' } }))(206);
    expect(notices()).toEqual(['Download failed.']);
    await (await send(file))(200);
    expect(notices()).toEqual([]);
  });

  it('leaves the notice of a download when a kept copy is said to be still good (304)', async () => {
    const file = { url: '/record/r1', params: { textLayer: 'true' } };
    await (await send(file))(500, 'Download failed');
    const recheck = { ...file, headers: { 'If-None-Match': '"v1"' }, validateStatus: (s: number) => s === 200 || s === 304 };
    await (await send(recheck))(304);
    expect(notices()).toEqual(['Download failed.']);
    await (await send(recheck))(200);
    expect(notices()).toEqual([]);
  });

  it('leaves the notice for an answer the caller accepts that is not a success', async () => {
    await (await send({ url: '/jobs' }))(500, 'Queue full');
    await (await send({ url: '/jobs', validateStatus: () => true }))(503);
    expect(notices()).toEqual(['Queue full.']);
  });

  it('leaves a notice shared with a failure whose request cannot be compared', async () => {
    await (await send({ url: '/jobs' }))(500, 'Queue full');
    await (await send({ method: 'post', url: '/upload', data: new Blob(['x']) }))(500, 'Queue full');
    await (await send({ url: '/jobs' }))(200);
    expect(notices()).toEqual(['Queue full.']);
  });
});

describe('a success in a later session', () => {
  it('leaves the notice, even after the same request has failed and succeeded there', async () => {
    await (await send({ url: '/jobs' }))(500, 'Queue full');
    clearSessionCache();
    signIn();
    await (await send({ url: '/jobs' }))(500, 'Queue full');
    await (await send({ url: '/jobs' }))(200);
    expect(notices()).toEqual(['Queue full.']);
  });
});

describe('a success of the same request', () => {
  it.each<[string, AxiosRequestConfig]>([
    ['parameters', { url: '/conversations', params: { source: 'owned', page: 1 } }],
    ['a body', { method: 'put', url: '/settings', data: { name: 'A' } }],
    ['no body', { method: 'delete', url: '/jobs/1' }],
  ])('ends its notice, with %s', async (_name, config) => {
    await (await send(config))(500, 'Server is down');
    await (await send(config))(200);
    expect(notices()).toEqual([]);
  });

  it("ends the caller's notice for a quiet call", async () => {
    const config = { url: '/jobs', suppressErrorToast: true };
    await (await send(config, (error) => toastApiFailure(error, "Couldn't load jobs")))(500, 'Queue full');
    expect(notices()).toEqual(['Queue full.']);
    await (await send(config))(200);
    expect(notices()).toEqual([]);
  });
});

/** A small seeded generator (mulberry32), so a failing run is repeated by its number. */
function seeded(seed: number): () => number {
  let a = seed;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

interface Kind {
  /** Which request it is; none for a body that cannot be compared. */
  same: string | null;
  config: () => AxiosRequestConfig;
}

const KINDS: Kind[] = [
  ...['get', 'post'].flatMap((method) =>
    ['/a', '/b'].map((url) => ({ same: `${method} ${url}`, config: () => ({ method, url }) })),
  ),
  ...['owned', 'shared'].map((source) => ({
    same: `get /a ${source}`,
    config: () => ({ url: '/a', params: { source } }),
  })),
  ...[1, 2].map((n) => ({ same: `post /a ${n}`, config: () => ({ method: 'post', url: '/a', data: { n } }) })),
  {
    same: null,
    config: () => ({
      method: 'post',
      url: '/a',
      data: new FormData(),
      headers: { 'Content-Type': 'multipart/form-data' },
    }),
  },
];

// Three words at most on screen, so every notice has its place and the clocks, which are not advanced far, do not matter.
const WORDS = ['First thing failed', 'Second thing failed', 'Third thing failed'];

describe('random requests with random answers', () => {
  it('always shows exactly the failures whose own request has not succeeded since', { timeout: 120_000 }, async () => {
    for (let seed = 1; seed <= 150; seed += 1) {
      const random = seeded(seed);
      const pick = <T,>(items: T[]): T => items[Math.floor(random() * items.length)];
      // A few kinds per run, so that the same request comes up again and again.
      const kinds = [pick(KINDS), pick(KINDS), pick(KINDS)];
      const pending: { kind: Kind; sentAt: number; answer: Answer; session: number }[] = [];
      const failed: { same: string | null; words: string; at: number }[] = [];
      let session = 0;
      clearSessionCache();
      useToastStore.getState().clearAll();
      signIn();

      for (let step = 1; step <= 30; step += 1) {
        const roll = random();
        let did: string;
        if (roll < 0.03) {
          clearSessionCache();
          signIn();
          session += 1;
          // Its notices stay up, and no later success answers them.
          for (const failure of failed) failure.same = null;
          did = 'the session ends';
        } else if (pending.length === 0 || roll < 0.5) {
          const kind = pick(kinds);
          pending.push({ kind, sentAt: step, answer: await send(kind.config()), session });
          did = `send ${kind.same}`;
        } else {
          const [request] = pending.splice(Math.floor(random() * pending.length), 1);
          const ok = random() < 0.5;
          const words = pick(WORDS);
          await request.answer(ok ? 200 : 500, ok ? undefined : words);
          did = `${request.kind.same} answers ${ok ? 'ok' : words}`;
          // An answer for a session that has ended is dropped.
          if (request.session === session) {
            if (!ok) failed.push({ same: request.kind.same, words, at: step });
            else
              for (let i = failed.length - 1; i >= 0; i -= 1) {
                const { same, at } = failed[i];
                if (same !== null && same === request.kind.same && at < request.sentAt) failed.splice(i, 1);
              }
          }
        }
        const expected = [...new Set(failed.map((f) => `${f.words}.`))].sort();
        expect(notices().sort(), `seed ${seed}, step ${step}: ${did}`).toEqual(expected);
      }
    }
  });
});

describe('how many notices are followed', () => {
  it('keeps the latest fifty: an older one stays open whatever succeeds, the newest still ends', async () => {
    for (let n = 0; n <= 50; n += 1) {
      const fail = await send({ url: `/item/${n}` });
      await fail(500, `Failure ${n}`);
    }
    expect(notices()).toHaveLength(51);
    for (const n of [0, 50]) {
      const again = await send({ url: `/item/${n}` });
      await again(200);
    }
    expect(notices()).toContain('Failure 0.');
    expect(notices()).not.toContain('Failure 50.');
  });

  it('a notice no longer followed stays after it is renewed: it is still about what was dropped', async () => {
    const fail = async (url: string, words: string) => (await send({ url }))(500, words);
    await fail('/a', 'Queue full');
    await fail('/b', 'Queue full');
    for (let n = 0; n < 50; n += 1) await fail(`/item/${n}`, `Failure ${n}`);
    await fail('/a', 'Queue full');
    await (await send({ url: '/a' }))(200);
    expect(notices()).toContain('Queue full.');
  });
});

describe('a read replayed after a 401', () => {
  it('counts from its replay, so it answers a failure that came while the session was renewed', async () => {
    refresh.mockImplementation(async () => {
      signIn();
      return 'refreshed';
    });
    const read = await send({ url: '/jobs' });
    const other = await send({ url: '/jobs' });
    await other(500, 'Queue full');
    await read(401, 'token expired');
    await tick();
    expect(sent.length).toBe(3);
    await sent[2](200);
    expect(notices()).toEqual([]);
  });
});

describe('a request that waits for a new token before it is sent', () => {
  it('counts from when it is sent, so it answers a failure that came during the wait', async () => {
    let renewed = () => {};
    refresh.mockImplementation(async () => {
      await new Promise<void>((resolve) => { renewed = resolve; });
      signIn();
      return 'refreshed';
    });
    const other = await send({ url: '/jobs' });
    useAuthStore.setState({ accessToken: jwtExpiringIn(-60, { userId: 'u1', orgId: 'o1' }) });
    void apiClient.request({ url: '/jobs' }).catch(() => {});
    await tick();
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(sent.length).toBe(1);
    await other(500, 'Queue full');
    expect(notices()).toEqual(['Queue full.']);
    renewed();
    await tick();
    expect(sent.length).toBe(2);
    await sent[1](200);
    expect(notices()).toEqual([]);
  });
});

/** Everything this module holds about the notices, as text, and how much of it there is. */
const kept = () => keptAboutNotices();
const entries = () => (JSON.parse(kept()) as [string, unknown[]][]).reduce((n, [, list]) => n + list.length, 0);
const errorToasts = () => useToastStore.getState().toasts.filter((t) => !t.isExiting && t.variant === 'error');

describe('what is kept of a failed request', () => {
  const MARKER = 'M4rker-never-kept';
  const saves: [string, AxiosRequestConfig][] = [
    [
      'the mail server settings',
      {
        method: 'post',
        url: '/api/v1/configurationManager/smtpConfig',
        data: { host: 'mail.example', port: 587, username: 'u', password: MARKER, fromEmail: 'a@b.example' },
      },
    ],
    [
      "a web search provider's key",
      {
        method: 'post',
        url: '/api/v1/configurationManager/web-search/providers',
        data: { provider: 'serper', configuration: { apiKey: MARKER } },
      },
    ],
    ['a secret field on a route not known to carry one', { method: 'put', url: '/notes', data: { a: [{ clientSecret: MARKER }] } }],
    ['text that is neither JSON nor a form', { method: 'put', url: '/notes', data: `line one ${MARKER}` }],
    ['a secret in the parameters', { method: 'get', url: '/notes', params: { token: MARKER } }],
    [
      'a secret under a field name that says nothing, on a route that sends secrets',
      { method: 'post', url: '/api/v1/configurationManager/smtpConfig', data: { value: MARKER } },
    ],
    ['an ordinary save', { method: 'put', url: '/notes', data: { text: MARKER } }],
  ];

  it.each(saves)('keeps nothing of %s, while the notice stands or after it', async (_name, config) => {
    await (await send({ ...config }))(500, 'Not saved');
    expect(notices()).toEqual(['Not saved.']);
    expect(entries()).toBe(1);
    expect(kept()).not.toContain(MARKER);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(notices()).toEqual([]);
    expect(kept()).toBe('[]');
  });

  it.each(saves.slice(0, -1))('makes no fingerprint of %s, so a retry that works leaves its notice', async (_name, config) => {
    await (await send({ ...config }))(500, 'Not saved');
    expect(kept()).not.toContain('"key"');
    await (await send({ ...config }))(200);
    expect(notices()).toEqual(['Not saved.']);
  });

  it.each<[string, () => unknown]>([
    ['closed', () => useToastStore.getState().removeToast(errorToasts()[0].id, 'close')],
    ['dismissed', () => useToastStore.getState().removeToast(errorToasts()[0].id)],
    ['cleared with the others', () => useToastStore.getState().clearAll()],
  ])('lets the entry go when the notice is %s', async (_how, end) => {
    await (await send({ url: '/jobs' }))(500, 'Queue full');
    end();
    expect(kept()).toBe('[]');
  });

  it('holds no request of an ended session, and its notice is answered by no later success', async () => {
    await (await send({ url: '/jobs' }))(500, 'Queue full');
    clearSessionCache();
    signIn();
    expect(entries()).toBe(0);
    await (await send({ url: '/jobs' }))(500, 'Queue full');
    await (await send({ url: '/jobs' }))(200);
    expect(notices()).toEqual(['Queue full.']);
  });

  it('stays small through 200 failures of one notice, each with another body', async () => {
    for (let i = 0; i < 200; i += 1) {
      await (await send({ method: 'put', url: '/notes', data: { i, text: 'x'.repeat(10_000) } }))(500, 'Not saved');
      await vi.advanceTimersByTimeAsync(3000);
    }
    expect(notices()).toEqual(['Not saved.']);
    expect(entries()).toBeLessThanOrEqual(20);
    expect(kept().length).toBeLessThan(2000);
  });
});
