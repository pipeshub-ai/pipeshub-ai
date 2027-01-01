import test, { type TestContext } from 'node:test';
import * as assert from 'node:assert/strict';
import * as fs from 'fs';
import Module from 'module';
import * as os from 'os';
import * as http from 'http';
import type { AddressInfo } from 'net';
import * as path from 'path';
import { DesktopCredentialsStore } from '../local-sync/persistence/credentials';
import type { LocalModeDeps } from '../local-mode';

// Outside Electron `require('electron')` is a path (or throws when its binary was not downloaded).
const loader = Module as unknown as { _load: (request: string, ...rest: unknown[]) => unknown };
const load = loader._load;
loader._load = (request, ...rest) => (request === 'electron' ? { nativeImage: {} } : load(request, ...rest));
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { LocalMode } = require('../local-mode') as typeof import('../local-mode');
loader._load = load;

type Handler = (event: unknown, payload?: unknown) => Promise<Record<string, unknown>>;

function setup(settings: object, wasPicked: (folder: string) => boolean = () => false, creds: DesktopCredentialsStore | null = null) {
  const userData = fs.mkdtempSync(path.join(os.tmpdir(), 'ph-local-mode-'));
  fs.writeFileSync(path.join(userData, 'desktop-settings.json'), JSON.stringify(settings));
  const handlers = new Map<string, Handler>();
  const mode = new LocalMode({
    app: { getPath: () => userData, isPackaged: false },
    ipcMain: { handle: (channel: string, handler: Handler) => handlers.set(channel, handler) },
    getWindow: () => null,
    getCredentials: () => creds,
    wasPicked,
    env: { PIPESHUB_LAUNCHER: '/nowhere', PIPESHUB_LAUNCHER_ARGS: 'not json' }, // resolves to no launcher
  } as unknown as LocalModeDeps);
  mode.register();
  const call = (channel: string, payload?: unknown) => (handlers.get(channel) as Handler)({}, payload);
  return { mode, call, userData, cleanup: () => fs.rmSync(userData, { recursive: true, force: true }) };
}

test('local mode saved but no launcher in this build: reported as missing, not as an endless start', async () => {
  const t = setup({ mode: 'local' });
  t.mode.autoStart();
  const state = (await t.call('desktop/state')) as { localAvailable: boolean; local: { state: string; error?: { code: string } } };
  assert.equal(state.localAvailable, false);
  assert.equal(state.local.state, 'failed');
  assert.equal(state.local.error?.code, 'launcher_missing');
  t.cleanup();
});

test('a repository folder the person did not choose in the dialog is refused, and nothing is stored', async () => {
  const chosen = path.join(os.tmpdir(), 'chosen');
  const t = setup({ mode: 'local' }, (folder) => folder === chosen);
  const refused = await t.call('local-repo/add', { rootPath: path.join(os.homedir(), '.ssh') });
  assert.equal(refused.ok, false);
  assert.match(String(refused.error), /folder dialog/);
  assert.equal((await t.call('local-repo/add', { rootPath: { toString: () => chosen } })).ok, false);
  assert.equal(fs.existsSync(path.join(t.userData, 'local-repos.json')), false);
  // The chosen one passes this check and stops at the next: there is no local server to send it to.
  assert.match(String((await t.call('local-repo/add', { rootPath: chosen })).error), /LOCAL_MODE_REQUIRED/);
  t.cleanup();
});

/** Signed in to a local server that answers as told, with its launcher running. */
async function signedIn(t: TestContext, answer: (req: { method: string; url: string }) => { status?: number; body: unknown } | Promise<{ status?: number; body: unknown }>) {
  const calls: { method: string; url: string; user: string }[] = [];
  const server = http.createServer((req, res) => {
    req.resume().on('end', async () => {
      const claims = JSON.parse(Buffer.from(String(req.headers.authorization).split('.')[1], 'base64url').toString());
      const call = { method: String(req.method), url: String(req.url).replace('/api/v1/local-repos', ''), user: claims.userId };
      calls.push(call);
      const { status = 200, body } = await answer(call);
      res.writeHead(status, { 'content-type': 'application/json' }).end(JSON.stringify(body));
    });
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  const creds = new DesktopCredentialsStore({ deviceId: 'd', deviceName: 'n' } as never);
  const signIn = (userId: string, n = 0) => creds.setAccessToken({
    accessToken: `h.${Buffer.from(JSON.stringify({ userId, orgId: 'o', exp: Date.now() / 1000 + 3600 + n })).toString('base64url')}.s`, apiBaseUrl: url,
  });
  const m = setup({ mode: 'local' }, () => true, creds);
  (m.mode as unknown as { launcher: unknown }).launcher = { status: { state: 'running', url } };
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'ph-folder-'));
  fs.writeFileSync(path.join(folder, 'a.txt'), 'a');
  t.after(() => { server.close(); m.cleanup(); fs.rmSync(folder, { recursive: true, force: true }); });
  return { ...m, creds, signIn, calls, folder };
}

