import { expect } from 'chai';
import sinon from 'sinon';
import fs from 'fs';
import os from 'os';
import path from 'path';

import {
  claimEmptyStart,
  emptyInstallRefusal,
  emptyStartAccepted,
  emptyStartCode,
  holdsNoSettings,
  noteEntryHeld,
  prepareToMakeSettings,
  USED_REGENERATION,
} from '../../../src/libs/config/empty-redis-guard';
import { classify } from '../../../src/libs/secrets/secretKeys';

describe('libs/config/empty-redis-guard', () => {
  let dir: string;
  const env = (more: NodeJS.ProcessEnv = {}): NodeJS.ProcessEnv => ({
    PIPESHUB_DATA_DIR: dir,
    ...more,
  });
  const file = () => path.join(dir, 'stores.record');

  beforeEach(() => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'empty-guard-'));
  });
  afterEach(() => {
    fs.rmSync(dir, { recursive: true, force: true });
  });

  const accepting = () =>
    env({ PIPESHUB_STORES_CHANGE: emptyStartCode(env()) });

  it('accepts an empty start once, used before anything is made', () => {
    const first = accepting();

    expect(claimEmptyStart(first)).to.be.true;

    expect(claimEmptyStart(first)).to.be.false;
    expect(emptyStartAccepted(first)).to.be.false;
    expect(emptyStartCode(env())).not.to.equal(first.PIPESHUB_STORES_CHANGE);
    // the store record is not touched, and no claim is read as one
    expect(fs.existsSync(file())).to.be.false;
  });

  // two processes can both find the code unused: only one may make the file
  it('accepts it for one of two processes that looked at the same time', () => {
    const first = accepting();
    expect(claimEmptyStart(first)).to.be.true;
    const exists = fs.existsSync.bind(fs);
    sinon
      .stub(fs, 'existsSync')
      .callsFake((p) => !String(p).includes('empty-start') && exists(p));
    try {
      expect(claimEmptyStart(first)).to.be.false;
    } finally {
      sinon.restore();
    }
  });

  it('gives the next code after that one is used too', () => {
    const codes = new Set<string>();
    for (let i = 0; i < 3; i++) {
      const next = accepting();
      codes.add(next.PIPESHUB_STORES_CHANGE!);
      expect(claimEmptyStart(next)).to.be.true;
    }
    expect(codes.size).to.equal(3);
  });

  it('accepts the same code in a replica with a data directory of its own', () => {
    const first = accepting();
    expect(claimEmptyStart(first)).to.be.true;
    const other = fs.mkdtempSync(path.join(os.tmpdir(), 'empty-guard-'));
    try {
      expect(claimEmptyStart({ ...first, PIPESHUB_DATA_DIR: other })).to.be
        .true;
    } finally {
      fs.rmSync(other, { recursive: true, force: true });
    }
  });

  it('keeps the code while it is set where there is no data directory', () => {
    const native = {
      PIPESHUB_DATA_DIR: path.join(dir, 'absent'),
      PIPESHUB_STORES_CHANGE: emptyStartCode(
        env({ PIPESHUB_DATA_DIR: path.join(dir, 'absent') }),
      ),
    };
    expect(claimEmptyStart(native)).to.be.true;
    expect(claimEmptyStart(native)).to.be.true;
  });

  it('claims nothing where no accepted code is set', () => {
    expect(claimEmptyStart(env())).to.be.false;
    expect(fs.readdirSync(dir)).to.deep.equal([]);
  });

  it('refuses, naming the directory and the user, where the use cannot be written', function () {
    // no file mode stops root
    if (process.getuid?.() === 0) this.skip();
    const first = accepting();
    fs.chmodSync(dir, 0o500);
    try {
      expect(() => claimEmptyStart(first)).to.throw(
        `${dir} cannot be written\nby user id ${String(process.getuid?.())}`,
      );
    } finally {
      fs.chmodSync(dir, 0o700);
    }
  });

  it('names the restore of the recovery tool as a way on', () => {
    expect(emptyInstallRefusal({ REDIS_HOST: 'redis' }).message)
      .to.contain('recover restore')
      .and.to.contain('python -m app.config.recover_main list');
  });

  it('asks for the setting to be removed, and says when the code that is set was used', () => {
    const first = accepting();
    expect(emptyInstallRefusal(first).message)
      .to.contain('Remove the setting')
      .and.not.contain('already used');
    claimEmptyStart(first);
    expect(emptyInstallRefusal(first).message)
      .to.contain('already used')
      .and.contain(emptyStartCode(env()));
  });

  const settings = (entries: Record<string, string> = {}) => {
    const data = new Map(Object.entries(entries));
    const reads: string[] = [];
    return {
      data,
      reads,
      get: async <T>(key: string) => {
        reads.push(key);
        return (data.get(key) ?? null) as T | null;
      },
      set: async (key: string, value: string) => {
        data.set(key, value);
      },
      delete: async (key: string) => {
        data.delete(key);
      },
      listKeysInDirectory: async (directory: string) => {
        reads.push('scan');
        return [...data.keys()].filter((key) => key.startsWith(directory));
      },
    };
  };
  const ENTRY = '/services/secretKeys';
  const archive = (stamp: string) =>
    `/recovery/quarantine/${stamp}/services/secretKeys`;
  const OLD = '2026-01-01T00-00-00.000000Z';
  const NEW = '2026-02-01T00-00-00.000000Z';

  it('takes a recovery record as leave for a missing entry until it has been used', async () => {
    const store = settings({ [archive(OLD)]: 'x' });
    expect(await holdsNoSettings(store)).to.be.false;

    store.data.set(ENTRY, 'made');
    await noteEntryHeld(store);
    store.data.delete(ENTRY);

    expect(store.data.get(USED_REGENERATION)).to.equal(OLD);
    expect(await holdsNoSettings(store)).to.be.true;
    // the record stays for `recover restore`, and a later regeneration counts again
    expect(store.data.has(archive(OLD))).to.be.true;
    store.data.set(archive(NEW), 'x');
    expect(await holdsNoSettings(store)).to.be.false;
  });

  it('counts a regeneration on an install that had none when the entry was noted', async () => {
    const store = settings({ [ENTRY]: 'held' });
    await noteEntryHeld(store);
    store.data.delete(ENTRY);
    expect(await holdsNoSettings(store)).to.be.true;

    store.data.set(archive(OLD), 'x');
    expect(await holdsNoSettings(store)).to.be.false;
  });

  it('reads one key on a start that finds the note, and scans nothing', async () => {
    const store = settings({ [ENTRY]: 'held', [USED_REGENERATION]: OLD });
    await noteEntryHeld(store);
    expect(store.reads).to.deep.equal([USED_REGENERATION]);
  });

  it('notes the newest record after making the entry, over an older note', async () => {
    const store = settings({
      [ENTRY]: 'made',
      [USED_REGENERATION]: OLD,
      [archive(OLD)]: 'x',
      [archive(NEW)]: 'x',
    });
    await noteEntryHeld(store, true);
    expect(store.data.get(USED_REGENERATION)).to.equal(NEW);
  });

  // a start may stop, or fail to write, between making the entry and noting: an older note would then stay for good
  it('takes the note away before the entry is made again on the leave of a record', async () => {
    const store = settings({
      [USED_REGENERATION]: OLD,
      [archive(OLD)]: 'x',
      [archive(NEW)]: 'x',
    });
    await prepareToMakeSettings(env(), store);
    expect(store.data.has(USED_REGENERATION)).to.be.false;
    // still allowed where the entry then is not written
    expect(await holdsNoSettings(store)).to.be.false;

    store.data.set(ENTRY, 'made');
    await noteEntryHeld(store);
    expect(store.data.get(USED_REGENERATION)).to.equal(NEW);
  });

  it('keeps the note where no record is newer than it', async () => {
    const store = settings({ [USED_REGENERATION]: OLD, [archive(OLD)]: 'x' });
    await prepareToMakeSettings(accepting(), store);
    expect(store.data.get(USED_REGENERATION)).to.equal(OLD);
  });

  it('notes nothing while the entry is missing', async () => {
    const store = settings({ [archive(OLD)]: 'x' });
    await noteEntryHeld(store);
    expect(store.data.has(USED_REGENERATION)).to.be.false;
  });

  it('goes on where the note cannot be written', async () => {
    const store = settings({ [ENTRY]: 'held' });
    store.set = async () => {
      throw new Error('READONLY');
    };
    await noteEntryHeld(store);
    expect(store.data.has(USED_REGENERATION)).to.be.false;
  });

  it('stores the note plain, so that a lost SECRET_KEY does not stop its use', () => {
    expect(classify(USED_REGENERATION)).to.equal('plain');
  });

  it('gives another code for another Redis server, database, namespace or prefix', () => {
    const codes = [
      env(),
      env({ REDIS_HOST: 'other' }),
      env({ REDIS_DB: '1' }),
      env({ REDIS_KEY_NAMESPACE: 'ns' }),
      env({ REDIS_KV_PREFIX: 'other:kv:' }),
    ].map(emptyStartCode);
    expect(new Set(codes).size).to.equal(5);
  });
});
