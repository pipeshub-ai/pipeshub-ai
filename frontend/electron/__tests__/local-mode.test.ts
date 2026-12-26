import test from 'node:test';
import * as assert from 'node:assert/strict';
import * as fs from 'fs';
import Module from 'module';
import * as os from 'os';
import * as path from 'path';
import type { LocalModeDeps } from '../local-mode';

// Outside Electron `require('electron')` is a path (or throws when its binary was not downloaded).
const loader = Module as unknown as { _load: (request: string, ...rest: unknown[]) => unknown };
const load = loader._load;
loader._load = (request, ...rest) => (request === 'electron' ? { nativeImage: {} } : load(request, ...rest));
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { LocalMode } = require('../local-mode') as typeof import('../local-mode');
loader._load = load;

type Handler = (event: unknown, payload?: unknown) => Promise<Record<string, unknown>>;

function setup(settings: object, wasPicked: (folder: string) => boolean = () => false) {
  const userData = fs.mkdtempSync(path.join(os.tmpdir(), 'ph-local-mode-'));
  fs.writeFileSync(path.join(userData, 'desktop-settings.json'), JSON.stringify(settings));
  const handlers = new Map<string, Handler>();
  const mode = new LocalMode({
    app: { getPath: () => userData, isPackaged: false },
    ipcMain: { handle: (channel: string, handler: Handler) => handlers.set(channel, handler) },
    getWindow: () => null,
    getCredentials: () => null,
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
