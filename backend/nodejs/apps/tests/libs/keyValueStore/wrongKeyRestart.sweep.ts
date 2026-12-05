import { createHash } from 'node:crypto';
import { EncryptionService } from '../../../src/libs/encryptor/encryptor';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import { loadConfigurationManagerConfig } from '../../../src/modules/configuration_manager/config/config';
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths';
import { isSecretBearing } from '../../../src/libs/secrets/secretKeys';
import { configCipher } from '../../../src/libs/secrets/configCipher';
import { readConfig } from '../../../src/libs/secrets/updateConfig';
import { makeOrgContext, orgContextStorage } from '../../../src/libs/context/orgContext';
import { CONFIG_SECRET_PLACEHOLDER } from '../../../src/modules/configuration_manager/utils/maskConfigSecrets';

/**
 * A restart with the wrong SECRET_KEY, replayed over every Node route handler that touches a stored secret.
 *
 * seed (right key): every secret-bearing config path is written encrypted, unscoped, org-prefixed, org-suffixed and
 *   both (the shapes the handlers build).
 * wrong (another key): every exported handler factory of the given modules is called, with an empty body and with
 *   one that sends the masked placeholder back. A handler that read a seeded key must answer 503 CONFIG_UNREADABLE or
 *   409 CONFIG_CONFLICT; no handler may write or delete a seeded key; the stored bytes must be the seeded ones.
 * verify (right key): every seeded key still holds the seeded bytes and decrypts to the seeded value.
 */

/** An org id shaped like the Mongo ids the handlers parse. */
export const ORG = '64b7f0c2a1b2c3d4e5f60718';
const USER = '64b7f0c2a1b2c3d4e5f60719';

/** Every string config path, depth first. Node-owned /migrations/ markers carry no secret and are left out. */
export const secretPaths = (paths: object = configPaths): string[] => {
  const out: string[] = [];
  const walk = (node: unknown) => {
    if (typeof node === 'string') {
      const path = node.startsWith('/') ? node : `/${node}`;
      if (!path.startsWith('/migrations/') && isSecretBearing(path) && !path.endsWith('/')) out.push(path);
    } else if (node && typeof node === 'object') {
      Object.values(node).forEach(walk);
    }
  };
  walk(paths);
  const keys = [...new Set(out)];
  const shapes = keys.flatMap((k) => [k, `${ORG}${k}`, `${k}/${ORG}`, `${ORG}${k}/${ORG}`]);
  return shapes.filter(isSecretBearing);
};

const digest = (raw: string | null): string => createHash('sha256').update(raw ?? '<absent>').digest('hex');
const valueFor = (key: string) => ({ seededBy: 'wrong-key-restart', key, providers: [], llm: [], embedding: [] });

/** The process's store, as the services build it from the environment. */
export const connectStore = async (): Promise<KeyValueStoreService> => {
  const kv = KeyValueStoreService.getInstance(loadConfigurationManagerConfig());
  await kv.connect();
  return kv;
};

/** A "restart": the next store and cipher are built again from the environment. Only for the in-process test. */
export const forgetProcessSingletons = async (): Promise<void> => {
  const kvClass = KeyValueStoreService as unknown as { instance?: KeyValueStoreService };
  await kvClass.instance?.disconnect().catch(() => undefined);
  kvClass.instance = undefined;
  (EncryptionService as unknown as { instance?: EncryptionService }).instance = undefined;
};

export const seed = async (kv: KeyValueStoreService, paths: object = configPaths): Promise<Record<string, string>> => {
  const cipher = configCipher();
  const digests: Record<string, string> = {};
  for (const key of secretPaths(paths)) {
    const raw = cipher.encrypt(JSON.stringify(valueFor(key)));
    await kv.delete(key);
    if (!(await kv.compareAndSet<string>(key, null, raw))) throw new Error(`seed ${key}: lost a race`);
    digests[key] = digest(raw);
  }
  return digests;
};

export interface HandlerOutcome {
  handler: string;
  body: string;
  readSeeded: string[];
  wroteSeeded: string[];
  status: number | null;
  code: string | null;
  verdict: 'pass' | 'fail' | 'not-reached';
  detail: string;
}

