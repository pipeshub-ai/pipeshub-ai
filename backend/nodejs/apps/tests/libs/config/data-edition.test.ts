import { expect } from 'chai';
import * as fs from 'fs';
import * as path from 'path';
import {
  DATA_EDITION_KEY,
  DataEditionRefused,
  EditionStampStore,
  enforceDataEdition,
} from '../../../src/libs/config/data-edition';
import { DATA_EDITION, opensDataEditionOf } from '../../../src/edition';

// No build calls its edition this, so every build refuses it.
const FOREIGN_EDITION = 'not-an-edition-of-this-product';

class MemoryStore implements EditionStampStore {
  writes = 0;
  constructor(
    public value: string | null = null,
    private readonly lostRaces: string[] = [],
  ) {}

  async get<T>(): Promise<T | null> {
    return this.value as T | null;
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

describe('data edition check', () => {
  it('this build opens the data it stamps', () => {
    expect(opensDataEditionOf(DATA_EDITION)).to.equal(true);
    expect(opensDataEditionOf(FOREIGN_EDITION)).to.equal(false);
  });

  it('stamps unstamped data with this edition', async () => {
    const store = new MemoryStore();
    expect(await enforceDataEdition(store, quiet)).to.equal(DATA_EDITION);
    expect(store.value).to.equal(DATA_EDITION);
  });

  it('starts on data this edition stamped, and writes nothing', async () => {
    const store = new MemoryStore(DATA_EDITION);
    expect(await enforceDataEdition(store, quiet)).to.equal(DATA_EDITION);
    expect(store.writes).to.equal(0);
  });

  it('refuses data another edition stamped, and leaves its stamp', async () => {
    const store = new MemoryStore(FOREIGN_EDITION);
    const refusal = await enforceDataEdition(store, quiet).catch(
      (e: unknown) => e,
    );
    expect(refusal).to.be.instanceOf(DataEditionRefused);
    expect((refusal as DataEditionRefused).stamped).to.equal(FOREIGN_EDITION);
    expect((refusal as Error).message)
      .to.contain(FOREIGN_EDITION)
      .and.contain(DATA_EDITION);
    expect(store.value).to.equal(FOREIGN_EDITION);
  });

  it('checks the stamp a process starting beside it wrote first', async () => {
    const store = new MemoryStore(null, [FOREIGN_EDITION]);
    const refusal = await enforceDataEdition(store, quiet).catch(
      (e: unknown) => e,
    );
    expect(refusal).to.be.instanceOf(DataEditionRefused);
  });

  it('fails the start when the store cannot be read, instead of stamping it', async () => {
    const store = new MemoryStore();
    store.get = async () => {
      throw new Error('connection refused');
    };
    const failure = await enforceDataEdition(store, quiet).catch(
      (e: unknown) => e,
    );
    expect(failure)
      .to.be.instanceOf(Error)
      .and.not.instanceOf(DataEditionRefused);
    expect(store.writes).to.equal(0);
  });

  it('fails the start when the stamp cannot be written', async () => {
    const store = new MemoryStore();
    store.compareAndSet = async () => false;
    const failure = await enforceDataEdition(store, quiet).catch(
      (e: unknown) => e,
    );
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

  it('keeps its key out of every org', () => {
    expect(DATA_EDITION_KEY.startsWith('/')).to.equal(true);
  });
});
