import test from 'node:test';
import * as assert from 'node:assert/strict';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { ApprovedRoots, type RootRequest } from '../persistence/approved-roots';
import { LocalSyncManager, normalizeSyncRootPath } from '../manager';
import type { ServePullPage, ServePullRequest } from '../pull-responder-types';

const SERVER = 'https://pipeshub.example.com/api';

function setup(answer: boolean) {
  const userData = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'pipeshub-approve-')));
  const folder = (name: string) => {
    const made = path.join(userData, name);
    fs.mkdirSync(made, { recursive: true });
    return made;
  };
  const asked: RootRequest[] = [];
  const open = () =>
    new ApprovedRoots(path.join(userData, 'approved.json'), async (request) => {
      asked.push(request);
      return answer;
    });
  return { userData, folder, asked, open };
}

/** Wired as the app wires it; `connectedServer` is the server the app is signed in to. */
const managerOf = (userData: string, roots: ApprovedRoots, connectedServer: () => string | null = () => SERVER) =>
  new LocalSyncManager({
    app: { getPath: () => userData },
    approveRoot: (r) => roots.allow(r),
    isRootApproved: (r) => roots.has(r),
    connectedServer,
  });

const start = (manager: LocalSyncManager, rootPath: string, connectorId = 'c-1') =>
  manager.start({ connectorId, connectorName: 'My files', rootPath, apiBaseUrl: SERVER });

const pull = (overrides: Partial<ServePullRequest> = {}): ServePullRequest => ({
  connectorId: 'c-1', runId: 'run-1', batchIndex: 0, mode: 'FULL', cursor: null, maxEvents: 50, ...overrides,
});

/** The whole answer is compared, so that nothing about the folder can be in it. */
const refusal = (request: ServePullRequest) => ({
  ok: false,
  connectorId: request.connectorId,
  runId: request.runId,
  batchIndex: request.batchIndex,
  error: {
    code: 'CONFIG_MISMATCH',
    message: `connector ${request.connectorId} has no sync folder configured on this machine`,
    retryable: false,
  },
});

test('a folder the server names is not mounted when the person says no, and nothing is remembered of it', async () => {
  const { userData, folder, asked, open } = setup(false);
  const roots = open();
  const manager = managerOf(userData, roots);
  const home = folder('home');

  await assert.rejects(start(manager, home), /not approved on this computer/);
  assert.equal((manager.getStatus('c-1') as { watcherState: string }).watcherState, 'stopped');
  assert.equal(manager.getRootPath('c-1'), null, 'the content requests of the server have no root either');
  assert.deepEqual(asked.map((r) => [r.connectorId, r.rootPath]), [['c-1', home]]);

  await assert.rejects(start(manager, home), /not approved/);
  assert.equal(asked.length, 1, 'not asked again on every page');
});

test('a folder chosen in the picker is mounted without a question, for that connector, also after a restart', async () => {
  const { userData, folder, asked, open } = setup(false);
  const docs = folder('docs');
  const roots = open();
  roots.pick(normalizeSyncRootPath(docs));
  const manager = managerOf(userData, roots);
  try {
    await start(manager, docs);
    assert.equal(manager.getRootPath('c-1'), docs);
    await manager.shutdown();

    const after = open();
    const again = managerOf(userData, after);
    assert.deepEqual(await again.bootstrapFromJournal(), [{ connectorId: 'c-1', ok: true }]);
    await again.shutdown();
    assert.equal(asked.length, 0);
    assert.equal(await after.allow({ connectorId: 'c-2', rootPath: docs, apiBaseUrl: SERVER }), false);
    assert.equal(await after.allow({ connectorId: 'c-1', rootPath: docs, apiBaseUrl: 'https://other.example' }), false);
  } finally {
    await manager.shutdown();
  }
});

test('a root changed on the server does not move a mounted connector without a yes', async () => {
  const { userData, folder, open } = setup(false);
  const docs = folder('docs');
  const roots = open();
  roots.pick(docs);
  const manager = managerOf(userData, roots);
  try {
    await start(manager, docs);
    await assert.rejects(start(manager, folder('home')), /not approved/);
    assert.equal(manager.getRootPath('c-1'), docs);
    assert.equal((manager.getStatus('c-1') as { rootPath?: string }).rootPath, docs);
  } finally {
    await manager.shutdown();
  }
});