const MODEL_BODY = {
  modelType: 'llm', provider: 'openAI', modelKey: 'k', isDefault: true,
  configuration: { model: 'm', apiKey: CONFIG_SECRET_PLACEHOLDER }, config: { apiKey: CONFIG_SECRET_PLACEHOLDER },
  roles: {}, customSystemPrompt: 'p', customSystemPromptWebSearch: 'w', storageType: 'local', url: 'https://x.example.com',
};

const PLACEHOLDER_BODY = {
  host: 'smtp.example.com', port: 587, fromEmail: 'a@b.c', username: 'u', password: CONFIG_SECRET_PLACEHOLDER,
  clientId: 'c', clientSecret: CONFIG_SECRET_PLACEHOLDER, tenantId: CONFIG_SECRET_PLACEHOLDER, apiKey: CONFIG_SECRET_PLACEHOLDER,
  enableJit: true, providerKey: 'k', includeImages: true, enabled: true, customSystemPrompt: 'p',
};

/** A stand-in for every collaborator a factory takes besides the store: any property, any call, never thenable. */
const anything: any = new Proxy(function () { /* stand-in */ }, {
  get: (_t, prop) => {
    if (prop === 'then') return undefined;
    if (prop === Symbol.toPrimitive || prop === 'toString') return () => 'http://127.0.0.1:9';
    if (prop === 'toJSON') return () => ({});
    if (prop === Symbol.iterator) return function* () { /* empty */ };
    return anything;
  },
  apply: () => Promise.resolve(anything),
});

const DATA_METHODS = new Set(['get', 'set', 'delete', 'compareAndSet', 'listKeysInDirectory', 'getAllKeys', 'watchKey']);

/** Records which seeded keys a handler read and which it changed, around the real store. */
const recording = (kv: KeyValueStoreService, seeded: Set<string>) => {
  const reads = new Set<string>();
  const writes = new Set<string>();
  const unscoped = (k: string) => (seeded.has(k) ? k : null);
  const proxy = new Proxy(kv, {
    get(target, prop, receiver) {
      const real = Reflect.get(target, prop, receiver);
      if (typeof real !== 'function') return real;
      if (!DATA_METHODS.has(String(prop))) return prop === 'getRawStore' ? () => proxy : real.bind(target);
      return async (...args: unknown[]) => {
        const key = typeof args[0] === 'string' ? unscoped(args[0]) : null;
        if (prop === 'get' && key) reads.add(key);
        const result = await real.apply(target, args);
        if (key && (prop === 'set' || prop === 'delete' || (prop === 'compareAndSet' && result === true))) writes.add(key);
        return result;
      };
    },
  });
  return { proxy, reads, writes };
};

const runHandler = async (
  handler: (req: unknown, res: unknown, next: (e?: unknown) => void) => unknown,
  body: Record<string, unknown>,
): Promise<{ status: number | null; code: string | null; detail: string }> => {
  let status: number | null = null;
  let code: string | null = null;
  let detail = '';
  const res: any = {
    status(c: number) { status = c; return res; },
    json(b: unknown) { status = status ?? 200; detail = JSON.stringify(b).slice(0, 120); return res; },
    send(b: unknown) { status = status ?? 200; detail = String(b).slice(0, 120); return res; },
    end() { status = status ?? 200; return res; },
    setHeader() { return res; },
    getHeader() { return undefined; },
    locals: {},
  };
  const req = {
    body,
    params: { providerKey: 'k', orgId: ORG, id: 'x', configId: 'x', modelType: 'llm', modelKey: 'k', connector: 'atlassian' },
    query: { modelType: 'llm', model: 'm' },
    headers: {},
    user: { orgId: ORG, userId: USER, isAdmin: true }, tokenPayload: { orgId: ORG, userId: USER },
    ip: '127.0.0.1', get: () => undefined, header: () => undefined,
  };
  const next = (e?: unknown) => {
    if (e && typeof e === 'object') {
      const err = e as { statusCode?: number; code?: string; message?: string; name?: string };
      status = err.statusCode ?? 500;
      code = err.code ?? err.name ?? null;
      detail = (err.message ?? '').slice(0, 120);
    }
  };
  const ctx = makeOrgContext({ kind: 'user', orgId: ORG, userId: USER } as never);
  try {
    await Promise.race([
      orgContextStorage.run(ctx, () => Promise.resolve(handler(req, res, next))),
      new Promise((_, reject) => setTimeout(() => reject(new Error('timeout')), 8000)),
    ]);
  } catch (e) {
    next(e);
  }
  return { status, code, detail };
};

