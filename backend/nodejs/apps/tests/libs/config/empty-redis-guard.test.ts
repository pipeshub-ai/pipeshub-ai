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
} from '../../../src/libs/config/empty-redis-guard';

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

    // another process with the same setting
    expect(claimEmptyStart({ ...first })).to.be.false;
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
      expect(claimEmptyStart({ ...first })).to.be.false;
    } finally {
      sinon.restore();
    }
  });

  // the API's start claims it, and the entry is made later in the same process
  it('lets the process that claimed the code go on using it', () => {
    const first = accepting();
    expect(claimEmptyStart(first)).to.be.true;
    expect(claimEmptyStart(first)).to.be.true;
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

  // `recover regenerate` leaves an empty entry, so no record says that a missing one may be made
  it('takes a missing entry for missing settings, whatever else the store holds', async () => {
    const data = new Map([
      [
        '/recovery/quarantine/2026-01-01T00-00-00.000000Z/services/secretKeys',
        'x',
      ],
    ]);
    const store = {
      get: async <T>(key: string) => (data.get(key) ?? null) as T | null,
      listKeysInDirectory: async () => [...data.keys()],
    };
    expect(await holdsNoSettings(store)).to.be.true;

    data.set('/services/secretKeys', 'an empty one');
    expect(await holdsNoSettings(store)).to.be.false;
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
