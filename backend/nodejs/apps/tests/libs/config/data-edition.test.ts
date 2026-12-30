import { expect } from 'chai';
import * as fs from 'fs';
import * as path from 'path';
import {
  DATA_EDITION_KEY,
  DataEditionRefused,
  EditionStampStore,
  enforceDataEdition,
} from '../../../src/libs/config/data-edition';
import {
  refusePublishedKeyOnNewStore,
  SecretKeyRingError,
} from '../../../src/libs/encryptor/secret-key-ring';
import { DATA_EDITION, opensDataEditionOf } from '../../../src/edition';

// No build calls its edition this, so every build refuses it.
const FOREIGN_EDITION = 'not-an-edition-of-this-product';

class MemoryStore implements EditionStampStore {
  writes = 0;
  constructor(
    public value: string | null = null,
    private readonly otherKeys: string[] = [],
    private readonly lostRaces: string[] = [],
  ) {}

  async get<T>(): Promise<T | null> {
    return this.value as T | null;
  }

  async getAllKeys(): Promise<string[]> {
    return this.value === null
      ? [...this.otherKeys]
      : [...this.otherKeys, DATA_EDITION_KEY];
  }

  async compareAndSet<T>(
    _key: string,
    expected: T | null,
    next: T,
  ): Promise<boolean> {
    const rival = this.lostRaces.shift();
    if (rival !== undefined) {
      this.value = rival;
      return false;
    }
    if (this.value !== expected) return false;
    this.value = next as unknown as string;
    this.writes += 1;
    return true;
  }
}

const quiet = { info: () => undefined };

const refusalOf = async (store: EditionStampStore): Promise<unknown> =>
  enforceDataEdition(store, quiet).then(
    () => expect.fail('the start should have been refused'),
    (e: unknown) => e,
  );

describe('data edition check', () => {
  it('this build opens the data it stamps', () => {
    expect(opensDataEditionOf(DATA_EDITION)).to.equal(true);
    expect(opensDataEditionOf(FOREIGN_EDITION)).to.equal(false);
  });

  it('stamps an empty store with this edition', async () => {
    const store = new MemoryStore();
    expect(await enforceDataEdition(store, quiet)).to.equal(DATA_EDITION);
    expect(store.value).to.equal(DATA_EDITION);
  });

  it('refuses a published SECRET_KEY on an empty store, before anything is written, and on no other', async () => {
    const start = (store: MemoryStore, key: string) =>
      enforceDataEdition(store, quiet, () => refusePublishedKeyOnNewStore({ SECRET_KEY: key }));
    for (const key of ['my-secret', 'your_random_encryption_secret_key', 'changeme']) {
      const store = new MemoryStore();
      const refusal = await start(store, key).then(() => null, (e: unknown) => e);
      expect(refusal, key).to.be.instanceOf(SecretKeyRingError);
      expect((refusal as Error).message).to.contain('openssl rand -base64 32').and.not.contain(key);
      expect(store.writes).to.equal(0);
      // The copy from etcd marks itself done before this runs, also when there was nothing to copy.
      const marked = await start(new MemoryStore(null, ['/migrations/etcd_to_redis']), key).then(() => null, (e: unknown) => e);
      expect(marked, key).to.be.instanceOf(SecretKeyRingError);
      expect(await start(new MemoryStore(null, ['/migrations/etcd_to_redis', '/services/aiModels']), key)).to.equal(null);
      expect(await start(new MemoryStore(null, ['/services/aiModels']), key)).to.equal(null);
      expect(await start(new MemoryStore(DATA_EDITION), key)).to.equal(DATA_EDITION);
    }
    expect(await start(new MemoryStore(), 'short')).to.equal(DATA_EDITION);
  });

  it('leaves unstamped data that already holds settings unstamped, and starts on it', async () => {
    // Written before stamps existed, by this edition or another: claiming it could mislabel another edition's data.
    const store = new MemoryStore(null, ['/services/aiModels']);
    expect(await enforceDataEdition(store, quiet)).to.equal(null);
    expect(store.value).to.equal(null);
    expect(store.writes).to.equal(0);
  });

  it('starts on data this edition stamped, and writes nothing', async () => {
    const store = new MemoryStore(DATA_EDITION, ['/services/aiModels']);
    expect(await enforceDataEdition(store, quiet)).to.equal(DATA_EDITION);
    expect(store.writes).to.equal(0);
  });

  it('refuses data another edition stamped, and leaves its stamp', async () => {
    const store = new MemoryStore(FOREIGN_EDITION);
    const refusal = await refusalOf(store);
    expect(refusal).to.be.instanceOf(DataEditionRefused);
    expect((refusal as DataEditionRefused).stamped).to.equal(FOREIGN_EDITION);
    expect((refusal as Error).message)
      .to.contain(FOREIGN_EDITION)
      .and.contain(DATA_EDITION);
    expect(store.value).to.equal(FOREIGN_EDITION);
  });

  it('writes a stamp into its refusal only escaped and bounded, so it cannot forge log lines', async () => {
    const forged = `x\n2026-01-01 00:00:00,000 - Application - INFO - forged${'y'.repeat(500)}`;
    const message = ((await refusalOf(new MemoryStore(forged))) as Error)
      .message;
    expect(message.split('\n')).to.have.lengthOf(3);
    expect(message).to.contain('x\\n2026');
    expect(message).to.not.contain('y'.repeat(100));
  });

  it('checks the stamp a process starting beside it wrote first', async () => {
    const store = new MemoryStore(null, [], [FOREIGN_EDITION]);
    expect(await refusalOf(store)).to.be.instanceOf(DataEditionRefused);
  });

  it('checks a stamp written between its read and its listing, instead of starting unstamped', async () => {
    const store = new MemoryStore();
    const read = store.get.bind(store);
    store.get = async <T>(): Promise<T | null> => {
      const first = await read<T>();
      if (store.value === null) store.value = FOREIGN_EDITION;
      return first;
    };
    expect(await refusalOf(store)).to.be.instanceOf(DataEditionRefused);
    expect(store.writes).to.equal(0);
  });

  it('fails the start when the store cannot be read, instead of stamping it', async () => {
    const store = new MemoryStore();
    store.get = async () => {
      throw new Error('connection refused');
    };
    const failure = await refusalOf(store);
    expect(failure)
      .to.be.instanceOf(Error)
      .and.not.instanceOf(DataEditionRefused);
    expect(store.writes).to.equal(0);
  });

  it('fails the start when the store cannot be listed, instead of stamping it', async () => {
    const store = new MemoryStore();
    store.getAllKeys = async () => {
      throw new Error('connection refused');
    };
    const failure = await refusalOf(store);
    expect(failure)
      .to.be.instanceOf(Error)
      .and.not.instanceOf(DataEditionRefused);
    expect(store.writes).to.equal(0);
  });

  it('fails the start when the stamp cannot be written', async () => {
    const store = new MemoryStore();
    store.compareAndSet = async () => false;
    const failure = await refusalOf(store);
    expect(failure)
      .to.be.instanceOf(Error)
      .and.not.instanceOf(DataEditionRefused);
  });

  it('runs before the API reads its configuration from the store', () => {
    const app = fs.readFileSync(
      path.resolve(__dirname, '../../../src/app.ts'),
      'utf8',
    );
    const initialize = app.slice(app.indexOf('async initialize('));
    const check = initialize.indexOf('enforceDataEdition(');
    expect(check, 'initialize() calls enforceDataEdition').to.be.greaterThan(
      -1,
    );
    expect(check).to.be.lessThan(initialize.indexOf('loadAppConfig('));
  });
});