test('an install from before is asked once for its folder, two starts at a time share the question', async () => {
  const { folder, asked, open } = setup(true);
  const request = { connectorId: 'c-1', rootPath: folder('docs'), apiBaseUrl: SERVER };
  const roots = open();
  assert.deepEqual(await Promise.all([roots.allow(request), roots.allow(request)]), [true, true]);
  assert.equal(await open().allow(request), true);
  assert.equal(asked.length, 1);
});

test('a folder synced before anybody was asked gives the server no files until the person says yes', async () => {
  const { userData, folder, open } = setup(false);
  const docs = folder('docs');
  const earlier = new LocalSyncManager({
    app: { getPath: () => userData }, approveRoot: async () => true, isRootApproved: () => true, connectedServer: () => SERVER,
  });
  await start(earlier, docs);
  await earlier.shutdown();

  const roots = open();
  const manager = managerOf(userData, roots);
  const served = (server: string | null = SERVER) => manager.getServedRootPath('c-1', server, (r) => roots.has(r));
  try {
    assert.equal(manager.getRootPath('c-1'), docs, 'the journal still knows the folder');
    assert.equal(served(), null);
    await assert.rejects(start(manager, docs), /not approved/);
    assert.equal(served(), null);
    roots.pick(normalizeSyncRootPath(docs));
    await start(manager, docs);
    assert.equal(served(), docs);
    assert.equal(served('https://other.example/api'), null, 'another server reads nothing with the same connector id');
    assert.equal(served(null), null);
  } finally {
    await manager.shutdown();
  }
});

test('a folder is listed only for the connected server it was approved for', async () => {
  const { userData, folder, asked, open } = setup(false);
  const docs = folder('docs');
  fs.writeFileSync(path.join(docs, 'a.txt'), 'a');
  const roots = open();
  roots.pick(normalizeSyncRootPath(docs));
  let server: string | null = SERVER;
  const manager = managerOf(userData, roots, () => server);
  try {
    await start(manager, docs);
    const listed = (await manager.servePull(pull())) as ServePullPage;
    assert.equal(listed.ok, true, JSON.stringify(listed));
    assert.equal(listed.rootPath, docs);
    assert.deepEqual(listed.events.map((e) => e.path), ['a.txt']);

    for (const other of ['https://other.example/api', null]) {
      server = other;
      for (const request of [
        pull(), // the page saved for a repeated request
        pull({ runId: 'run-2' }),
        pull({ runId: 'run-3', mode: 'INCREMENTAL' }),
        pull({ runId: 'run-4', mode: 'INCREMENTAL', cursor: listed.cursor }),
        pull({ connectorId: 'never-seen' }),
      ]) {
        assert.deepEqual(await manager.servePull(request), refusal(request));
      }
    }
    assert.ok(
      manager.journal.listBatches('c-1').every((b) => b.status === 'pending'),
      'a refused pull acknowledges nothing',
    );

    // Signed in to another server while the pull waits for its turn: it is still the first server's pull.
    server = 'https://other.example/api';
    const waiting = manager.servePull(pull({ runId: 'run-5' }));
    server = SERVER;
    assert.deepEqual(await waiting, refusal(pull({ runId: 'run-5' })));

    assert.deepEqual(await manager.servePull(pull()), listed, 'refused pulls do not disturb the run of the approved server');
    assert.equal(asked.length, 0, 'a pull from another server opens no dialog');
  } finally {
    await manager.shutdown();
  }
});

test('a pull for a folder nobody approved yet is refused without mounting it or asking', async () => {
  const { userData, folder, asked, open } = setup(true);
  const docs = folder('docs');
  const earlier = new LocalSyncManager({
    app: { getPath: () => userData }, approveRoot: async () => true, isRootApproved: () => true, connectedServer: () => SERVER,
  });
  await start(earlier, docs);
  await earlier.shutdown();

  const manager = managerOf(userData, open());
  try {
    assert.deepEqual(await manager.servePull(pull()), refusal(pull()));
    assert.equal((manager.getStatus('c-1') as { watcherState: string }).watcherState, 'stopped');
    assert.equal(asked.length, 0);
    await start(manager, docs);
    assert.equal((await manager.servePull(pull())).ok, true, 'served after the yes');
  } finally {
    await manager.shutdown();
  }
});

test('a mounted folder is asked about again when another server starts the same connector', async () => {
  const { userData, folder, asked, open } = setup(false);
  const docs = folder('docs');
  const roots = open();
  roots.pick(normalizeSyncRootPath(docs));
  const manager = managerOf(userData, roots);
  try {
    await start(manager, docs);
    await assert.rejects(
      manager.start({ connectorId: 'c-1', connectorName: 'My files', rootPath: docs, apiBaseUrl: 'https://other.example/api' }),
      /not approved/,
    );
    assert.equal(asked.length, 1);
  } finally {
    await manager.shutdown();
  }
});

