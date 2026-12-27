import test from 'node:test';
import * as assert from 'node:assert/strict';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { directChildPath, LocalSyncJournal } from '../persistence/journal';

function withTempDir(run: (dir: string) => void): void {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'local-sync-journal-'));
  try {
    run(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test('journal records pending batches and marks them synced', () => {
  withTempDir((dir) => {
    const journal = new LocalSyncJournal(dir);
    const connectorId = 'connector-123';

    journal.appendBatch(connectorId, {
      batchId: 'batch-1',
      timestamp: Date.now(),
      events: [
        {
          type: 'CREATED',
          path: 'docs/readme.md',
          timestamp: Date.now(),
          isDirectory: false,
        },
      ],
    });

    let summary = journal.getSummary(connectorId);
    assert.equal(summary.pendingCount, 1);
    assert.equal(summary.failedCount, 0);
    assert.equal(summary.syncedCount, 0);

    journal.updateBatchStatus(connectorId, 'batch-1', 'synced');
    summary = journal.getSummary(connectorId);
    assert.equal(summary.pendingCount, 0);
    assert.equal(summary.failedCount, 0);
    assert.equal(summary.syncedCount, 1);
    assert.equal(summary.lastBatchId, 'batch-1');
    assert.ok(summary.lastAckAt);
  });
});

test('failed batch becomes replayable and clears once marked synced', () => {
  withTempDir((dir) => {
    const journal = new LocalSyncJournal(dir);
    const connectorId = 'connector-reconnect';

    journal.appendBatch(connectorId, {
      batchId: 'batch-r1',
      timestamp: Date.now(),
      events: [{ type: 'CREATED', path: 'a.txt', timestamp: Date.now(), isDirectory: false }],
    });
    journal.updateBatchStatus(connectorId, 'batch-r1', 'failed', { lastError: 'offline' });

    // Simulates the retry loop: getReplayableBatches must still return it.
    let replayable = journal.getReplayableBatches(connectorId);
    assert.equal(replayable.length, 1);
    assert.equal(replayable[0].batchId, 'batch-r1');
    assert.equal(replayable[0].attemptCount, 1);

    // Network returns → dispatcher succeeds → mark synced.
    journal.updateBatchStatus(connectorId, 'batch-r1', 'synced', { lastError: null });
    replayable = journal.getReplayableBatches(connectorId);
    assert.equal(replayable.length, 0);
    assert.equal(journal.readCursor(connectorId).lastAckBatchId, 'batch-r1');
  });
});

test('startup replay sees pending batches left from prior session', () => {
  withTempDir((dir) => {
    const j1 = new LocalSyncJournal(dir);
    const connectorId = 'connector-restart';

    j1.setMeta(connectorId, { apiBaseUrl: 'http://x', rootPath: '/tmp/x' });
    j1.appendBatch(connectorId, {
      batchId: 'batch-s1',
      timestamp: Date.now(),
      events: [{ type: 'CREATED', path: 'b.txt', timestamp: Date.now(), isDirectory: false }],
    });

    // Simulate app restart: new journal instance over the same baseDir.
    const j2 = new LocalSyncJournal(dir);
    assert.deepEqual(j2.listConnectorIds(), [connectorId]);
    const pending = j2.getReplayableBatches(connectorId);
    assert.equal(pending.length, 1);
    assert.equal(pending[0].status, 'pending');
  });
});

test('journal tracks failed batches for replay', () => {
  withTempDir((dir) => {
    const journal = new LocalSyncJournal(dir);
    const connectorId = 'connector-xyz';

    journal.appendBatch(connectorId, {
      batchId: 'batch-a',
      timestamp: Date.now(),
      events: [],
    });
    journal.updateBatchStatus(connectorId, 'batch-a', 'failed', {
      lastError: 'network timeout',
    });

    const pendingOrFailed = journal.getPendingOrFailedBatches(connectorId);
    assert.equal(pendingOrFailed.length, 1);
    assert.equal(pendingOrFailed[0].status, 'failed');
    assert.equal(pendingOrFailed[0].lastError, 'network timeout');
  });
});

test('quarantined batches are excluded from replay queues but counted in summary', () => {
  withTempDir((dir) => {
    const journal = new LocalSyncJournal(dir);
    const connectorId = 'connector-q';

    // Three batches: one synced, one pending, one quarantined.
    journal.appendBatch(connectorId, {
      batchId: 'batch-good',
      timestamp: Date.now(),
      events: [{ type: 'CREATED', path: 'a.txt', timestamp: Date.now(), isDirectory: false }],
    });
    journal.appendBatch(connectorId, {
      batchId: 'batch-pending',
      timestamp: Date.now(),
      events: [{ type: 'CREATED', path: 'b.txt', timestamp: Date.now(), isDirectory: false }],
    });
    journal.appendBatch(connectorId, {
      batchId: 'batch-poison',
      timestamp: Date.now(),
      events: [{ type: 'CREATED', path: 'c.txt', timestamp: Date.now(), isDirectory: false }],
    });
    journal.updateBatchStatus(connectorId, 'batch-good', 'synced');
    journal.updateBatchStatus(connectorId, 'batch-poison', 'quarantined', { lastError: '403 forbidden' });

    // Replay queues skip quarantined.
    const replayable = journal.getReplayableBatches(connectorId);
    assert.equal(replayable.length, 1);
    assert.equal(replayable[0].batchId, 'batch-pending');

    const pendingOrFailed = journal.getPendingOrFailedBatches(connectorId);
    assert.equal(pendingOrFailed.length, 1);
    assert.equal(pendingOrFailed[0].batchId, 'batch-pending');

    // Non-synced helper used by REPLACE full-sync includes quarantined so the
    // history is wiped after a backend reset.
    const nonSynced = journal.getNonSyncedBatches(connectorId);
    assert.equal(nonSynced.length, 2);
    const ids = nonSynced.map((b) => b.batchId).sort();
    assert.deepEqual(ids, ['batch-pending', 'batch-poison']);

    // Summary counts each status separately.
    const summary = journal.getSummary(connectorId);
    assert.equal(summary.pendingCount, 1);
    assert.equal(summary.failedCount, 0);
    assert.equal(summary.quarantinedCount, 1);
    assert.equal(summary.syncedCount, 1);
  });
});

test('getReplayableBatches with includeSynced excludes quarantined', () => {
  withTempDir((dir) => {
    const journal = new LocalSyncJournal(dir);
    const connectorId = 'connector-q2';

    journal.appendBatch(connectorId, {
      batchId: 'batch-1', timestamp: Date.now(),
      events: [{ type: 'CREATED', path: 'a', timestamp: Date.now(), isDirectory: false }],
    });
    journal.appendBatch(connectorId, {
      batchId: 'batch-2', timestamp: Date.now(),
      events: [{ type: 'CREATED', path: 'b', timestamp: Date.now(), isDirectory: false }],
    });
    journal.updateBatchStatus(connectorId, 'batch-1', 'synced');
    journal.updateBatchStatus(connectorId, 'batch-2', 'quarantined', { lastError: 'poison' });

    const all = journal.getReplayableBatches(connectorId, { includeSynced: true });
    // Synced is included, quarantined is not.
    assert.equal(all.length, 1);
    assert.equal(all[0].batchId, 'batch-1');
  });
});

test('a connector id with a path separator names no file', () => {
  withTempDir((dir) => {
    // Test fixture: `dir` is a fresh mkdtemp directory and the names are fixed literals.
    // nosemgrep: javascript.lang.security.audit.path-traversal.path-join-resolve-traversal.path-join-resolve-traversal
    const journal = new LocalSyncJournal(path.join(dir, 'journal'));
    // nosemgrep: javascript.lang.security.audit.path-traversal.path-join-resolve-traversal.path-join-resolve-traversal
    const outside = path.join(dir, 'other.meta.json');
    fs.writeFileSync(outside, '{}');

    for (const id of ['../other', '..\\other', 'a/b']) {
      assert.throws(() => journal.getMeta(id), /path separator/);
      assert.throws(() => journal.removeConnector(id), /path separator/);
    }
    assert.ok(fs.existsSync(outside));
  });
});

test('every journal file path stays directly inside the journal directory', () => {
  withTempDir((dir) => {
    const journal = new LocalSyncJournal(dir);
    // `dir` comes from mkdtemp on an absolute tmpdir, so it is already resolved.
    const isDirectChild = (p: string) => path.dirname(p) === dir;

    // Traversal and absolute ids never name a meta file.
    for (const id of ['../x', 'a/b', '..\\x', '/etc/passwd', 'C:\\x']) {
      assert.throws(() => journal.getMetaPath(id), /path separator/, id);
      assert.throws(() => journal.setMeta(id, {}), /path separator/, id);
    }
    // Journal and cursor names are sanitised, so the same ids land inside the directory.
    for (const id of ['../x', 'a/b', '..\\x', '/etc/passwd']) {
      assert.ok(isDirectChild(journal.getJournalPath(id)), id);
      assert.ok(isDirectChild(journal.getCursorPath(id)), id);
    }

    // A plain connector id works end to end.
    const id = 'connector-abc_1.2';
    const metaPath = journal.getMetaPath(id);
    assert.ok(isDirectChild(metaPath));
    assert.equal(path.basename(metaPath), `${id}.meta.json`);
    assert.ok(isDirectChild(journal.getJournalPath(id)));
    assert.ok(isDirectChild(journal.getCursorPath(id)));
    journal.setMeta(id, { connectorName: 'n' });
    assert.equal(journal.getMeta(id)?.connectorName, 'n');
    assert.deepEqual(journal.listConnectorIds(), [id]);
  });
});

test('directChildPath accepts only a name that is its own file in the directory', () => {
  const cases = [
    {
      impl: path.posix,
      base: '/data/journal',
      rejected: ['', '.', '..', '../x', '../journal-other/x', 'sub/x', 'sub/../x', './x', 'x/', '/etc/passwd', '/data/journal/x'],
    },
    {
      impl: path.win32,
      base: 'C:\\data\\journal',
      rejected: [
        '', '.', '..', '..\\x', '../x', '..\\journal-other\\x', 'sub\\x', 'sub/x', 'C:\\x', 'D:\\x', '\\\\host\\share\\x',
        // A drive prefix is dropped when it is the directory's own drive, so this would name x.meta.json.
        'C:x.meta.json', 'c:x.meta.json', 'D:x.meta.json', 'C:..\\x',
      ],
    },
  ];
  for (const { impl, base, rejected } of cases) {
    for (const name of rejected) {
      assert.throws(() => directChildPath(base, name, impl), /inside the journal directory/, JSON.stringify(name));
    }
    for (const name of ['x.meta.json', '..x.jsonl', '...meta.json', 'connector-abc_1.2.cursor.json']) {
      assert.equal(directChildPath(base, name, impl), `${base}${impl.sep}${name}`);
    }
  }
});

test('files written by an earlier version still open under the same names', () => {
  withTempDir((dir) => {
    const id = '0b9f1c52-6d0e-4a57-9c53-2f1f0f9f7c11';
    const write = (name: string, value: unknown) => fs.writeFileSync(`${dir}/${name}`, `${JSON.stringify(value)}\n`);
    write(`${id}.meta.json`, { connectorId: id, rootPath: '/r' });
    write(`${id}.jsonl`, { batchId: 'b1', status: 'pending' });
    write(`${id}.cursor.json`, { lastAckBatchId: null, lastRecordedBatchId: 'b1' });

    const journal = new LocalSyncJournal(dir);
    assert.deepEqual(journal.listConnectorIds(), [id]);
    assert.equal(journal.getMeta(id)?.rootPath, '/r');
    assert.deepEqual(journal.getPendingOrFailedBatches(id).map((b) => b.batchId), ['b1']);
    assert.equal(journal.readCursor(id).lastRecordedBatchId, 'b1');
    journal.removeConnector(id);
    assert.deepEqual(fs.readdirSync(dir), []);
  });
});
