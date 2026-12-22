import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import crypto from 'crypto';
import {
  createArangoDbConfig,
  createKafkaConfig,
  createMongoDbConfig,
  createQdrantConfig,
  createRedisConfig,
  createSmtpConfig,
  deleteWebSearchProvider,
  getEffectivePlatformFeatureFlags,
  getPlatformSettings,
  setCustomSystemPrompt,
  setPlatformSettings,
  updateWebSearchSettings,
} from '../../../../src/modules/configuration_manager/controller/cm_controller';
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths';
import { SecretUnavailable } from '../../../../src/libs/errors/encryption.errors';
import type { NextFunction, Response } from 'express';
import nock from 'nock';
import { Logger } from '../../../../src/libs/services/logger.service';
import { configCipher } from '../../../../src/libs/secrets/configCipher';
import { runWithReplaceGrant, type ReplaceUnreadableGrant } from '../../../../src/libs/secrets/replaceUnreadable';
import * as smtpTransportModule from '../../../../src/modules/mail/utils/smtp-transport';
import * as generateAuthTokenModule from '../../../../src/modules/auth/utils/generateAuthToken';
import type { AuthenticatedUserRequest } from '../../../../src/libs/middlewares/types';
import type { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service';
import type { AppConfig } from '../../../../src/modules/tokens_manager/config/config';
import { inRequestOrg } from '../../../helpers/request-org-context';
import { testControlPlane } from '../../control-plane/support/in-memory';

/**
 * A secret that is stored and cannot be decrypted (the server's SECRET_KEY is not the one it was written with) is an
 * error on every Node write route: 503 CONFIG_UNREADABLE, nothing written, the stored bytes unchanged. The same
 * stored value must not be answered as "absent" and then saved over.
 */
class MemoryKv {
  values = new Map<string, string>();
  writes: string[] = [];
  async get<T>(key: string): Promise<T | null> {
    return (this.values.get(key) ?? null) as T | null;
  }
  // Implements KeyValueStore.set<T>, whose T is the interface's own.
  // eslint-disable-next-line @typescript-eslint/no-unnecessary-type-parameters
  async set<T>(key: string, value: T): Promise<void> {
    this.writes.push(key);
    this.values.set(key, value as unknown as string);
  }
  async compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean> {
    if ((this.values.get(key) ?? null) !== expected) return false;
    this.writes.push(key);
    this.values.set(key, next as unknown as string);
    return true;
  }
}

// Same iv:ciphertext:tag format, sealed with a key this server does not hold.
const sealedWithAnotherKey = (value: unknown): string => {
  const iv = crypto.randomBytes(12);
  const cipher = crypto.createCipheriv('aes-256-gcm', crypto.randomBytes(32), iv);
  const data = Buffer.concat([cipher.update(JSON.stringify(value), 'utf8'), cipher.final()]);
  return `${iv.toString('hex')}:${data.toString('hex')}:${cipher.getAuthTag().toString('hex')}`;
};

type Handler = (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => Promise<void>;

const run = async (handler: Handler, req: Record<string, unknown> = {}) => {
  const res: any = { statusCode: 200 };
  res.status = sinon.stub().callsFake((c: number) => ((res.statusCode = c), res));
  res.json = sinon.stub().returns(res);
  res.end = sinon.stub().returns(res);
  res.getHeader = sinon.stub().returns(undefined);
  const next = sinon.stub();
  await handler(
    { body: {}, params: {}, headers: {}, user: { orgId: 'o1', userId: 'u1' }, ...req } as unknown as AuthenticatedUserRequest,
    res as Response,
    next,
  );
  return { res, error: next.firstCall?.args[0] as Error | undefined };
};

describe('Node write routes: a stored secret that cannot be decrypted', () => {
  let kv: MemoryKv;
  let saved: string | undefined;
  const store = () => kv as unknown as KeyValueStoreService;
  const appConfig = { aiBackend: 'http://ai.test' } as unknown as AppConfig;

  beforeEach(() => {
    saved = process.env.SECRET_KEY;
    process.env.SECRET_KEY = 'a-key-the-stored-data-was-not-written-with';
    kv = new MemoryKv();
  });
  afterEach(() => {
    if (saved === undefined) delete process.env.SECRET_KEY;
    else process.env.SECRET_KEY = saved;
    sinon.restore();
  });

  const cases: Array<[string, string, () => Handler, Record<string, unknown>]> = [
    ['createRedisConfig', configPaths.keyValueStore.redis, () => createRedisConfig(store()), { body: { host: 'h', port: 1 } }],
    ['createMongoDbConfig', configPaths.db.mongodb, () => createMongoDbConfig(store()), { body: { uri: 'mongodb://x' } }],
    ['createKafkaConfig', configPaths.broker.kafka, () => createKafkaConfig(store()), { body: { brokers: ['b:1'] } }],
    ['createQdrantConfig', configPaths.db.qdrant, () => createQdrantConfig(store()), { body: { port: 1, apiKey: 'k', host: 'h', grpcPort: 2 } }],
    ['createArangoDbConfig', configPaths.db.arangodb, () => createArangoDbConfig(store()), { body: { url: 'http://a', username: 'u', password: 'p' } }],
    ['setPlatformSettings', configPaths.platform.settings, () => inRequestOrg(setPlatformSettings(store(), testControlPlane())), { body: { fileUploadMaxSizeBytes: 1, featureFlags: {} } }],
    [
      'setCustomSystemPrompt',
      configPaths.systemPrompts,
      () => setCustomSystemPrompt(store()),
      { body: { customSystemPrompt: 'a', customSystemPromptWebSearch: 'b' } },
    ],
    ['updateWebSearchSettings', configPaths.webSearch, () => updateWebSearchSettings(store()), { body: { includeImages: true } }],
    [
      'deleteWebSearchProvider',
      configPaths.webSearch,
      () => deleteWebSearchProvider(store(), appConfig),
      { params: { providerKey: 'k' } },
    ],
    [
      'createSmtpConfig',
      configPaths.smtp,
      () => createSmtpConfig(store(), 'http://comm.test', 'jwt'),
      { body: { host: 'smtp.example.com', port: 587, fromEmail: 'a@b.c' } },
    ],
  ];

  for (const [name, key, make, req] of cases) {
    it(`${name}: 503 CONFIG_UNREADABLE, nothing written, stored bytes unchanged`, async () => {
      const sealed = sealedWithAnotherKey({ some: 'secret' });
      kv.values.set(key, sealed);

      const { res, error } = await run(make(), req);

      expect(error, 'the error handler gets a SecretUnavailable').to.be.instanceOf(SecretUnavailable);
      expect(error).to.have.property('statusCode', 503);
      expect(error).to.have.property('code', 'CONFIG_UNREADABLE');
      expect(res.statusCode).to.equal(200); // no success status was set
      expect(kv.writes).to.deep.equal([]);
      expect(kv.values.get(key)).to.equal(sealed);
    });

    it(`${name}: plaintext JSON under the key is unreadable too (it is never accepted as a value)`, async () => {
      kv.values.set(key, JSON.stringify({ providers: [], plain: true }));

      const { error } = await run(make(), req);

      expect(error).to.be.instanceOf(SecretUnavailable);
      expect(kv.writes).to.deep.equal([]);
    });
  }
});

describe('Node read routes: a stored secret that cannot be decrypted', () => {
  let saved: string | undefined;
  beforeEach(() => {
    saved = process.env.SECRET_KEY;
    process.env.SECRET_KEY = 'a-key-the-stored-data-was-not-written-with';
  });
  afterEach(() => {
    if (saved === undefined) delete process.env.SECRET_KEY;
    else process.env.SECRET_KEY = saved;
    sinon.restore();
  });

  // Answering the defaults would turn back on a feature the admin turned off.
  for (const [name, make] of [
    ['getPlatformSettings', getPlatformSettings],
    ['getEffectivePlatformFeatureFlags', getEffectivePlatformFeatureFlags],
  ] as const) {
    it(`${name}: 503 CONFIG_UNREADABLE, never the default settings`, async () => {
      const kv = new MemoryKv();
      kv.values.set(configPaths.platform.settings, sealedWithAnotherKey({ featureFlags: { ENABLE_MCP: true } }));

      const { res, error } = await run(make(kv as unknown as KeyValueStoreService) as Handler);

      expect(error).to.be.instanceOf(SecretUnavailable);
      expect(error).to.have.property('statusCode', 503);
      expect(res.json.called).to.equal(false);
    });
  }
});

describe('createSmtpConfig: the explicit replacement of unreadable SMTP settings', () => {
  let kv: MemoryKv;
  let saved: string | undefined;
  let warn: sinon.SinonSpy;
  const store = () => kv as unknown as KeyValueStoreService;
  const FRESH = { host: 'smtp.new.example', port: 587, fromEmail: 'new@example.com', username: 'u', password: 'fresh-pw' };
  const GRANT: ReplaceUnreadableGrant = { orgId: 'o1', userId: 'u1', reason: 'explicit replace of an unreadable stored value' };
  const save = (body: Record<string, unknown>) =>
    run(createSmtpConfig(store(), 'http://comm.test', 'jwt'), { body });

  beforeEach(() => {
    saved = process.env.SECRET_KEY;
    process.env.SECRET_KEY = 'a-key-the-stored-data-was-not-written-with';
    kv = new MemoryKv();
    kv.values.set(configPaths.smtp, sealedWithAnotherKey({ host: 'old', fromEmail: 'old@x.y', password: 'old-pw' }));
    sinon.stub(smtpTransportModule, 'smtpSettingsProblem').resolves(null);
    sinon.stub(generateAuthTokenModule, 'generateFetchConfigAuthToken').resolves('token');
    nock('http://comm.test').post('/api/v1/mail/updateSmtpConfig').reply(200, {});
    warn = sinon.spy(Logger.prototype, 'warn');
  });
  afterEach(() => {
    if (saved === undefined) delete process.env.SECRET_KEY;
    else process.env.SECRET_KEY = saved;
    nock.cleanAll();
    sinon.restore();
  });

  it('without the grant: 503, nothing written', async () => {
    const before = kv.values.get(configPaths.smtp);
    const { error } = await save(FRESH);
    expect(error).to.be.instanceOf(SecretUnavailable);
    expect(kv.values.get(configPaths.smtp)).to.equal(before);
  });

  it('an admin session with the grant replaces them with the full new form, once, and it is audited', async () => {
    const { res, error } = await runWithReplaceGrant(GRANT, () => save(FRESH));
    expect(error).to.equal(undefined);
    expect(res.statusCode).to.equal(200);
    expect(JSON.parse(configCipher().decrypt(kv.values.get(configPaths.smtp)!))).to.deep.equal(FRESH);
    const audits = warn.getCalls().filter((c) => (c.args[1] as { audit?: boolean } | undefined)?.audit === true);
    expect(audits.map((c) => (c.args[1] as { configKey: string }).configKey)).to.deep.equal([configPaths.smtp]);
    expect(JSON.stringify(warn.args)).to.not.contain('fresh-pw');
  });

  it('a masked placeholder is never accepted as a replacement', async () => {
    const before = kv.values.get(configPaths.smtp);
    const { error } = await runWithReplaceGrant(GRANT, () => save({ ...FRESH, password: '*'.repeat(16) }));
    expect(error).to.be.instanceOf(SecretUnavailable);
    expect(kv.values.get(configPaths.smtp)).to.equal(before);
  });
});

describe('setPlatformSettings: the explicit replacement of unreadable platform settings', () => {
  let kv: MemoryKv;
  let saved: string | undefined;
  const store = () => kv as unknown as KeyValueStoreService;
  const FORM = { fileUploadMaxSizeBytes: 31457280, featureFlags: { ENABLE_MCP: false } };
  const GRANT: ReplaceUnreadableGrant = { orgId: 'o1', userId: 'u1', reason: 'explicit replace of an unreadable stored value' };
  const save = () => run(inRequestOrg(setPlatformSettings(store(), testControlPlane())), { body: { ...FORM } });

  beforeEach(() => {
    saved = process.env.SECRET_KEY;
    process.env.SECRET_KEY = 'a-key-the-stored-data-was-not-written-with';
    kv = new MemoryKv();
    kv.values.set(configPaths.platform.settings, sealedWithAnotherKey({ featureFlags: { ENABLE_MCP: true } }));
  });
  afterEach(() => {
    if (saved === undefined) delete process.env.SECRET_KEY;
    else process.env.SECRET_KEY = saved;
    sinon.restore();
  });

  it('without the grant: 503, nothing written', async () => {
    const before = kv.values.get(configPaths.platform.settings);
    const { error } = await save();
    expect(error).to.be.instanceOf(SecretUnavailable);
    expect(kv.values.get(configPaths.platform.settings)).to.equal(before);
  });

  it('an admin session with the grant replaces them with the form, which holds no secret', async () => {
    const { res, error } = await runWithReplaceGrant(GRANT, () => save());
    expect(error).to.equal(undefined);
    expect(res.statusCode).to.equal(200);
    const stored = JSON.parse(configCipher().decrypt(kv.values.get(configPaths.platform.settings)!));
    expect(stored).to.include({ fileUploadMaxSizeBytes: FORM.fileUploadMaxSizeBytes });
    expect(stored.featureFlags).to.deep.equal(FORM.featureFlags);
  });
});