test('a root another connector watches is refused before the question, and the mounted folder stays approved', async () => {
  const { userData, folder, asked, open } = setup(true);
  const docs = folder('docs');
  const taken = folder('taken');
  const roots = open();
  const manager = managerOf(userData, roots);
  try {
    await start(manager, docs);
    await start(manager, taken, 'c-2');
    await assert.rejects(start(manager, taken), /already synced by connector/);
    assert.equal(asked.length, 2, 'no question about a folder that cannot be mounted');
    assert.equal(manager.getServedRootPath('c-1', SERVER, (r) => roots.has(r)), docs);
  } finally {
    await manager.shutdown();
  }
});

test('a connector deleted while its question is open is not brought back by a yes', async () => {
  const { userData, folder } = setup(true);
  const docs = folder('docs');
  let answer: (yes: boolean) => void = () => undefined;
  const answers = [Promise.resolve(true), new Promise<boolean>((resolve) => { answer = resolve; })];
  const manager = new LocalSyncManager({
    app: { getPath: () => userData },
    approveRoot: () => answers.shift() ?? Promise.resolve(true),
    isRootApproved: () => true,
    connectedServer: () => SERVER,
  });
  try {
    await start(manager, docs);
    const moved = start(manager, folder('home'));
    assert.deepEqual(await manager.reap([]), ['c-1']);
    answer(true);
    await assert.rejects(moved, /was removed before its folder was approved/);
    assert.deepEqual(manager.journal.listConnectorIds(), []);
    await start(manager, docs, 'c-2');
    await start(manager, folder('home'), 'c-1');
  } finally {
    await manager.shutdown();
  }
});

test('a new connector deleted during its first question is not created by a late yes, and others are left alone', async () => {
  const { userData, folder } = setup(true);
  const docs = folder('docs');
  const open: Array<{ yes: (value: boolean) => void; fail: (error: Error) => void }> = [];
  const manager = new LocalSyncManager({
    app: { getPath: () => userData },
    approveRoot: () => new Promise<boolean>((yes, fail) => { open.push({ yes, fail }); }),
    isRootApproved: () => true,
    connectedServer: () => SERVER,
  });
  try {
    const first = start(manager, docs);
    const kept = start(manager, folder('kept'), 'c-2');
    assert.deepEqual(await manager.reap(['c-2']), ['c-1']);
    open[0].yes(true);
    open[1].yes(true);
    await assert.rejects(first, /was removed before its folder was approved/);
    await kept;
    assert.deepEqual(manager.journal.listConnectorIds(), ['c-2']);

    // Answered with a no or an error, a question leaves nothing behind for the next reap.
    const refused = start(manager, docs, 'c-3');
    open[2].yes(false);
    await assert.rejects(refused, /not approved/);
    const failed = start(manager, docs, 'c-4');
    open[3].fail(new Error('window closed'));
    await assert.rejects(failed, /window closed/);
    assert.deepEqual(await manager.reap(['c-2']), []);

    const again = start(manager, docs, 'c-5');
    open[4].yes(true);
    await again;
    assert.equal(manager.getRootPath('c-5'), docs, 'the folder is free for another connector');
  } finally {
    await manager.shutdown();
  }
});

test('a connector id that cannot name a journal file is refused before the folder is asked for or reserved', async () => {
  const userData = fs.mkdtempSync(path.join(os.tmpdir(), 'approved-roots-id-'));
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'approved-roots-id-root-'));
  const asked: string[] = [];
  const manager = new LocalSyncManager({
    app: { getPath: () => userData },
    approveRoot: async (r) => { asked.push(r.connectorId); return true; },
    isRootApproved: () => true,
    connectedServer: () => 'https://one.example',
  });
  const start = (connectorId: string) => manager.start({
    connectorId, connectorName: 'n', rootPath: root, apiBaseUrl: 'https://one.example',
  });
  try {
    await assert.rejects(start('a/b'), /path separator/);
    assert.deepEqual(asked, []);
    // The folder is still free for another connector.
    await start('c1');
    assert.deepEqual(asked, ['c1']);
  } finally {
    await manager.stop('c1');
    fs.rmSync(userData, { recursive: true, force: true });
    fs.rmSync(root, { recursive: true, force: true });
  }
});
