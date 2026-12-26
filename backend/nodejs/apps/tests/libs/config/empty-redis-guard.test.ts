import { expect } from 'chai';
import fs from 'fs';
import os from 'os';
import path from 'path';

import {
  countEmptyStart,
  emptyStartAccepted,
  emptyStartCode,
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

  it('accepts an empty start once', () => {
    const accepting = env({ PIPESHUB_STORES_CHANGE: emptyStartCode(env()) });
    expect(emptyStartAccepted(accepting)).to.be.true;

    countEmptyStart(accepting);

    expect(emptyStartAccepted(accepting)).to.be.false;
    expect(fs.readFileSync(file(), 'utf8')).to.equal('format=1\nchanges=1\n');
  });

  it('keeps what the record holds, counting one more change', () => {
    fs.writeFileSync(file(), 'format=1\nkey-value=redis\nchanges=2\n');

    countEmptyStart(env({ PIPESHUB_STORES_CHANGE: emptyStartCode(env()) }));

    expect(fs.readFileSync(file(), 'utf8')).to.equal(
      'format=1\nkey-value=redis\nchanges=3\n',
    );
  });

  it('lets the start go on where the record cannot be written', function () {
    // no file mode stops root
    if (process.getuid?.() === 0) this.skip();
    const accepting = env({ PIPESHUB_STORES_CHANGE: emptyStartCode(env()) });
    fs.chmodSync(dir, 0o500);
    try {
      expect(() => countEmptyStart(accepting)).not.to.throw();
    } finally {
      fs.chmodSync(dir, 0o700);
    }
    expect(fs.existsSync(file())).to.be.false;
  });

  it('counts nothing for a start no code accepted', () => {
    countEmptyStart(env());
    expect(fs.existsSync(file())).to.be.false;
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
