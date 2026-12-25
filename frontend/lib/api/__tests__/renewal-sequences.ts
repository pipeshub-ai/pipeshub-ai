/**
 * Random sequences against an API client that renews a session refused with `APP_SESSION_REQUIRED`: requests, guarded
 * and other refusals, timer refreshes, sign-outs and account changes, in any order and with any answer late.
 */
import { AxiosError, AxiosHeaders, type AxiosInstance, type InternalAxiosRequestConfig } from 'axios';
import { captureSession } from '@/lib/api/session-cache';
import { jsonResponse, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

export interface Account { userId: string; orgId: string }
export const nameOf = (a: Account) => `${a.userId}:${a.orgId}`;

/** mulberry32 */
export function random(seed: number) {
  let s = seed >>> 0;
  return () => {
    s = (s + 0x6d2b79f5) >>> 0;
    let t = s;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

let serial = 0;
export const tokenFor = (a: Account, session: boolean) =>
  jwtExpiringIn(3600, { ...a, n: ++serial, ...(session ? { tokenClass: 'session' } : {}) });

const claims = (token: string) =>
  JSON.parse(atob(token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/'))) as Account & { tokenClass?: string };

const refusal = (status: number, code: string) => ({ status, data: { error: { code, message: code } } });

export interface World {
  clients: AxiosInstance[];
  /** Whose session the refresh credential in this call belongs to. */
  refreshedAs: (init: RequestInit | undefined) => Account | null;
  actions: Record<string, () => void | Promise<unknown>>;
  /** Whose token the page holds now. */
  token: () => string | null;
}

export interface Totals { sent: number; repeats: number; dropped: number; cancelled: number; signInAgain: number; refreshes: number }

export async function play(seed: number, world: World, setFetch: (f: typeof fetch) => void, totals: Totals): Promise<string[]> {
  const rnd = random(seed);
  const pick = <T,>(xs: readonly T[]): T => xs[Math.floor(rnd() * xs.length)];
  const late = () => new Promise<void>((r) => (rnd() < 0.4 ? queueMicrotask(r) : setTimeout(r, Math.floor(rnd() * 3))));
  const problems: string[] = [];
  const sends = new Map<number, { account: string; status: number; code?: string }[]>();
  const ran = new Map<number, number>();
  let refreshes = 0;

  const adapter = async (config: InternalAxiosRequestConfig) => {
    const id = Number(new URL(config.url ?? '', 'http://x').searchParams.get('id'));
    const token = String(AxiosHeaders.from(config.headers).get('Authorization') ?? '').replace('Bearer ', '');
    const who = token ? claims(token) : null;
    const record = { account: who ? nameOf(who) : 'nobody', status: 0 } as { account: string; status: number; code?: string };
    sends.set(id, [...(sends.get(id) ?? []), record]);
    await late();
    const roll = rnd();
    let reply: { status: number; data: unknown };
    if (!who || roll < 0.08) reply = { status: 401, data: {} };
    else if (roll < 0.12) reply = refusal(403, 'HTTP_FORBIDDEN');
    else if (who?.tokenClass !== 'session' || roll < 0.16) reply = refusal(403, 'APP_SESSION_REQUIRED');
    else { reply = { status: 200, data: { ok: true } }; ran.set(id, (ran.get(id) ?? 0) + 1); }
    record.status = reply.status;
    record.code = (reply.data as { error?: { code?: string } }).error?.code;
    await late();
    const response = { ...reply, statusText: '', headers: new AxiosHeaders(), config };
    if (reply.status === 200) return response;
    throw new AxiosError(`Request failed with status code ${reply.status}`, 'ERR_BAD_REQUEST', config, null, response);
  };
  for (const c of world.clients) c.defaults.adapter = adapter;
  setFetch((async (_url: unknown, init?: RequestInit) => {
    refreshes += 1;
    const as = world.refreshedAs(init);
    await late();
    const roll = rnd();
    if (roll < 0.07) return jsonResponse(503, {});
    if (roll < 0.12 || !as) return jsonResponse(401, {});
    return jsonResponse(200, { accessToken: tokenFor(as, roll > 0.25) });
  }) as typeof fetch);

  interface Asked { id: number; kind: string; as: string; alive: () => boolean; settled?: string }
  const asked: Asked[] = [];
  const steps = 4 + Math.floor(rnd() * 14);
  const trail: string[] = [];
  for (let i = 0; i < steps; i += 1) {
    const held = world.token();
    const as = held ? claims(held) : null;
    if (as && rnd() < 0.72) {
      const kind = pick(['get', 'post', 'post', 'upload'] as const);
      const id = asked.length;
      const entry: Asked = { id, kind, as: nameOf(as), alive: captureSession() };
      asked.push(entry);
      trail.push(`${kind}#${id} as ${entry.as}`);
      const c = pick(world.clients);
      const url = `/api/guarded?id=${id}`;
      const call = kind === 'get' ? c.get(url) : kind === 'post' ? c.post(url, { id })
        // Without the header axios turns a form into JSON, which is no upload any more.
        : c.post(url, new FormData(), { headers: { 'Content-Type': 'multipart/form-data' } });
      call.then(
        () => (entry.settled = 'ok'),
        (e: { type?: string; message?: string }) => (entry.settled = e.type === 'REQUEST_CANCELLED' ? 'cancelled' : `failed ${e.message}`),
      );
      // The client reads whose session it is a few microtasks after the call; a sign-in in the same tick is no person.
      for (let k = 0; k < 10; k += 1) await Promise.resolve();
    } else {
      const name = pick(Object.keys(world.actions));
      trail.push(name);
      void world.actions[name]();
    }
    if (rnd() < 0.6) await late();
  }
  for (let i = 0; i < 80 && asked.some((a) => !a.settled && a.alive()); i += 1) await new Promise((r) => setTimeout(r, 3));
  await new Promise((r) => setTimeout(r, 12));

  for (const a of asked) {
    const log = sends.get(a.id) ?? [];
    const say = (what: string) => problems.push(`seed ${seed}: ${a.kind}#${a.id} ${what}: ${JSON.stringify(log)} settled=${a.settled}\n  ${trail.join(' > ')}`);
    totals.sent += log.length;
    if (!a.settled && a.alive()) say('never settled though its session goes on');
    if (!a.settled) totals.dropped += 1;
    if (a.settled === 'cancelled') totals.cancelled += 1;
    if (a.settled?.includes('Sign out')) totals.signInAgain += 1;
    // A sign-out in the same instant leaves a request without a token, which the server refuses: nobody's, not another's.
    if (log.some((s) => s.account !== a.as && s.account !== 'nobody')) say(`made as ${a.as}, sent as another account`);
    if ((ran.get(a.id) ?? 0) > 1) say('ran twice');
    const refusedByApp = log.filter((s) => s.code === 'APP_SESSION_REQUIRED').length;
    const unauthorized = log.filter((s) => s.status === 401).length;
    const repeats = log.slice(1).filter((_s, i) => log[i].code === 'APP_SESSION_REQUIRED').length;
    totals.repeats += repeats;
    if (repeats > 1) say('repeated more than once after the app-session refusal');
    if (log.length > 1 + repeats + (a.kind === 'get' ? Math.min(1, unauthorized) : 0)) say('sent more often than its refusals allow');
    if (a.kind === 'upload' && log.length > 1) say('an upload was sent twice');
    if (refusedByApp > 2) say('refused more than twice');
  }
  totals.refreshes += refreshes;
  if (refreshes > 2 * asked.length + steps) problems.push(`seed ${seed}: ${refreshes} refreshes for ${asked.length} requests`);
  return problems;
}
