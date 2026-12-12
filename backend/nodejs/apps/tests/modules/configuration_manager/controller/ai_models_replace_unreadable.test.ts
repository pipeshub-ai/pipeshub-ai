import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as cmConfig from '../../../../src/modules/configuration_manager/config/config';
import { EncryptionService } from '../../../../src/libs/encryptor/encryptor';
import { SecretUnavailable } from '../../../../src/libs/errors/encryption.errors';
import { Logger } from '../../../../src/libs/services/logger.service';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { allowReplaceUnreadable } from '../../../../src/libs/secrets/replaceUnreadable';
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths';
import { addAIModelProvider } from '../../../../src/modules/configuration_manager/controller/cm_controller';
import { batchAddAIModels } from '../../../../src/modules/configuration_manager/controller/ai_models_batch.controller';

// AI models: an explicit replace of an unreadable `/services/aiModels` goes through the real add-model route
// handlers, the real recovery middleware and the real update primitive over a key-value double.
const SECRET = { algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) };
// Ciphertext written under another SECRET_KEY does not decrypt; what this key encrypts does.
const cipherDouble = {
  encrypt: (t: string) => `aa:bb:${Buffer.from(t).toString('hex')}`,
  decrypt: (t: string) => {
    const m = /^aa:bb:([0-9a-f]+)$/.exec(t);
    if (!m) throw new SecretUnavailable('tag_failure');
    return Buffer.from(m[1]!, 'hex').toString();
  },
};
const LOST = 'ab:cd:ef';
const KEY = configPaths.aiModels;
const appConfig = { aiBackend: 'http://ai:8000', cmBackend: 'http://cm:3001' } as never;

class Kv {
  values = new Map<string, string>();
  async get<T>(key: string): Promise<T | null> {
    return (this.values.get(key) ?? null) as T | null;
  }
  async set(key: string, value: unknown): Promise<void> {
    this.values.set(key, value as string);
  }
  async compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean> {
    if ((this.values.get(key) ?? null) !== expected) return false;
    this.values.set(key, next as unknown as string);
    return true;
  }
}

const lostKv = (): { kv: Kv; lost: string } => {
  const kv = new Kv();
  const lost = LOST;
  kv.values.set(KEY, lost);
  return { kv, lost };
};

const events = { start: sinon.stub().resolves(), publishEvent: sinon.stub().resolves(), stop: sinon.stub().resolves() } as never;
const res = () => {
  const r = {} as Record<
    'status' | 'json' | 'setHeader' | 'flushHeaders' | 'write' | 'end' | 'on',
    sinon.SinonStub
  >;
  r.status = sinon.stub().returns(r);
  r.json = sinon.stub().returns(r);
  r.setHeader = sinon.stub();
  r.flushHeaders = sinon.stub();
  r.write = sinon.stub();
  r.end = sinon.stub();
  r.on = sinon.stub();
  return r;
};
const addBody = (configuration: Record<string, unknown>, provider = 'openAI', modelType = 'llm') => ({
  replaceUnreadable: true,
  modelType,
  provider,
  configuration,
});

/** Runs the route's middleware (as the router does) and then the handler inside the grant's async context. */
const call = async (
  handler: (req: never, res: never, next: never) => Promise<unknown>,
  body: Record<string, unknown>,
  options: { admin?: boolean; user?: Record<string, unknown>; tokenPayload?: unknown } = {},
) => {
  const req = {
    body,
    headers: {},
    params: {},
    query: {},
    on: sinon.stub(),
    user: options.user ?? { userId: 'u1', orgId: 'o1' },
    tokenPayload: options.tokenPayload,
  };
  const response = res();
  const next = sinon.stub();
  const isAdmin = sinon.stub().resolves(options.admin ?? true);
  await new Promise<void>((resolve, reject) => {
    void allowReplaceUnreadable(isAdmin)(req as never, response as never, (() => {
      handler(req as never, response as never, next as never).then(() => resolve(), reject);
    }) as never);
  });
  return { req, response, next };
};

const stored = (kv: Kv) =>
  JSON.parse(cipherDouble.decrypt(kv.values.get(KEY)!)) as {
    llm: { configuration: Record<string, unknown> }[];
    embedding: unknown[];
  };