/**
 * `wrap` turns the recording store into what a module's factories take, for handlers that take a store their
 * routes build per request; by default they get the store itself.
 */
export const sweepHandlers = async (
  kv: KeyValueStoreService,
  modules: Record<string, Record<string, unknown>>,
  wrap: Record<string, (store: KeyValueStoreService) => unknown> = {},
  paths: object = configPaths,
): Promise<HandlerOutcome[]> => {
  const seeded = new Set(secretPaths(paths));
  const outcomes: HandlerOutcome[] = [];
  for (const [moduleName, exports] of Object.entries(modules)) {
    for (const [name, factory] of Object.entries(exports)) {
      if (typeof factory !== 'function' || /^[A-Z]/.test(name)) continue;
      for (const [bodyName, body] of [['empty', {}], ['placeholder', PLACEHOLDER_BODY], ['model', MODEL_BODY]] as const) {
        const { proxy, reads, writes } = recording(kv, seeded);
        let made: unknown;
        try {
          const store = wrap[moduleName] ? wrap[moduleName](proxy) : proxy;
          made = (factory as (...a: unknown[]) => unknown)(store, anything, anything, anything, anything);
        } catch {
          continue; // not a handler factory
        }
        let result: { status: number | null; code: string | null; detail: string };
        if (typeof made === 'function') {
          result = await runHandler(made as never, { ...body });
        } else if (made && typeof (made as Promise<unknown>).then === 'function') {
          // An exported reader (store in, value out): resolving after reading an unreadable key is answering a value.
          await (made as Promise<unknown>).catch(() => undefined);
          if (bodyName !== 'empty') continue;
          // Called again with the store alone, so its options keep their defaults.
          const store = wrap[moduleName] ? wrap[moduleName](proxy) : proxy;
          reads.clear();
          writes.clear();
          result = await Promise.resolve((factory as (s: unknown) => unknown)(store)).then(
            (value) => ({ status: 200, code: null, detail: JSON.stringify(value ?? null).slice(0, 120) }),
            (e: { statusCode?: number; code?: string; name?: string; message?: string }) => ({
              status: e?.statusCode ?? 500,
              code: e?.code ?? e?.name ?? null,
              detail: (e?.message ?? '').slice(0, 120),
            }),
          );
        } else {
          continue;
        }
        const { status, code, detail } = result;
        const readSeeded = [...reads];
        const wroteSeeded = [...writes];
        const refused = (status === 503 && code === 'CONFIG_UNREADABLE') || (status === 409 && code === 'CONFIG_CONFLICT');
        const verdict: HandlerOutcome['verdict'] =
          wroteSeeded.length > 0 || (readSeeded.length > 0 && !refused) ? 'fail' : readSeeded.length > 0 ? 'pass' : 'not-reached';
        outcomes.push({ handler: `${moduleName}.${name}`, body: bodyName, readSeeded, wroteSeeded, status, code, verdict, detail });
      }
    }
  }
  return outcomes;
};

/** The stored bytes of every seeded key, compared with the seed. Returns the keys that differ. */
export const changedKeys = async (kv: KeyValueStoreService, digests: Record<string, string>): Promise<string[]> => {
  const changed: string[] = [];
  for (const [key, want] of Object.entries(digests)) {
    if (digest(await kv.get<string>(key)) !== want) changed.push(key);
  }
  return changed;
};

/** With the right key again: every seeded key decrypts to what was seeded. Returns the keys that do not. */
export const unreadableWithRightKey = async (kv: KeyValueStoreService, paths: object = configPaths): Promise<string[]> => {
  const cipher = configCipher();
  const bad: string[] = [];
  for (const key of secretPaths(paths)) {
    try {
      const { value } = await readConfig<{ key?: string }>(kv, cipher, key);
      if (value?.key !== key) bad.push(key);
    } catch {
      bad.push(key);
    }
  }
  return bad;
};