test('a folder one account began to send is never finished as another account; a token refresh does not stop it', async (t) => {
  let during: () => void = () => {};
  const s = await signedIn(t, ({ method, url }) => {
    if (method === 'PUT' && !url.endsWith('/files')) { during(); return { body: {} }; }
    return { body: { upload: [], deleted: [], unchanged: 1, rejected: [], state: 'syncing', stored: [] } };
  });
  s.signIn('alice');
  during = () => { s.creds.clear(); s.signIn('bob'); };
  const switched = await s.call('local-repo/add', { rootPath: s.folder });
  assert.equal(switched.ok, false);
  assert.match(String(switched.error), /sign-in/);
  assert.deepEqual(s.calls.map((c) => [c.method, c.user]), [['PUT', 'alice']]);

  // Also when the new token came without a sign-out in between.
  s.signIn('alice');
  during = () => { s.signIn('bob'); };
  assert.equal((await s.call('local-repo/add', { rootPath: s.folder })).ok, false);
  assert.equal(s.calls.some((c) => c.user === 'bob'), false);

  s.signIn('alice');
  during = () => { s.signIn('alice', 60); };
  assert.equal((await s.call('local-repo/add', { rootPath: s.folder })).ok, true);
});

test('the list shows the signed-in account its own folders only', async (t) => {
  const s = await signedIn(t, () => ({ body: { repos: [], upload: [], deleted: [], unchanged: 1, rejected: [], state: 'syncing' } }));
  s.signIn('alice');
  assert.equal((await s.call('local-repo/add', { rootPath: s.folder })).ok, true);
  assert.equal(((await s.call('local-repo/list')) as unknown as unknown[]).length, 1);
  s.signIn('bob');
  assert.deepEqual(await s.call('local-repo/list'), []);
});

test('a repository the server does not have can be removed; another refusal keeps it', async (t) => {
  let status = 409;
  const s = await signedIn(t, ({ method }) => ({ status, body: { detail: method === 'PUT' ? 'You already have 20 repositories' : 'no', repos: [] } }));
  s.signIn('alice');
  assert.equal((await s.call('local-repo/add', { rootPath: s.folder })).ok, false);
  const [entry] = JSON.parse(fs.readFileSync(path.join(s.userData, 'local-repos.json'), 'utf8'));
  assert.equal((await s.call('local-repo/remove', { repoKey: entry.repoKey })).ok, false);
  status = 404;
  assert.equal((await s.call('local-repo/remove', { repoKey: entry.repoKey })).ok, true);
  assert.equal(fs.readFileSync(path.join(s.userData, 'local-repos.json'), 'utf8'), '[]');
});

test('a folder removed while it is being added is not registered again, and its entry is gone', async (t) => {
  const onServer = new Set<string>();
  let atRegister: () => void = () => {};
  const registering = new Promise<void>((resolve) => { atRegister = resolve; });
  let answerRegister: () => void = () => {};
  const held = new Promise<void>((resolve) => { answerRegister = resolve; });
  const s = await signedIn(t, async ({ method, url }) => {
    if (method === 'DELETE') return { status: onServer.delete(url) ? 202 : 404, body: { detail: 'unknown repo' } };
    if (method === 'PUT' && !url.endsWith('/files')) {
      atRegister();
      await held;
      onServer.add(url);
    }
    return { body: { repos: [], upload: [], deleted: [], unchanged: 1, rejected: [], state: 'syncing' } };
  });
  s.signIn('alice');
  const adding = s.call('local-repo/add', { rootPath: s.folder });
  await registering;
  const [entry] = JSON.parse(fs.readFileSync(path.join(s.userData, 'local-repos.json'), 'utf8'));
  const removing = s.call('local-repo/remove', { repoKey: entry.repoKey });
  setTimeout(answerRegister, 200);
  assert.equal((await removing).ok, true);
  assert.equal((await adding).ok, false);
  assert.deepEqual([...onServer], []);
  assert.deepEqual(await s.call('local-repo/list'), []);
  assert.equal(s.calls.some((c) => c.url.endsWith('/manifest')), false);
});

test('a folder added again while its removal is out keeps an entry for what the server holds', async (t) => {
  const onServer = new Set<string>();
  let deleted: () => void = () => {};
  const deleting = new Promise<void>((resolve) => { deleted = resolve; });
  let answerDelete: () => void = () => {};
  const held = new Promise<void>((resolve) => { answerDelete = resolve; });
  const s = await signedIn(t, async ({ method, url }) => {
    if (method === 'DELETE') {
      onServer.delete(url);
      deleted();
      await held;
      return { status: 202, body: { state: 'deleting' } };
    }
    if (method === 'PUT' && !url.endsWith('/files')) onServer.add(url);
    return { body: { repos: [], upload: [], deleted: [], unchanged: 1, rejected: [], state: 'syncing' } };
  });
  s.signIn('alice');
  assert.equal((await s.call('local-repo/add', { rootPath: s.folder })).ok, true);
  const [first] = (await s.call('local-repo/list')) as unknown as { repoKey: string }[];
  const removing = s.call('local-repo/remove', { repoKey: first.repoKey });
  await deleting;
  const adding = s.call('local-repo/add', { rootPath: s.folder });
  setTimeout(answerDelete, 200);
  assert.equal((await removing).ok, true);
  assert.equal((await adding).ok, true);
  const entries = (await s.call('local-repo/list')) as unknown as { repoKey: string }[];
  assert.deepEqual(entries.map((e) => `/${e.repoKey}`), [...onServer]);
  assert.equal(onServer.size, 1);
});