describe('AI models: explicit replace of an unreadable stored document', () => {
  let warn: sinon.SinonStub;
  beforeEach(() => {
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns(SECRET as never);
    sinon.stub(EncryptionService, 'getInstance').returns(cipherDouble as never);
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { healthy: true } } as never);
    warn = sinon.stub(Logger.prototype, 'warn');
  });
  afterEach(() => sinon.restore());

  const add = (kv: Kv) => addAIModelProvider(kv as never, events, appConfig);

  it('without the flag an add is refused (503) and the stored bytes are untouched', async () => {
    const { kv, lost } = lostKv();
    const { next } = await call(add(kv), { ...addBody({ model: 'gpt-4o', apiKey: 'sk-new' }), replaceUnreadable: undefined });
    expect(next.firstCall?.args[0]).to.be.instanceOf(SecretUnavailable);
    expect(kv.values.get(KEY)).to.equal(lost);
  });

  it('an admin full replace succeeds, is audited without the secret, and the flag is never stored', async () => {
    const { kv } = lostKv();
    const { response, next } = await call(add(kv), addBody({ model: 'gpt-4o', apiKey: 'sk-new' }));
    expect(next.called).to.equal(false);
    expect(response.status.calledWith(200)).to.equal(true);
    const doc = stored(kv);
    expect(doc.llm).to.have.length(1);
    expect(doc.llm[0]?.configuration.apiKey).to.equal('sk-new');
    expect(JSON.stringify(doc)).to.not.contain('replaceUnreadable');
    const audits = warn.getCalls().filter((c) => (c.args[1] as { audit?: boolean } | undefined)?.audit === true);
    expect(audits).to.have.length(1);
    expect(audits[0]!.args[1]).to.deep.include({ event: 'config.replace_unreadable', configKey: KEY, orgId: 'o1', userId: 'u1' });
    expect(JSON.stringify(warn.args)).to.not.contain('sk-new');
  });

  it('an embedding replace needs no readable document either', async () => {
    const { kv } = lostKv();
    const { response, next } = await call(add(kv), addBody({ model: 'text-embedding-3-small', apiKey: 'sk-new' }, 'openAI', 'embedding'));
    expect(next.called).to.equal(false);
    expect(response.status.calledWith(200)).to.equal(true);
    expect(stored(kv).embedding).to.have.length(1);
  });

  it('a partial replace is refused: no apiKey, an empty one, or a masked placeholder', async () => {
    for (const configuration of [{ model: 'gpt-4o' }, { model: 'gpt-4o', apiKey: '' }, { model: 'gpt-4o', apiKey: '*'.repeat(16) }]) {
      const { kv, lost } = lostKv();
      const { next } = await call(add(kv), addBody(configuration));
      expect(next.firstCall?.args[0], JSON.stringify(configuration)).to.be.instanceOf(SecretUnavailable);
      expect(kv.values.get(KEY)).to.equal(lost);
    }
  });

  it('a provider the recovery table does not know is refused', async () => {
    const { kv, lost } = lostKv();
    const { next } = await call(add(kv), addBody({ model: 'x', apiKey: 'sk-new' }, 'brandNewProvider'));
    expect(next.firstCall?.args[0]).to.be.instanceOf(SecretUnavailable);
    expect(kv.values.get(KEY)).to.equal(lost);
  });

  it('a provider with no secret (a local one) needs none', async () => {
    const { kv } = lostKv();
    const { next, response } = await call(add(kv), addBody({ model: 'llama3', endpoint: 'http://localhost:11434' }, 'ollama'));
    expect(next.called).to.equal(false);
    expect(response.status.calledWith(200)).to.equal(true);
  });

  for (const [name, options] of [
    ['a PAT or OAuth token', { user: { userId: 'u1', orgId: 'o1', isOAuth: true } }],
    ['a service token', { tokenPayload: { scoped: true } }],
    ['a non-admin user', { admin: false }],
    ['a caller without ids', { user: {} }],
  ] as const) {
    it(`${name} is refused and changes nothing`, async () => {
      const { kv, lost } = lostKv();
      const { next } = await call(add(kv), addBody({ model: 'gpt-4o', apiKey: 'sk-new' }), options);
      expect(next.firstCall?.args[0]).to.be.instanceOf(SecretUnavailable);
      expect(kv.values.get(KEY)).to.equal(lost);
    });
  }

  describe('batch add', () => {
    const batchBody = (configuration: Record<string, unknown>) => ({
      replaceUnreadable: true,
      modelType: 'llm',
      provider: 'openAI',
      configuration,
      models: [{ model: 'gpt-4o' }],
      defaultModel: 'gpt-4o',
    });

    it('an admin full replace succeeds', async () => {
      const { kv } = lostKv();
      const { next } = await call(batchAddAIModels(kv as never, events, appConfig), batchBody({ apiKey: 'sk-new' }));
      expect(next.called).to.equal(false);
      expect(stored(kv).llm.map((m) => m.configuration.model)).to.deep.equal(['gpt-4o']);
    });

    it('an embedding batch replace needs no readable document either', async () => {
      const { kv } = lostKv();
      const body = { ...batchBody({ apiKey: 'sk-new' }), modelType: 'embedding', models: [{ model: 'text-embedding-3-small' }] };
      const { next } = await call(batchAddAIModels(kv as never, events, appConfig), body);
      expect(next.called).to.equal(false);
      expect(stored(kv).embedding).to.have.length(1);
    });

    it('a partial replace stores nothing', async () => {
      const { kv, lost } = lostKv();
      await call(batchAddAIModels(kv as never, events, appConfig), batchBody({}));
      expect(kv.values.get(KEY)).to.equal(lost);
    });
  });
});
