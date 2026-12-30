import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import crypto from 'crypto';
import {
  createSlackBotConfig,
  deleteSlackBotConfig,
  getSlackBotConfigs,
  updateSlackBotConfig,
  SLACK_BOT_SETTINGS_CHANGED,
  addWebSearchProvider,
  deleteAIModelProvider,
  deleteWebSearchProvider,
  getWebSearchProviders,
  updateDefaultWebSearchProvider,
  updateWebSearchProvider,
  updateWebSearchSettings,
} from '../../../../src/modules/configuration_manager/controller/cm_controller';
import { loadConfigurationManagerConfig } from '../../../../src/modules/configuration_manager/config/config';
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths';
import { EncryptionService } from '../../../../src/libs/encryptor/encryptor';
import { CONFIG_SECRET_PLACEHOLDER } from '../../../../src/modules/configuration_manager/utils/maskConfigSecrets';
import { ConflictError } from '../../../../src/libs/errors/http.errors';
import { Logger } from '../../../../src/libs/services/logger.service';
import { ConfigConflict, SecretUnavailable } from '../../../../src/libs/errors/encryption.errors';
import * as userAdminService from '../../../../src/modules/user_management/services/user-admin.service';
import type { NextFunction, Response } from 'express';
import type { AuthenticatedUserRequest } from '../../../../src/libs/middlewares/types';
import type { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service';
import { registerAppUpstreams, type AppConfig } from '../../../../src/modules/tokens_manager/config/config';
import { registerUpstreams } from '../../../../src/libs/http/upstream-call';

// Drives the real configuration-manager handlers against an in-memory key-value
// store, with real encryption. Only the store and the AI service's HTTP health
// check are faked.

class MemoryKvStore {
  values = new Map<string, string>();
  writes: string[] = [];
  casConflictsLeft = 0;

  async get<T>(key: string): Promise<T | null> {
    return (this.values.get(key) ?? null) as T | null;
  }

  async set<T>(key: string, value: T): Promise<void> {
    this.writes.push(key);
    this.values.set(key, value as unknown as string);
  }

  async compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean> {
    if (this.casConflictsLeft > 0) {
      this.casConflictsLeft--;
      return false;
    }
    if ((this.values.get(key) ?? null) !== expected) {
      return false;
    }
    this.writes.push(key);
    this.values.set(key, next as unknown as string);
    return true;
  }
}

interface StoredProvider {
  provider: string;
  providerKey?: string;
  configuration: Record<string, unknown>;
  isDefault?: boolean;
}

interface SlackBotEntry {
  id: string;
  name?: string;
  agentId?: string | null;
  botToken?: string;
}

// The response fields these handlers send, as far as the tests read them.
interface ResponseBody {
  message?: string;
  config?: SlackBotEntry;
  configs?: SlackBotEntry[];
  details?: Record<string, unknown>;
  settings?: Record<string, unknown>;
  providers?: StoredProvider[];
  warning?: string;
  configured?: boolean;
}

interface FakeRes {
  statusCode: number;
  body: ResponseBody | undefined;
  status: sinon.SinonStub;
  json: sinon.SinonStub;
  end: sinon.SinonStub;
}

type Handler = (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => Promise<void>;

function makeRes(): FakeRes {
  const res: FakeRes = {
    statusCode: 200,
    body: undefined,
    status: sinon.stub(),
    json: sinon.stub(),
    end: sinon.stub(),
  };
  res.status.callsFake((code: number) => {
    res.statusCode = code;
    return res;
  });
  res.json.callsFake((body: ResponseBody) => {
    res.body = body;
    return res;
  });
  res.end.returns(res);
  return res;
}

async function run(handler: Handler, req: Record<string, unknown> = {}) {
  const res = makeRes();
  const next = sinon.stub();
  await handler(
    { body: {}, params: {}, headers: {}, ...req } as unknown as AuthenticatedUserRequest,
    res as unknown as Response,
    next,
  );
  // Tests that expect success check `error` is undefined before reading it.
  return { res, error: next.firstCall?.args[0] as Error };
}

describe('Configuration manager stored settings', () => {
  let kv: MemoryKvStore;
  let savedSecretKey: string | undefined;
  let savedHideSecrets: string | undefined;

  const encryptor = () => {
    const cfg = loadConfigurationManagerConfig();
    return EncryptionService.getInstance(cfg.algorithm, cfg.secretKey);
  };
  const seal = (value: unknown) => encryptor().encrypt(JSON.stringify(value));
  const open = <T>(key: string): T =>
    JSON.parse(encryptor().decrypt(kv.values.get(key)!)) as T;
  const store = () => kv as unknown as KeyValueStoreService;
  const openSlackBots = () => open<{ configs: SlackBotEntry[] }>(configPaths.slackBot).configs;

  // Same iv:ciphertext:tag format, sealed with a key the server does not hold,
  // which is what the store looks like after SECRET_KEY changes.
  function sealWithAnotherKey(value: unknown): string {
    const key = crypto.randomBytes(32);
    const iv = crypto.randomBytes(12);
    const cipher = crypto.createCipheriv('aes-256-gcm', key, iv);
    const data = Buffer.concat([cipher.update(JSON.stringify(value), 'utf8'), cipher.final()]);
    return `${iv.toString('hex')}:${data.toString('hex')}:${cipher.getAuthTag().toString('hex')}`;
  }

  before(() => {
    savedSecretKey = process.env.SECRET_KEY;
    process.env.SECRET_KEY = process.env.SECRET_KEY || '338896dde981af9dae069c81dde0426cf88acb548dabf34c3c113306ad3b8f9f';
  });

  after(() => {
    if (savedSecretKey === undefined) delete process.env.SECRET_KEY;
    else process.env.SECRET_KEY = savedSecretKey;
  });

  beforeEach(() => {
    kv = new MemoryKvStore();
    savedHideSecrets = process.env.HIDE_SECRET_CONFIG;
  });

  afterEach(() => {
    sinon.restore();
    if (savedHideSecrets === undefined) delete process.env.HIDE_SECRET_CONFIG;
    else process.env.HIDE_SECRET_CONFIG = savedHideSecrets;
  });

  describe('Slack bot settings', () => {
    const existingBot = {
      id: 'bot-1',
      name: 'Support bot',
      botToken: 'xoxb-existing',
      signingSecret: 'signing-existing',
      agentId: 'agent-1',
      createdAt: '2026-01-01T00:00:00.000Z',
      updatedAt: '2026-01-01T00:00:00.000Z',
    };

    describe('when the stored settings cannot be read', () => {
      beforeEach(() => {
        kv.values.set(configPaths.slackBot, sealWithAnotherKey({ configs: [existingBot] }));
      });

      it('refuses to add a bot instead of replacing every stored bot with the new one', async () => {
        const before = kv.values.get(configPaths.slackBot);

        const { res, error } = await run(createSlackBotConfig(store()), {
          body: { name: 'New bot', botToken: 'xoxb-new', signingSecret: 'sig-new' },
        });

        // 503 CONFIG_UNREADABLE: the stored bots are there and cannot be read, so nothing is saved over them.
        expect(error).to.be.instanceOf(SecretUnavailable);
        expect(error).to.have.property('statusCode', 503);
        expect(error).to.have.property('code', 'CONFIG_UNREADABLE');
        expect(res.body).to.be.undefined;
        expect(kv.values.get(configPaths.slackBot)).to.equal(before);
        expect(kv.writes).to.deep.equal([]);
      });

      it('answers a read with an error, not an empty list of bots', async () => {
        const { res, error } = await run(getSlackBotConfigs(store()));

        expect(error).to.be.instanceOf(SecretUnavailable);
        expect(res.body).to.be.undefined;
      });

      it('refuses updates and deletes too, and leaves the stored value alone', async () => {
        const update = await run(updateSlackBotConfig(store()), {
          params: { configId: 'bot-1' },
          body: { name: 'Renamed', botToken: 'x', signingSecret: 'y' },
        });
        const remove = await run(deleteSlackBotConfig(store()), { params: { configId: 'bot-1' } });

        expect(update.error).to.be.instanceOf(SecretUnavailable);
        expect(remove.error).to.be.instanceOf(SecretUnavailable);
        expect(kv.writes).to.deep.equal([]);
      });
    });

    it('treats a store that was never written as having no bots', async () => {
      const { res, error } = await run(getSlackBotConfigs(store()));

      expect(error).to.be.undefined;
      expect(res.body?.configs).to.deep.equal([]);
    });

    it('keeps the existing bots when a new one is added', async () => {
      kv.values.set(configPaths.slackBot, seal({ configs: [existingBot] }));

      const { res, error } = await run(createSlackBotConfig(store()), {
        body: { name: 'New bot', botToken: 'xoxb-new', signingSecret: 'sig-new', agentId: ' agent-2 ' },
      });

      expect(error).to.be.undefined;
      expect(res.body?.config).to.include({ name: 'New bot', agentId: 'agent-2' });
      const stored = openSlackBots();
      expect(stored.map((c) => c.id)).to.deep.equal(['bot-1', res.body?.config?.id]);
    });

    it('refuses to link one agent to two bots', async () => {
      kv.values.set(configPaths.slackBot, seal({ configs: [existingBot] }));

      const { error } = await run(createSlackBotConfig(store()), {
        body: { name: 'Clone', botToken: 'x', signingSecret: 'y', agentId: 'agent-1' },
      });

      expect(error).to.be.instanceOf(ConflictError);
      expect(error.message).to.match(/already linked/);
      expect(kv.writes).to.deep.equal([]);
    });

    it('refuses to move a bot onto an agent another bot is linked to', async () => {
      const other = { ...existingBot, id: 'bot-2', agentId: 'agent-2', botToken: 'xoxb-2', signingSecret: 'sig-2' };
      kv.values.set(configPaths.slackBot, seal({ configs: [existingBot, other] }));

      const { error } = await run(updateSlackBotConfig(store()), {
        params: { configId: 'bot-2' },
        body: { name: 'Sales bot', botToken: 'xoxb-2', signingSecret: 'sig-2', agentId: 'agent-1' },
      });

      expect(error).to.be.instanceOf(ConflictError);
      expect(error.message).to.match(/already linked/);
      expect(kv.writes).to.deep.equal([]);
    });

    it('retries after a concurrent write and gives up with a plain message after five tries', async () => {
      kv.values.set(configPaths.slackBot, seal({ configs: [] }));
      kv.casConflictsLeft = 5;
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout'] });

      const pending = run(createSlackBotConfig(store()), {
        body: { name: 'New bot', botToken: 'x', signingSecret: 'y' },
      });
      await clock.runAllAsync();
      const { error } = await pending;

      // 409 after the bounded retries, naming what to do; nothing was written.
      expect(error).to.be.instanceOf(ConflictError);
      expect(error).to.have.property('statusCode', 409);
      expect(error.message).to.equal(SLACK_BOT_SETTINGS_CHANGED);
      expect(kv.writes).to.deep.equal([]);
    });

    it('updates one bot and leaves the others untouched', async () => {
      const other = { ...existingBot, id: 'bot-2', agentId: 'agent-2', name: 'Sales bot' };
      kv.values.set(configPaths.slackBot, seal({ configs: [existingBot, other] }));

      const { error } = await run(updateSlackBotConfig(store()), {
        params: { configId: 'bot-1' },
        body: { name: 'Support bot v2', botToken: 'xoxb-rotated', signingSecret: 'sig-rotated' },
      });

      expect(error).to.be.undefined;
      const stored = openSlackBots();
      expect(stored[0]).to.include({ id: 'bot-1', name: 'Support bot v2', botToken: 'xoxb-rotated' });
      expect(stored[1]).to.deep.equal(other);
    });
  });

  describe('web search providers', () => {
    const aiBackend = 'http://ai.test';
    const appConfig = { aiBackend } as unknown as AppConfig;
    beforeEach(() => registerAppUpstreams(appConfig));
    afterEach(() => registerUpstreams({}));
    let fetchStub: sinon.SinonStub;
    let healthChecks: Array<{ provider: string; configuration: Record<string, unknown> }>;
    let healthAnswer: { status: number; body: unknown };
    let agentsUsing: unknown[] | Error;

    const serper = {
      provider: 'serper',
      providerKey: 'key-serper',
      configuration: { apiKey: 'serper-real-key' },
      isDefault: true,
    };
    const tavily = {
      provider: 'tavily',
      providerKey: 'key-tavily',
      configuration: { apiKey: 'tavily-real-key' },
      isDefault: false,
    };

    beforeEach(() => {
      healthChecks = [];
      healthAnswer = { status: 200, body: { status: 'healthy' } };
      agentsUsing = [];
      fetchStub = sinon.stub(globalThis, 'fetch').callsFake((async (url: string, init: RequestInit) => {
        if (url === `${aiBackend}/api/v1/web-search-health-check`) {
          healthChecks.push(JSON.parse(String(init.body)) as (typeof healthChecks)[number]);
          return new Response(JSON.stringify(healthAnswer.body), { status: healthAnswer.status });
        }
        if (url.startsWith(`${aiBackend}/api/v1/agent/web-search-usage/`)) {
          if (agentsUsing instanceof Error) throw agentsUsing;
          return new Response(JSON.stringify({ success: true, agents: agentsUsing }), { status: 200 });
        }
        throw new Error(`unexpected fetch ${url}`);
      }) as unknown as typeof fetch);
    });

    function stored() {
      return open<{ providers: StoredProvider[]; settings?: Record<string, unknown> }>(
        configPaths.webSearch,
      );
    }

    it('refuses to save a provider whose key fails the health check', async () => {
      healthAnswer = { status: 400, body: { error: 'Invalid API key' } };

      const { res } = await run(addWebSearchProvider(store(), appConfig), {
        body: { provider: 'serper', configuration: { apiKey: 'bad' } },
      });

      expect(res.statusCode).to.equal(400);
      expect(res.body?.message).to.equal('Invalid API key');
      expect(kv.values.has(configPaths.webSearch)).to.be.false;
    });

    it('asks for both provider and configuration before calling anything', async () => {
      const { res } = await run(addWebSearchProvider(store(), appConfig), {
        body: { provider: 'serper' },
      });

      expect(res.statusCode).to.equal(400);
      expect(fetchStub.called).to.be.false;
    });

    it('makes the first provider the default, stores it encrypted, and moves the default on request', async () => {
      const first = await run(addWebSearchProvider(store(), appConfig), {
        body: { provider: 'serper', configuration: { apiKey: 'serper-real-key' } },
      });
      const second = await run(addWebSearchProvider(store(), appConfig), {
        body: { provider: 'tavily', configuration: { apiKey: 'tavily-real-key' }, isDefault: true },
      });

      expect(first.res.body?.details?.isDefault).to.be.true;
      expect(second.res.body?.details?.isDefault).to.be.true;
      expect(kv.values.get(configPaths.webSearch)).to.not.include('serper-real-key');
      const providers = stored().providers;
      expect(providers.map((p) => [p.provider, p.isDefault])).to.deep.equal([
        ['serper', false],
        ['tavily', true],
      ]);
    });

    it('never makes a provider that only reads pages the default', async () => {
      const reader = await run(addWebSearchProvider(store(), appConfig), {
        body: { provider: 'crawl4ai', configuration: { baseUrl: 'http://crawl4ai:11235' } },
      });
      const searcher = await run(addWebSearchProvider(store(), appConfig), {
        body: { provider: 'searxng', configuration: { baseUrl: 'http://searxng:8080' } },
      });

      expect(reader.res.body?.details?.isDefault).to.be.false;
      expect(searcher.res.body?.details?.isDefault).to.be.true;
      expect(stored().providers.map((p) => [p.provider, p.isDefault])).to.deep.equal([
        ['crawl4ai', false],
        ['searxng', true],
      ]);
    });

    it('refuses to set a provider that only reads pages as the default', async () => {
      const reader = { provider: 'crawl4ai', providerKey: 'key-crawl', configuration: { baseUrl: 'http://c:1' }, isDefault: false };
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, reader] }));

      const { res } = await run(updateDefaultWebSearchProvider(store(), appConfig), { params: { providerKey: 'key-crawl' } });

      expect(res.statusCode).to.equal(400);
      expect(healthChecks).to.have.length(0);
      expect(stored().providers.map((p) => p.isDefault)).to.deep.equal([serper.isDefault, false]);
    });

    it('keeps the stored key when the form sends the masked placeholder back', async () => {
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, tavily] }));

      const { res } = await run(updateWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'key-serper' },
        body: { provider: 'serper', configuration: { apiKey: CONFIG_SECRET_PLACEHOLDER }, isDefault: true },
      });

      expect(res.statusCode).to.equal(200);
      expect(healthChecks[0]?.configuration.apiKey).to.equal('serper-real-key');
      expect(stored().providers[0]?.configuration.apiKey).to.equal('serper-real-key');
    });

    describe('a saved key and a changed server address', () => {
      const searx = {
        provider: 'searxng',
        providerKey: 'key-searx',
        configuration: {
          apiKey: 'searx-real-key',
          baseUrl: 'https://search.example.com',
        },
        isDefault: false,
      };
      const update = (configuration: Record<string, unknown>) =>
        run(updateWebSearchProvider(store(), appConfig), {
          params: { providerKey: 'key-searx' },
          body: { provider: 'searxng', configuration },
        });

      beforeEach(() =>
        kv.values.set(configPaths.webSearch, seal({ providers: [searx] })),
      );

      it('refuses a new address that would receive the saved key, before any health check', async () => {
        const { res } = await update({
          apiKey: CONFIG_SECRET_PLACEHOLDER,
          baseUrl: 'https://other.example.net',
        });

        expect(res.statusCode).to.equal(400);
        expect(res.body).to.deep.equal({
          status: 'error',
          error_code: 'credential_reentry_required',
          message: 'Enter the credentials again to use this new endpoint.',
        });
        expect(healthChecks).to.have.length(0);
        expect(stored().providers[0]?.configuration).to.deep.equal(
          searx.configuration,
        );
      });

      it('refuses dropping the address, which would send the key to the provider default', async () => {
        const { res } = await update({ apiKey: CONFIG_SECRET_PLACEHOLDER });

        expect(res.statusCode).to.equal(400);
      });

      it('refuses a different provider that would receive the saved key', async () => {
        const { res } = await run(updateWebSearchProvider(store(), appConfig), {
          params: { providerKey: 'key-searx' },
          body: {
            provider: 'firecrawl',
            configuration: {
              apiKey: CONFIG_SECRET_PLACEHOLDER,
              baseUrl: 'https://search.example.com',
            },
          },
        });

        expect(res.statusCode).to.equal(400);
        expect(res.body).to.have.property(
          'error_code',
          'credential_reentry_required',
        );
        expect(healthChecks).to.have.length(0);
      });

      it('accepts a new address when the key is typed again', async () => {
        const { res } = await update({
          apiKey: 'typed-again',
          baseUrl: 'https://other.example.net',
        });

        expect(res.statusCode).to.equal(200);
        expect(healthChecks[0]?.configuration.apiKey).to.equal('typed-again');
      });

      it('keeps the saved key for the same address, however it is written', async () => {
        const { res } = await update({
          apiKey: CONFIG_SECRET_PLACEHOLDER,
          baseUrl: 'HTTPS://Search.Example.com/',
        });

        expect(res.statusCode).to.equal(200);
        expect(healthChecks[0]?.configuration.apiKey).to.equal(
          'searx-real-key',
        );
      });

      it('treats a masked address as unchanged', async () => {
        const { res } = await update({
          apiKey: CONFIG_SECRET_PLACEHOLDER,
          baseUrl: CONFIG_SECRET_PLACEHOLDER,
        });

        expect(res.statusCode).to.equal(200);
        // The saved address stays; the mask text is never used as one.
        expect(healthChecks[0]?.configuration.baseUrl).to.equal(
          searx.configuration.baseUrl,
        );
        expect(stored().providers[0]?.configuration.baseUrl).to.equal(
          searx.configuration.baseUrl,
        );
      });
    });

    it('applies an update that lost one race to the value the winner stored, so neither write is lost', async () => {
      kv.values.set(configPaths.webSearch, seal({ providers: [serper] }));
      kv.casConflictsLeft = 1;

      const { res, error } = await run(updateWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'key-serper' },
        body: { provider: 'serper', configuration: { apiKey: 'serper-new-key' } },
      });

      expect(error).to.be.undefined;
      expect(res.statusCode).to.equal(200);
      expect(JSON.stringify(open(configPaths.webSearch))).to.contain('serper-new-key');
    });

    it('does not save an update that keeps losing races: 409 and the stored value untouched', async () => {
      const original = seal({ providers: [serper] });
      kv.values.set(configPaths.webSearch, original);
      kv.casConflictsLeft = 50;
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout'] });

      const pending = run(updateWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'key-serper' },
        body: { provider: 'serper', configuration: { apiKey: 'serper-new-key' } },
      });
      await clock.runAllAsync();
      const { error } = await pending;
      clock.restore();

      expect(error).to.be.instanceOf(ConfigConflict);
      expect(error).to.have.property('statusCode', 409);
      expect(kv.values.get(configPaths.webSearch)).to.equal(original);
    });

    it('answers 404 for an unknown provider, and when nothing is configured yet', async () => {
      const empty = await run(updateWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'nope' },
        body: { provider: 'serper', configuration: { apiKey: 'x' } },
      });
      kv.values.set(configPaths.webSearch, seal({ providers: [serper] }));
      const unknown = await run(updateWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'nope' },
        body: { provider: 'serper', configuration: { apiKey: 'x' } },
      });

      expect(empty.res.statusCode).to.equal(404);
      expect(unknown.res.statusCode).to.equal(404);
      expect(healthChecks).to.have.length(0);
    });

    it('will not delete a provider that agents still use', async () => {
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, tavily] }));
      agentsUsing = [{ id: 'agent-1', name: 'Researcher' }];

      const { res } = await run(deleteWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'key-serper' },
      });

      expect(res.statusCode).to.equal(409);
      expect(res.body?.message).to.match(/used by 1 agent\./);
      expect(stored().providers).to.have.length(2);
    });

    it('hands the default to the next provider when the default one is deleted', async () => {
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, tavily] }));

      const { res } = await run(deleteWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'key-serper' },
      });

      expect(res.statusCode).to.equal(200);
      expect(res.body?.details).to.include({ provider: 'serper', wasDefault: true });
      expect(stored().providers).to.deep.equal([{ ...tavily, isDefault: true }]);
    });

    it('hands the default past a page reader to the next search provider', async () => {
      const reader = { provider: 'crawl4ai', providerKey: 'key-crawl', configuration: { baseUrl: 'http://c:1' }, isDefault: false };
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, reader, tavily] }));

      await run(deleteWebSearchProvider(store(), appConfig), { params: { providerKey: 'key-serper' } });

      expect(stored().providers.map((p) => [p.provider, p.isDefault])).to.deep.equal([
        ['crawl4ai', false],
        ['tavily', true],
      ]);
    });

    it('leaves web search unset when only a page reader is left', async () => {
      const reader = { provider: 'crawl4ai', providerKey: 'key-crawl', configuration: { baseUrl: 'http://c:1' }, isDefault: false };
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, reader] }));

      await run(deleteWebSearchProvider(store(), appConfig), { params: { providerKey: 'key-serper' } });

      expect(stored().providers.map((p) => [p.provider, p.isDefault])).to.deep.equal([['crawl4ai', false]]);
    });

    it('keeps the provider when the agent-usage check cannot be reached', async () => {
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, tavily] }));
      agentsUsing = new Error('ai service down');

      const { error } = await run(deleteWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'key-tavily' },
      });

      expect(error, 'deleted although the check failed').to.exist;
      expect((error as { statusCode?: number }).statusCode).to.equal(503);
      expect(stored().providers.map((p) => p.provider)).to.deep.equal(['serper', 'tavily']);
    });

    it('deletes a provider no agent uses', async () => {
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, tavily] }));
      agentsUsing = [];

      const { res, error } = await run(deleteWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'key-tavily' },
      });

      expect(error).to.be.undefined;
      expect(res.statusCode).to.equal(200);
      expect(stored().providers.map((p) => p.provider)).to.deep.equal(['serper']);
    });

    it('does not move the default to a provider that fails its health check', async () => {
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, tavily] }));
      healthAnswer = { status: 502, body: { error: 'Provider unreachable' } };

      const { res } = await run(updateDefaultWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'key-tavily' },
      });

      expect(res.statusCode).to.equal(502);
      expect(healthChecks[0]).to.deep.equal({ provider: 'tavily', configuration: { apiKey: 'tavily-real-key' } });
      expect(stored().providers.map((p) => p.isDefault)).to.deep.equal([true, false]);
    });

    it('moves the default to a healthy provider', async () => {
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, tavily] }));

      const { res } = await run(updateDefaultWebSearchProvider(store(), appConfig), {
        params: { providerKey: 'key-tavily' },
      });

      expect(res.statusCode).to.equal(200);
      expect(stored().providers.map((p) => p.isDefault)).to.deep.equal([false, true]);
    });

    describe('choosing DuckDuckGo', () => {
      const choose = () =>
        run(updateDefaultWebSearchProvider(store(), appConfig), { params: { providerKey: 'duckduckgo' } });

      it('stores it as the default and clears every other default', async () => {
        kv.values.set(configPaths.webSearch, seal({ providers: [serper, tavily] }));

        const { res } = await choose();

        expect(res.statusCode).to.equal(200);
        expect(stored().providers.map((p) => [p.provider, p.isDefault])).to.deep.equal([
          ['serper', false],
          ['tavily', false],
          ['duckduckgo', true],
        ]);
        expect(healthChecks).to.deep.equal([{ provider: 'duckduckgo', configuration: {} }]);
      });

      it('sets web search up for an org that has stored nothing', async () => {
        const { res } = await choose();

        expect(res.statusCode).to.equal(200);
        expect(stored().providers).to.have.length(1);
        expect(stored().providers[0]).to.deep.include({ provider: 'duckduckgo', isDefault: true, configuration: {} });
        expect(stored().providers[0]?.providerKey).to.be.a('string').and.not.equal('duckduckgo');
      });

      it('is stored once however often it is chosen', async () => {
        await choose();
        await choose();

        expect(stored().providers.filter((p) => p.provider === 'duckduckgo')).to.have.length(1);
      });

      for (const errorType of ['blocked', 'rate_limited']) {
        it(`still saves it, with a warning, when the test search is refused (${errorType})`, async () => {
          kv.values.set(configPaths.webSearch, seal({ providers: [serper] }));
          healthAnswer = {
            status: 400,
            body: { error: 'DuckDuckGo blocked the test search as automated traffic.', errorType },
          };

          const { res } = await choose();

          expect(res.statusCode).to.equal(200);
          expect(res.body?.warning).to.match(/blocked the test search/).and.match(/saved anyway/);
          expect(stored().providers.map((p) => [p.provider, p.isDefault])).to.deep.equal([
            ['serper', false],
            ['duckduckgo', true],
          ]);
        });
      }

      it('has no warning when the test search passes', async () => {
        const { res } = await choose();

        expect(res.statusCode).to.equal(200);
        expect(res.body).to.not.have.property('warning');
      });

      it('changes nothing when it fails for any other reason', async () => {
        const original = seal({ providers: [serper, tavily] });
        kv.values.set(configPaths.webSearch, original);
        healthAnswer = { status: 500, body: { error: "Couldn't reach DuckDuckGo for web search." } };

        const { res } = await choose();

        expect(res.statusCode).to.equal(500);
        expect(res.body?.message).to.match(/reach DuckDuckGo/);
        expect(kv.values.get(configPaths.webSearch)).to.equal(original);
      });

      it('does not save when it lost a race with another write', async () => {
        const original = seal({ providers: [serper] });
        kv.values.set(configPaths.webSearch, original);
        // updateConfig re-applies the change to the value as stored now; a race it loses on every attempt is a 409.
        kv.casConflictsLeft = Number.MAX_SAFE_INTEGER;

        const { error } = await choose();

        expect((error as { code?: string } | undefined)?.code).to.equal('CONFIG_CONFLICT');
        expect(kv.values.get(configPaths.webSearch)).to.equal(original);
      });

      it('follows the same rule when chosen again by the key it was stored under', async () => {
        const ddg = { provider: 'duckduckgo', providerKey: 'ddg-uuid', configuration: {}, isDefault: false };
        kv.values.set(configPaths.webSearch, seal({ providers: [{ ...serper, isDefault: true }, ddg] }));
        healthAnswer = { status: 400, body: { error: 'DuckDuckGo blocked the test search.', errorType: 'blocked' } };

        const { res } = await run(updateDefaultWebSearchProvider(store(), appConfig), {
          params: { providerKey: 'ddg-uuid' },
        });

        expect(res.statusCode).to.equal(200);
        expect(res.body?.warning).to.match(/saved anyway/);
        expect(stored().providers.map((p) => [p.provider, p.isDefault])).to.deep.equal([
          ['serper', false],
          ['duckduckgo', true],
        ]);
      });
    });

    it('does not overwrite a write that landed while another provider was being checked', async () => {
      const original = seal({ providers: [serper, tavily] });
      kv.values.set(configPaths.webSearch, original);
      // updateConfig re-applies the change to the value as stored now; a race it loses on every attempt is a 409.
      kv.casConflictsLeft = Number.MAX_SAFE_INTEGER;

      const { error } = await run(updateDefaultWebSearchProvider(store(), appConfig), {
        params: { providerKey: tavily.providerKey },
      });

      expect((error as { code?: string } | undefined)?.code).to.equal('CONFIG_CONFLICT');
      expect(kv.values.get(configPaths.webSearch)).to.equal(original);
    });

    it('saves the image settings and keeps the providers', async () => {
      kv.values.set(configPaths.webSearch, seal({ providers: [serper] }));

      const { res, error } = await run(updateWebSearchSettings(store()), {
        body: { includeImages: true, maxImages: 5 },
      });

      expect(error).to.be.undefined;
      expect(res.body?.settings).to.deep.equal({ includeImages: true, maxImages: 5 });
      expect(stored()).to.deep.equal({
        providers: [serper],
        settings: { includeImages: true, maxImages: 5 },
      });
    });

    it('switches web search off and on without touching the providers', async () => {
      const providers = [{ ...serper, isDefault: true }];
      kv.values.set(configPaths.webSearch, seal({ providers, settings: { includeImages: true, maxImages: 7 } }));

      // The switch sends only the flag, so the image settings stay as stored.
      await run(updateWebSearchSettings(store()), { body: { enabled: false } });
      expect(stored().providers).to.deep.equal(providers);
      expect((stored() as { settings?: unknown }).settings).to.deep.equal({ includeImages: true, maxImages: 7 });
      expect((stored() as { enabled?: boolean }).enabled).to.equal(false);
      const off = (await run(getWebSearchProviders(store()))).res.body as { enabled?: boolean; configured?: boolean };
      expect([off.enabled, off.configured]).to.deep.equal([false, false]);

      // A save that leaves `enabled` out (the images row) keeps it off.
      await run(updateWebSearchSettings(store()), { body: { includeImages: true, maxImages: 5 } });
      expect((stored() as { enabled?: boolean }).enabled).to.equal(false);

      await run(updateWebSearchSettings(store()), { body: { includeImages: true, maxImages: 5, enabled: true } });
      const on = (await run(getWebSearchProviders(store()))).res.body as { enabled?: boolean; configured?: boolean };
      expect([on.enabled, on.configured]).to.deep.equal([true, true]);
    });

    it('masks stored API keys in the list any signed-in member can read, when secrets are hidden', async () => {
      process.env.HIDE_SECRET_CONFIG = 'true';
      kv.values.set(configPaths.webSearch, seal({ providers: [serper, tavily] }));

      const { res } = await run(getWebSearchProviders(store()));

      expect(res.statusCode).to.equal(200);
      expect(JSON.stringify(res.body)).to.not.include('real-key');
      expect(res.body?.providers?.map((p) => p.provider)).to.deep.equal(['serper', 'tavily']);
      expect(res.body?.configured).to.be.true;
    });

    describe('self-hosted server addresses', () => {
      const crawl4ai = {
        provider: 'crawl4ai',
        configuration: { baseUrl: 'http://crawl4ai:11235', apiKey: 'crawl-token' },
        isDefault: false,
      };
      const signedIn = { user: { userId: 'u1', orgId: 'o1' } };

      it('hides them from members, who only need the provider list', async () => {
        sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(false);
        kv.values.set(configPaths.webSearch, seal({ providers: [serper, crawl4ai] }));

        const { res } = await run(getWebSearchProviders(store()), signedIn);

        const listed = res.body?.providers?.find((p) => p.provider === 'crawl4ai');
        expect(listed?.configuration.baseUrl).to.equal(CONFIG_SECRET_PLACEHOLDER);
        expect(JSON.stringify(res.body)).to.not.include('crawl4ai:11235');
        expect(JSON.stringify(res.body)).to.not.include('crawl-token');
      });

      it('shows them to admins, even when secrets are hidden', async () => {
        process.env.HIDE_SECRET_CONFIG = 'true';
        sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true);
        kv.values.set(configPaths.webSearch, seal({ providers: [crawl4ai] }));

        const { res } = await run(getWebSearchProviders(store()), signedIn);

        const listed = res.body?.providers?.find((p) => p.provider === 'crawl4ai');
        expect(listed?.configuration.baseUrl).to.equal('http://crawl4ai:11235');
        expect(JSON.stringify(res.body)).to.not.include('crawl-token');
      });
    });

    it('answers a failing store with an error, not an empty provider list', async () => {
      sinon.stub(kv, 'get').rejects(new Error('etcd unavailable'));

      const { res, error } = await run(getWebSearchProviders(store()));

      expect(error).to.be.instanceOf(Error);
      expect(res.body).to.be.undefined;
    });
  });

  describe('agent usage checks before a delete', () => {
    const aiBackend = 'http://ai.test';
    const appConfig = { aiBackend, cmBackend: 'http://cm.test' } as unknown as AppConfig;
    // At most 10 characters: JSON.parse quotes about that much of a body it cannot read, so the raw error would carry it.
    const BODY = '<f69-sent>';
    const DETAIL = 'f69-detail-sentinel';
    const MODEL_REFUSAL =
      "We couldn't check which agents use this model, so it wasn't deleted. Please try again in a few seconds.";
    const PROVIDER_REFUSAL =
      "We couldn't check which agents use this web search provider, so it wasn't deleted. Please try again in a few seconds.";
    let usage: () => globalThis.Response;
    let usageCalls: number;
    let logged: () => string;
    const eventService = { start: sinon.stub(), publishEvent: sinon.stub().resolves(), stop: sinon.stub() };

    beforeEach(() => registerAppUpstreams(appConfig));
    afterEach(() => registerUpstreams({}));
    beforeEach(() => {
      usageCalls = 0;
      eventService.publishEvent.resetHistory();
      const levels = (['error', 'warn', 'info', 'debug'] as const).map((level) => sinon.stub(Logger.prototype, level));
      logged = () => JSON.stringify(levels.flatMap((stub) => stub.args));
      kv.values.set(configPaths.aiModels, seal({ llm: [{ modelKey: 'model-1', provider: 'openai', isDefault: true, configuration: { model: 'gpt-4o' } }] }));
      kv.values.set(configPaths.webSearch, seal({ providers: [{ provider: 'serper', providerKey: 'key-serper', configuration: {}, isDefault: true }] }));
      sinon.stub(globalThis, 'fetch').callsFake((async (url: string) => {
        if (url.startsWith(`${aiBackend}/api/v1/agent/model-usage/`) || url.startsWith(`${aiBackend}/api/v1/agent/web-search-usage/`)) {
          usageCalls++;
          return usage();
        }
        throw new Error(`unexpected fetch ${url}`);
      }) as unknown as typeof fetch);
    });

    const json = (status: number, body: unknown) => () => new Response(JSON.stringify(body), { status });
    const fails = (error: Error) => () => {
      throw error;
    };
    const models = () => open<{ llm: unknown[] }>(configPaths.aiModels).llm;
    const providers = () => open<{ providers: unknown[] }>(configPaths.webSearch).providers;
    const deletes = [
      {
        name: 'AI model',
        run: () => run(deleteAIModelProvider(store(), eventService as never, appConfig), { params: { modelType: 'llm', modelKey: 'model-1' } }),
        left: () => models().length,
        refusal: MODEL_REFUSAL,
      },
      {
        name: 'web search provider',
        run: () => run(deleteWebSearchProvider(store(), appConfig), { params: { providerKey: 'key-serper' } }),
        left: () => providers().length,
        refusal: PROVIDER_REFUSAL,
      },
    ];
    const unverifiable: Array<[string, () => globalThis.Response]> = [
      ['the AI service cannot be reached', fails(Object.assign(new TypeError('fetch failed'), { cause: { code: 'ECONNREFUSED' } }))],
      ['the check times out', fails(new DOMException('The operation was aborted due to timeout', 'TimeoutError'))],
      ['the check answers a 5xx', json(500, { detail: DETAIL })],
      ['the check answers a 4xx', json(400, { detail: DETAIL })],
      ['the check answers a 4xx that claims success', json(400, { success: true, agents: [] })],
      ['the check answers a page that is not JSON', () => new Response(BODY, { status: 502 })],
      ['the check answers 200 without success', json(200, { success: false, agents: [] })],
      ['the check answers 200 with no agent list', json(200, { success: true, agents: 'none' })],
    ];

    for (const target of deletes) {
      for (const [when, answer] of unverifiable) {
        it(`keeps the ${target.name} and answers 503 when ${when}`, async () => {
          usage = answer;

          const { error } = await target.run();

          expect(error, 'deleted although the check failed').to.exist;
          expect(usageCalls, 'the refusal must come from the usage answer, not from a call that never left').to.be.greaterThan(0);
          const refused = error as Error & { statusCode?: number; cause?: unknown };
          expect(refused.statusCode).to.equal(503);
          expect(refused.message).to.equal(target.refusal);
          expect(refused.cause, 'the log line needs a cause to class the refusal').to.not.be.undefined;
          // The cause is logged with the refusal: it must carry nothing the AI service sent.
          const cause = `${JSON.stringify(refused.cause)} ${(refused.cause as { message?: string }).message ?? ''}`;
          expect(cause).to.not.include('f69-sent').and.to.not.include(DETAIL);
          // The error middleware logs the refusal once; the handler writes nothing of its own, and no line quotes the body.
          expect(logged()).to.not.include('f69-sent').and.to.not.include(DETAIL);
          expect(target.left()).to.equal(1);
          expect(eventService.publishEvent.called).to.be.false;
        });
      }

      it(`keeps the ${target.name} and attaches a cause that says only that the answer was not JSON`, async () => {
        usage = () => new Response(BODY, { status: 200 });

        const { error } = await target.run();

        expect(usageCalls).to.equal(1);
        const cause = (error as { cause?: unknown } | undefined)?.cause;
        expect(cause).to.be.instanceOf(SyntaxError);
        expect((cause as SyntaxError).message).to.equal('response was not valid JSON');
        expect(target.left()).to.equal(1);
      });

      it(`gives the ${target.name} check a 30 s budget, not the AI service's default`, async () => {
        const budget = sinon.spy(AbortSignal, 'timeout');
        usage = json(200, { success: true, agents: [] });

        const { error } = await target.run();

        expect(error).to.be.undefined;
        expect(usageCalls).to.equal(1);
        expect(budget.calledWith(30_000)).to.equal(true);
      });

      it(`deletes the ${target.name} when the check answers that no agent uses it`, async () => {
        usage = json(200, { success: true, agents: [] });

        const { res, error } = await target.run();

        expect(error).to.be.undefined;
        expect(res.statusCode).to.equal(200);
        expect(target.left()).to.equal(0);
      });

      it(`refuses the ${target.name} with 409 while an agent uses it`, async () => {
        usage = json(200, { success: true, agents: [{ name: 'Researcher', _key: 'a1' }] });

        const { res, error } = await target.run();

        expect((error as { statusCode?: number } | undefined)?.statusCode ?? res.statusCode).to.equal(409);
        expect(target.left()).to.equal(1);
      });
    }
  });
});
