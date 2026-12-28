// The flag as the settings store holds it: read by the real function, and kept when an admin saves something else.
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as encryptorModule from '../../../src/libs/encryptor/encryptor';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import * as cmConfig from '../../../src/modules/configuration_manager/config/config';
import { savePlatformSettings } from '../../../src/modules/configuration_manager/utils/util';
import {
  customSourcesOffered,
  isCustomSourcesEnabled,
} from '../../../src/modules/custom_source/feature';
import { onGraphStore } from '../../helpers/graph-store';

class Store {
  value: string | null = null;
  isConnected = (): boolean => true;
  get = async (): Promise<string | null> => this.value;
  compareAndSet = async (_key: string, expected: string | null, next: string): Promise<boolean> => {
    if (this.value !== expected) return false;
    this.value = next;
    return true;
  };
}

describe('the custom sources flag', () => {
  onGraphStore('neo4j');
  let store: Store;
  const save = (changes: Parameters<typeof savePlatformSettings>[1]) =>
    savePlatformSettings(store as never, changes);

  beforeEach(() => {
    store = new Store();
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({} as never);
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (value: string) => `encrypted:${value}`,
      decrypt: (value: string) => value.replace('encrypted:', ''),
    } as never);
    sinon.stub(KeyValueStoreService, 'getInstance').returns(store as never);
  });
  afterEach(() => sinon.restore());

  it('is off until it is turned on', async () => {
    expect(await isCustomSourcesEnabled()).to.equal(false);
    await save({ responseLanguage: 'Hindi' });
    expect(await isCustomSourcesEnabled()).to.equal(false);
  });

  it('cannot be read as off where the store gives no answer: the call is to be sent again', async () => {
    store.get = async () => {
      throw new Error('Command timed out');
    };
    const error = await isCustomSourcesEnabled().then(
      () => undefined,
      (e: unknown) => e as { statusCode?: number; metadata?: Record<string, unknown> },
    );
    expect(error?.statusCode).to.equal(503);
    expect(error?.metadata).to.include({ reasonCode: 'server_busy', retryAfter: '1' });
  });

  it('reads a stored choice', async () => {
    store.value = `encrypted:${JSON.stringify({ featureFlags: { ENABLE_CUSTOM_SOURCES: true } })}`;
    expect(await isCustomSourcesEnabled()).to.equal(true);
  });

  it('keeps it when another setting is saved', async () => {
    await save({ featureFlags: { ENABLE_CUSTOM_SOURCES: true } });
    await save({ responseLanguage: 'Hindi' });
    await save({ featureFlags: { ENABLE_MCP: false } });
    expect(await isCustomSourcesEnabled()).to.equal(true);
  });

  const OFF = [undefined, '', 'arangodb', 'ArangoDB', 'arango', 'mongodb', 'neo4j2', 'neo4j '];
  it('counts as off on a graph store custom sources are not offered on, whatever is stored', async () => {
    await save({ featureFlags: { ENABLE_CUSTOM_SOURCES: true } });
    for (const name of OFF) {
      if (name === undefined) delete process.env.DATA_STORE;
      else process.env.DATA_STORE = name;
      expect(await isCustomSourcesEnabled(), String(name)).to.equal(false);
    }
    for (const name of ['neo4j', 'NEO4J', 'postgres']) {
      process.env.DATA_STORE = name;
      expect(await isCustomSourcesEnabled(), name).to.equal(true);
    }
  });

  it('no other variable offers them', () => {
    const others = Object.fromEntries(
      ['ENABLE_CUSTOM_SOURCES', 'CUSTOM_SOURCES_ENABLED', 'DOC_STORE', 'VECTOR_DB_TYPE', 'KV_STORE_TYPE', 'NODE_ENV'].map(
        (name) => [name, name.endsWith('STORE') ? 'postgres' : 'true'],
      ),
    );
    expect(customSourcesOffered({ ...others, KV_STORE_TYPE: 'redis', DATA_STORE: 'arangodb' })).to.equal(false);
    expect(customSourcesOffered({ ...others, KV_STORE_TYPE: 'redis' })).to.equal(false);
  });
});
