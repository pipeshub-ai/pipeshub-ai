/// <reference types="mocha" />
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';

import * as cmConfig from '../../../../src/modules/configuration_manager/config/config';
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import {
  getIdentityPolicy,
  previewIdentityForwarding,
  putIdentityPolicy,
  setConnectionIdentityForwarding,
} from '../../../../src/modules/configuration_manager/controller/ai_gateway_identity.controller';
import { stripAiModelsStoredConfig } from '../../../../src/modules/configuration_manager/utils/maskConfigSecrets';
import {
  captureLogRecords,
  inRequestContext,
  newRequestId,
  recordsOf,
} from '../../../helpers/log-capture';
import {
  connectionIdentityForwardingSchema,
  identityPolicySchema,
  identityPreviewSchema,
} from '../../../../src/modules/configuration_manager/validator/validators';

const POLICY_PATH = '/services/aiGateway/identityPolicy';
const MODELS_PATH = '/services/aiModels';

function keyedStore(initial: Record<string, unknown> = {}) {
  const data = new Map<string, string>();
  for (const [key, value] of Object.entries(initial)) {
    data.set(key, `encrypted:${JSON.stringify(value)}`);
  }
  return {
    read(key: string): any {
      const raw = data.get(key);
      return raw ? JSON.parse(raw.replace(/^encrypted:/, '')) : null;
    },
    async get<T>(key: string): Promise<T | null> {
      return (data.get(key) ?? null) as T | null;
    },
    async compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean> {
      if ((data.get(key) ?? null) !== expected) return false;
      data.set(key, next as unknown as string);
      return true;
    },
  };
}

function response() {
  const res = {
    statusCode: 200,
    body: undefined as any,
    status(code: number) {
      this.statusCode = code;
      return this;
    },
    json(body: unknown) {
      this.body = body;
      return this;
    },
  };
  return res;
}

function seed() {
  const entry = (modelKey: string, connectionId: string) => ({
    provider: 'litellmProxy',
    configuration: { model: modelKey, apiKey: 'sk-stored', identityForwardingServiceApiKey: 'sk-svc' },
    modelKey,
    connectionId,
    isMultimodal: false,
    isDefault: false,
    isReasoning: false,
  });
  return {
    llm: [entry('a', 'conn-1'), entry('b', 'conn-1'), entry('c', 'conn-2')],
    modelRoles: {},
  };
}

function eventService() {
  return {
    published: [] as any[],
    async start() {},
    async stop() {},
    async publishEvent(event: any) {
      this.published.push(event);
    },
  };
}

const appConfig = { cmBackend: 'http://cm' } as any;

const forwarding = {
  enabled: true,
  mode: 'headers',
  preset: 'litellm',
  headerTemplates: {},
  serviceAuth: 'apiKey',
};

describe('ai gateway identity', () => {
  beforeEach(() => {
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({
      algorithm: 'aes-256-gcm',
      secretKey: 'a'.repeat(64),
    } as any);
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (value: string) => `encrypted:${value}`,
      decrypt: (value: string) => value.replace(/^encrypted:/, ''),
    } as any);
  });

  afterEach(() => sinon.restore());

  describe('identity policy', () => {
    it('answers the restrictive default when nothing is saved', async () => {
      const res = response();
      await getIdentityPolicy(keyedStore() as any)({} as any, res as any, () => undefined);
      expect(res.body.policy).to.include({
        subjectSource: 'userId',
        includeEmail: false,
        pseudonymize: false,
        onMissingIdentity: 'service',
      });
      expect(res.body.policy.groups).to.deep.equal({ enabled: true, allowList: [], maxForwarded: 50 });
    });

    it('saves a policy and reads it back', async () => {
      const store = keyedStore();
      const body = identityPolicySchema.parse({
        body: { includeEmail: true, groups: { allowList: ['g1'], maxForwarded: 10 } },
      }).body;
      const put = response();
      await putIdentityPolicy(store as any)({ body } as any, put as any, () => undefined);
      expect(put.statusCode).to.equal(200);
      expect(store.read(POLICY_PATH).groups.allowList).to.deep.equal(['g1']);

      const got = response();
      await getIdentityPolicy(store as any)({} as any, got as any, () => undefined);
      expect(got.body.policy.includeEmail).to.equal(true);
    });

    it('answers 409 on the first conflict instead of retrying over the winner', async () => {
      const store = keyedStore({ [POLICY_PATH]: { includeEmail: false } });
      const racing = {
        ...store,
        compareAndSet: sinon.stub().resolves(false),
      };
      const body = identityPolicySchema.parse({ body: { includeEmail: true } }).body;
      const res = response();
      await putIdentityPolicy(racing as any)({ body } as any, res as any, () => undefined);
      expect(res.statusCode).to.equal(409);
      expect(racing.compareAndSet.calledOnce).to.equal(true);
    });

    it('reports a damaged stored blob instead of passing the default off as the saved policy', async () => {
      const store = keyedStore({ [POLICY_PATH]: { subjectSource: 'nonsense' } });
      const res = response();
      await getIdentityPolicy(store as any)({} as any, res as any, () => undefined);
      expect(res.body.damaged).to.equal(true);
      expect(res.body.policy.subjectSource).to.equal('userId');
    });

    it('does not flag a missing or readable policy as damaged', async () => {
      const empty = response();
      await getIdentityPolicy(keyedStore() as any)({} as any, empty as any, () => undefined);
      expect(empty.body.damaged).to.equal(false);

      const saved = response();
      const store = keyedStore({ [POLICY_PATH]: { includeEmail: true } });
      await getIdentityPolicy(store as any)({} as any, saved as any, () => undefined);
      expect(saved.body.damaged).to.equal(false);
    });

    it('rejects unknown keys and out-of-range values', () => {
      expect(identityPolicySchema.safeParse({ body: { surprise: 1 } }).success).to.equal(false);
      expect(identityPolicySchema.safeParse({ body: { groups: { maxForwarded: 501 } } }).success).to.equal(false);
      expect(identityPolicySchema.safeParse({ body: { subjectSource: 'ssn' } }).success).to.equal(false);
    });
  });

  describe('connection forwarding', () => {
    let checks: any[];
    let execute: sinon.SinonStub;

    beforeEach(() => {
      checks = [];
      execute = sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (
        this: { uri: string; body: string },
      ) {
        checks.push({ uri: this.uri, ...JSON.parse(this.body) });
        return { statusCode: 200, data: { status: 'healthy' } };
      });
    });

    async function put(
      store: any,
      connectionId: string,
      body: Record<string, unknown>,
      events: any = eventService(),
    ) {
      const parsed = connectionIdentityForwardingSchema.parse({ params: { connectionId }, body });
      const res = response();
      await setConnectionIdentityForwarding(store, events, appConfig)(
        { params: parsed.params, body: parsed.body, headers: {} } as any,
        res as any,
        () => undefined,
      );
      return res;
    }

    describe('the service key for background work (gateway providers)', () => {
      it('is tried on every model of the connection, with the new settings, before it is saved', async () => {
        const store = keyedStore({ [MODELS_PATH]: seed() });
        const res = await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-new' });
        expect(res.statusCode).to.equal(200);
        expect(checks.map((check) => check.configuration.model).sort()).to.deep.equal(['a', 'b']);
        for (const check of checks) {
          expect(check.uri).to.match(/\/api\/v1\/health-check\/llm$/);
          expect(check.provider).to.equal('litellmProxy');
          expect(check.configuration.identityForwardingEnabled).to.equal(true);
          expect(check.configuration.identityForwardingServiceAuth).to.equal('apiKey');
          expect(check.configuration.identityForwardingServiceApiKey).to.equal('sk-new');
        }
        expect(store.read(MODELS_PATH).llm[0].configuration.identityForwardingServiceApiKey).to.equal('sk-new');
      });

      it('is tried when only the stored key is kept', async () => {
        const store = keyedStore({ [MODELS_PATH]: seed() });
        await put(store, 'conn-1', forwarding);
        expect(checks).to.have.length(2);
        expect(checks[0].configuration.identityForwardingServiceApiKey).to.equal('sk-svc');
      });

      it('is refused, with nothing saved, when LiteLLM will not let it use one of the models', async () => {
        const store = keyedStore({ [MODELS_PATH]: seed() });
        const before = await store.get(MODELS_PATH);
        execute.callsFake(async function (this: { body: string }) {
          const { configuration } = JSON.parse(this.body);
          return configuration.model === 'b'
            ? { statusCode: 403, data: { message: "This LiteLLM key isn't allowed to use b.", details: { error_code: 'auth_error' } } }
            : { statusCode: 200, data: { status: 'healthy' } };
        });
        const events = eventService();
        const records = captureLogRecords();
        const id = newRequestId();
        const res = await inRequestContext(id, () =>
          put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-limited' }, events),
        );
        expect(res.statusCode).to.equal(400);
        const ours = recordsOf(records, id);
        const warned = ours.filter((r) => r.message === 'ai_model.health_check.failed');
        expect(warned.map((r) => [r.level, r.status])).to.deep.equal([['warning', 403]]);
        expect(warned[0]?.metadata).to.deep.equal({ model_type: 'llm', provider: 'litellmProxy' });
        // An Error's message is not an own enumerable field, so it is spelled out for the secret check.
        const logged = JSON.stringify(ours, (_key, value: unknown) =>
          value instanceof Error ? { message: value.message, stack: value.stack } : value,
        );
        expect(logged).to.not.include('sk-limited').and.to.not.include("isn't allowed");
        expect(res.body.message).to.include("can't be used with b");
        expect(res.body.message).to.include("This LiteLLM key isn't allowed to use b.");
        expect(res.body.message).to.include('Allow this model for the key in LiteLLM');
        expect(res.body.message).to.include('Nothing was saved');
        expect(res.body.message).to.not.include('sk-limited');
        expect(await store.get(MODELS_PATH)).to.equal(before);
        expect(events.published).to.have.length(0);
      });

      for (const [label, body] of [
        ['clearing the key', { ...forwarding, serviceApiKey: '' }],
        ['switching forwarding off', { ...forwarding, enabled: false }],
        ['signing background work with a JWT', { ...forwarding, serviceAuth: 'jwt' }],
      ] as const) {
        it(`is not tried, and never blocks, when ${label}`, async () => {
          const store = keyedStore({ [MODELS_PATH]: seed() });
          execute.resolves({ statusCode: 403, data: { message: 'refused' } });
          const res = await put(store, 'conn-1', body);
          expect(res.statusCode).to.equal(200);
          expect(execute.called).to.equal(false);
        });
      }

      it('passes on an AI service that could not run the check, with nothing saved', async () => {
        const store = keyedStore({ [MODELS_PATH]: seed() });
        const before = await store.get(MODELS_PATH);
        execute.resolves({ statusCode: 503, data: { detail: 'The AI service is starting' } });
        const parsed = connectionIdentityForwardingSchema.parse({
          params: { connectionId: 'conn-1' },
          body: { ...forwarding, serviceApiKey: 'sk-new' },
        });
        const res = response();
        const next = sinon.stub();
        await setConnectionIdentityForwarding(store as any, eventService() as any, appConfig)(
          { params: parsed.params, body: parsed.body, headers: {} } as any,
          res as any,
          next,
        );
        expect(next.calledOnce).to.equal(true);
        expect(next.firstCall.args[0]).to.be.instanceOf(Error);
        expect(res.body).to.equal(undefined);
        expect(await store.get(MODELS_PATH)).to.equal(before);
      });

      it('is tried on an OpenAI Compatible connection, and a refusal points at the gateway', async () => {
        const models = seed();
        for (const entry of models.llm) entry.provider = 'openAICompatible';
        const store = keyedStore({ [MODELS_PATH]: models });
        const before = await store.get(MODELS_PATH);
        const providers: string[] = [];
        execute.callsFake(async function (this: { body: string }) {
          const { configuration, provider } = JSON.parse(this.body);
          providers.push(provider);
          return configuration.model === 'b'
            ? { statusCode: 403, data: { message: 'Model b is not allowed for this key.', details: { error_code: 'auth_error' } } }
            : { statusCode: 200, data: { status: 'healthy' } };
        });
        const res = await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-limited' });
        expect(res.statusCode).to.equal(400);
        expect(providers).to.deep.equal(['openAICompatible', 'openAICompatible']);
        expect(res.body.message).to.include('Allow this model for the key in your gateway');
        expect(res.body.message).to.not.include('LiteLLM');
        expect(await store.get(MODELS_PATH)).to.equal(before);
      });

      it('is tried on an OpenRouter connection, whose models have no endpoint, and a refusal points at the key\'s guardrail', async () => {
        const models = seed();
        for (const entry of models.llm) {
          entry.provider = 'openRouter';
          Reflect.deleteProperty(entry.configuration, 'endpoint');
        }
        const store = keyedStore({ [MODELS_PATH]: models });
        const before = await store.get(MODELS_PATH);
        const providers: string[] = [];
        execute.callsFake(async function (this: { body: string }) {
          const { configuration, provider } = JSON.parse(this.body);
          providers.push(provider);
          return configuration.model === 'b'
            ? { statusCode: 403, data: { message: 'Forbidden by guardrail.', details: { error_code: 'auth_error' } } }
            : { statusCode: 200, data: { status: 'healthy' } };
        });
        const res = await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-or-limited' });
        expect(res.statusCode).to.equal(400);
        expect(providers).to.deep.equal(['openRouter', 'openRouter']);
        expect(res.body.message).to.include(
          "Allow this model for the key in OpenRouter (the allowed models of the key's guardrail)",
        );
        expect(await store.get(MODELS_PATH)).to.equal(before);
      });

      it('is not tried on a provider whose background work uses the model\'s own key', async () => {
        const models = seed();
        for (const entry of models.llm) entry.provider = 'openAI';
        const store = keyedStore({ [MODELS_PATH]: models });
        const res = await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-new' });
        expect(res.statusCode).to.equal(200);
        expect(execute.called).to.equal(false);
      });

      it('is tried only on chat and embedding models: the other kinds are not checked (none has a key check) and are still saved', async () => {
        const UNCHECKED_TYPES = ['imageGeneration', 'tts', 'stt', 'decision', 'ocr', 'slm', 'reasoning', 'multiModal'];
        const models: Record<string, unknown> = seed();
        const sample = seed().llm[0] as ReturnType<typeof seed>['llm'][number];
        for (const modelType of UNCHECKED_TYPES) {
          models[modelType] = [{ ...sample, modelKey: modelType, configuration: { ...sample.configuration, model: modelType } }];
        }
        const store = keyedStore({ [MODELS_PATH]: models });
        const res = await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-new' });
        expect(res.statusCode).to.equal(200);
        expect(checks.map((check) => check.uri.split('/').pop())).to.deep.equal(['llm', 'llm']);
        for (const modelType of UNCHECKED_TYPES) {
          expect(store.read(MODELS_PATH)[modelType][0].configuration.identityForwardingServiceApiKey).to.equal('sk-new');
        }
      });

      it('answers 409, with nothing saved, when a model joins the connection during the check', async () => {
        const store = keyedStore({ [MODELS_PATH]: seed() });
        let added = false;
        execute.callsFake(async () => {
          if (!added) {
            added = true;
            const raw = await store.get<string>(MODELS_PATH);
            const doc = store.read(MODELS_PATH);
            doc.llm.push({ ...doc.llm[0], modelKey: 'd', configuration: { ...doc.llm[0].configuration, model: 'd' } });
            await store.compareAndSet(MODELS_PATH, raw, `encrypted:${JSON.stringify(doc)}`);
          }
          return { statusCode: 200, data: { status: 'healthy' } };
        });
        const res = await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-new' });
        expect(res.statusCode).to.equal(409);
        expect(store.read(MODELS_PATH).llm.map((entry: any) => entry.configuration.identityForwardingServiceApiKey))
          .to.deep.equal(['sk-svc', 'sk-svc', 'sk-svc', 'sk-svc']);
      });

      /** Changes model b in the store once, the first time a check is sent. */
      function changeDuringCheck(store: ReturnType<typeof keyedStore>, change: (entry: any) => void) {
        let changed = false;
        execute.callsFake(async () => {
          if (!changed) {
            changed = true;
            const raw = await store.get<string>(MODELS_PATH);
            const doc = store.read(MODELS_PATH);
            change(doc.llm[1]);
            await store.compareAndSet(MODELS_PATH, raw, `encrypted:${JSON.stringify(doc)}`);
          }
          return { statusCode: 200, data: { status: 'healthy' } };
        });
      }

      it('answers 409, not 400, when a checked model moves to another endpoint during the check', async () => {
        const store = keyedStore({ [MODELS_PATH]: seed() });
        changeDuringCheck(store, (entry) => { entry.configuration.endpoint = 'https://other.example/v1'; });
        const res = await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-new' });
        expect(res.statusCode).to.equal(409);
        expect(store.read(MODELS_PATH).llm[0].configuration.identityForwardingServiceApiKey).to.equal('sk-svc');
      });

      it('answers 409 when the stored headers change during the check, so an unchecked pair is never saved', async () => {
        const store = keyedStore({ [MODELS_PATH]: seed() });
        changeDuringCheck(store, (entry) => { entry.configuration.identityForwardingHeaderTemplates = { 'x-team': 'b' }; });
        const res = await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-new' });
        expect(res.statusCode).to.equal(409);
      });

      it('keeps a timed-out check\'s status and asks for a retry, instead of calling the key refused', async () => {
        const store = keyedStore({ [MODELS_PATH]: seed() });
        const before = await store.get(MODELS_PATH);
        execute.resolves({ statusCode: 504, data: { message: 'The model did not answer in time.' } });
        const res = await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-new' });
        expect(res.statusCode).to.equal(504);
        expect(res.body.message).to.include('did not finish').and.to.include('Try again');
        expect(res.body.message).to.not.include('Allow this model');
        expect(await store.get(MODELS_PATH)).to.equal(before);
      });

      // invalid_endpoint_path is refused before any call to the gateway, so the key was never tried.
      for (const code of ['rate_limit', 'quota_exceeded', 'budget_exceeded', 'invalid_endpoint_path']) {
        it(`refuses a check turned down with ${code} without telling the admin to allow the model`, async () => {
          const store = keyedStore({ [MODELS_PATH]: seed() });
          const before = await store.get(MODELS_PATH);
          execute.resolves({
            statusCode: 400,
            data: { status: 'error', message: 'Wait a minute, then try again.', details: { error_code: code } },
          });
          const res = await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-new' });
          expect(res.statusCode).to.equal(400);
          expect(res.body.message).to.include('was turned down: Wait a minute, then try again.');
          expect(res.body.message).to.include('Nothing was saved');
          expect(res.body.message).to.not.include('Allow this model');
          expect(await store.get(MODELS_PATH)).to.equal(before);
        });
      }

      it('tries a blank key kept from before, as the AI service would send it', async () => {
        const models = seed();
        for (const entry of models.llm) entry.configuration.identityForwardingServiceApiKey = '  ';
        const store = keyedStore({ [MODELS_PATH]: models });
        execute.resolves({ statusCode: 401, data: { message: 'No API key was sent.' } });
        const res = await put(store, 'conn-1', forwarding);
        expect(res.statusCode).to.equal(400);
        expect(res.body.message).to.include('Nothing was saved');
      });
    });

    it('writes every entry of the connection and no other', async () => {
      const store = keyedStore({ [MODELS_PATH]: seed() });
      const res = await put(store, 'conn-1', forwarding);
      expect(res.body).to.deep.include({ updated: 2 });
      const saved = store.read(MODELS_PATH).llm;
      expect(saved[0].configuration.identityForwardingEnabled).to.equal(true);
      expect(saved[1].configuration.identityForwardingEnabled).to.equal(true);
      expect(saved[2].configuration.identityForwardingEnabled).to.equal(undefined);
    });

    it('keeps the stored service key when none is sent, and clears it on an empty string', async () => {
      const store = keyedStore({ [MODELS_PATH]: seed() });
      await put(store, 'conn-1', forwarding);
      expect(store.read(MODELS_PATH).llm[0].configuration.identityForwardingServiceApiKey).to.equal('sk-svc');
      await put(store, 'conn-1', { ...forwarding, serviceApiKey: '' });
      expect(store.read(MODELS_PATH).llm[0].configuration.identityForwardingServiceApiKey).to.equal(undefined);
      await put(store, 'conn-1', { ...forwarding, serviceApiKey: 'sk-new' });
      expect(store.read(MODELS_PATH).llm[1].configuration.identityForwardingServiceApiKey).to.equal('sk-new');
    });

    it('tells running processes to reload the models it changed', async () => {
      const events = eventService();
      await put(keyedStore({ [MODELS_PATH]: seed() }), 'conn-1', forwarding, events);
      expect(events.published.map((e) => e.eventType)).to.deep.equal(['llmConfigured']);
      expect(events.published[0].payload.credentialsRoute).to.equal(
        'http://cm/api/v1/configurationManager/internal/aiModelsConfig',
      );
    });

    it('publishes nothing for a connection that does not exist', async () => {
      const events = eventService();
      await put(keyedStore({ [MODELS_PATH]: seed() }), 'nope', forwarding, events);
      expect(events.published).to.deep.equal([]);
    });

    it('still saves when the event cannot be published', async () => {
      const events = { ...eventService(), start: async () => { throw new Error('broker down'); } };
      const store = keyedStore({ [MODELS_PATH]: seed() });
      const res = await put(store, 'conn-1', forwarding, events);
      expect(res.statusCode).to.equal(200);
      expect(store.read(MODELS_PATH).llm[0].configuration.identityForwardingEnabled).to.equal(true);
    });

    it('does not touch credentials or the model', async () => {
      const store = keyedStore({ [MODELS_PATH]: seed() });
      await put(store, 'conn-1', forwarding);
      const first = store.read(MODELS_PATH).llm[0].configuration;
      expect(first.apiKey).to.equal('sk-stored');
      expect(first.model).to.equal('a');
    });

    for (const [label, change] of [
      ['a service key', { serviceApiKey: 'sk-new' }],
      [
        'a typed credential header',
        { headerTemplates: { 'Ocp-Apim-Subscription-Key': 'typed-new' } },
      ],
    ] as const) {
      it(`refuses ${label} when the first entry moved to another endpoint, and saves nothing`, async () => {
        const models = seed();
        models.llm[0]!.configuration = {
          ...models.llm[0]!.configuration,
          endpoint: 'https://elsewhere.example',
        } as any;
        models.llm[1]!.configuration = {
          ...models.llm[1]!.configuration,
          endpoint: 'https://gw.example.com',
        } as any;
        const store = keyedStore({ [MODELS_PATH]: models });
        const before = JSON.stringify(store.read(MODELS_PATH));
        const events = eventService();
        const res = await put(
          store,
          'conn-1',
          { ...forwarding, ...change },
          events,
        );
        expect(res.statusCode).to.equal(400);
        expect(res.body.error_code).to.equal('credential_reentry_required');
        expect(
          res.body.models.map((model: { modelKey: string }) => model.modelKey),
        ).to.deep.equal(['b']);
        expect(JSON.stringify(store.read(MODELS_PATH))).to.equal(before);
        expect(events.published).to.deep.equal([]);
        // The new secret is not sent to either endpoint to try the background key.
        expect(execute.called).to.equal(false);
      });
    }

    it('applies settings without a new secret to every entry, whatever its endpoint', async () => {
      const models = seed();
      models.llm[1]!.configuration = {
        ...models.llm[1]!.configuration,
        endpoint: 'https://elsewhere.example',
      } as any;
      const store = keyedStore({ [MODELS_PATH]: models });
      const res = await put(store, 'conn-1', forwarding);
      expect(res.body).to.deep.include({ updated: 2 });
      expect(res.body.credentialReentryRequired).to.equal(undefined);
      expect(
        store.read(MODELS_PATH).llm[1].configuration.identityForwardingEnabled,
      ).to.equal(true);
    });

    it('answers 404 for a connection that does not exist', async () => {
      const store = keyedStore({ [MODELS_PATH]: seed() });
      const res = await put(store, 'nope', forwarding);
      expect(res.statusCode).to.equal(404);
    });

    it('rejects a header template with a forbidden shape', () => {
      const bad = connectionIdentityForwardingSchema.safeParse({
        params: { connectionId: 'c' },
        body: { ...forwarding, headerTemplates: { 'bad name': '{{SUBJECT}}' } },
      });
      expect(bad.success).to.equal(false);
      const extra = connectionIdentityForwardingSchema.safeParse({
        params: { connectionId: 'c' },
        body: { ...forwarding, surprise: true },
      });
      expect(extra.success).to.equal(false);
    });

    it('refuses a template the gateway call would drop, naming its header', () => {
      const parse = (headerTemplates: Record<string, string>) =>
        connectionIdentityForwardingSchema.safeParse({
          params: { connectionId: 'c' },
          body: { ...forwarding, mode: 'template', headerTemplates },
        });
      for (const [name, template, reason] of [
        ['x-user', '{{subject}}', 'not a known placeholder'],
        ['x-user', '{{SUBJECT', 'not closed'],
        ['x-user', 'a\nb', 'line breaks'],
        ['Authorization', 'Bearer {{SUBJECT}}', 'reserved'],
        ['X-Api-Key', 'abc', 'reserved'],
      ] as const) {
        const [issue, ...more] = parse({ [name]: template }).error?.issues ?? [];
        expect(more, template).to.have.length(0);
        expect(issue?.path, template).to.deep.equal(['body', 'headerTemplates', name]);
        expect(issue?.message, template).to.include(reason).and.include(name);
      }
      expect(
        parse({
          'x-user': 'user:{{ SUBJECT }}/{{ORG_ID}}',
          'x-run': '{{REQUEST_ID}} {{CONVERSATION_ID}} {{AGENT_ID}} {{WORKLOAD}}',
          'x-who': '{{EMAIL}} {{GROUP_IDS}}',
          // The mask of a stored template, sent back unchanged.
          Authorization: '****************',
        }).success,
      ).to.equal(true);
      // Only that mode sends them: one stored earlier does not block saving another.
      expect(
        connectionIdentityForwardingSchema.safeParse({
          params: { connectionId: 'c' },
          body: { ...forwarding, mode: 'headers', headerTemplates: { 'x-user': '{{subject}}' } },
        }).success,
      ).to.equal(true);
    });

    it('keeps a credential template value out of the public view', () => {
      const view: any = stripAiModelsStoredConfig({
        llm: [
          {
            ...seed().llm[0],
            configuration: {
              model: 'a',
              identityForwardingHeaderTemplates: {
                Authorization: 'Bearer static-secret',
                'Ocp-Apim-Subscription-Key': 'apim-secret',
                'x-team': '{{subject}}',
              },
            },
          },
        ],
      });
      const templates = view.llm[0].configuration.identityForwardingHeaderTemplates;
      expect(templates['x-team']).to.equal('{{subject}}');
      expect(templates.Authorization).to.equal('****************');
      expect(templates['Ocp-Apim-Subscription-Key']).to.equal('****************');
      expect(JSON.stringify(view)).to.not.include('static-secret');
      expect(JSON.stringify(view)).to.not.include('apim-secret');
    });

    it('restores a redacted template from storage on save, and drops one with nothing stored', async () => {
      const models = seed();
      (models.llm[0]!.configuration as any).identityForwardingHeaderTemplates = {
        Authorization: 'Bearer static-secret',
      };
      const store = keyedStore({ [MODELS_PATH]: models });
      await put(store, 'conn-1', {
        ...forwarding,
        mode: 'template',
        headerTemplates: { Authorization: '****************', 'x-api-key': '****************' },
      });
      const saved = store.read(MODELS_PATH).llm;
      expect(saved[0].configuration.identityForwardingHeaderTemplates).to.deep.equal({
        Authorization: 'Bearer static-secret',
      });
      expect(saved[1].configuration.identityForwardingHeaderTemplates).to.deep.equal({});
    });

    it('keeps the service key out of the public view and lists it as configured', () => {
      const view: any = stripAiModelsStoredConfig({
        llm: [
          {
            ...seed().llm[0],
            configuration: {
              model: 'a',
              identityForwardingEnabled: true,
              identityForwardingPreset: 'litellm',
              identityForwardingServiceApiKey: 'sk-svc',
            },
          },
        ],
      });
      const entry = view.llm[0];
      expect(entry.configuration.identityForwardingEnabled).to.equal(true);
      expect(entry.configuration.identityForwardingServiceApiKey).to.equal(undefined);
      expect(entry.configuredFields).to.include('identityForwardingServiceApiKey');
      expect(JSON.stringify(view)).to.not.include('sk-svc');
    });
  });

  describe('preview', () => {
    let execute: sinon.SinonStub;
    const appConfig = { aiBackend: 'http://ai.internal' } as any;

    beforeEach(() => {
      execute = sinon.stub(AIServiceCommand.prototype, 'execute');
    });

    it('sends the stored connection settings to the Python service', async () => {
      const store = keyedStore({ [MODELS_PATH]: seed() });
      let sent: any;
      execute.callsFake(async function (this: { body: string }) {
        sent = JSON.parse(this.body);
        return { statusCode: 200, data: { success: true } };
      });
      const body = identityPreviewSchema.parse({
        body: { connectionId: 'conn-1', configuration: { identityForwardingEnabled: true } },
      }).body;
      const res = response();
      await previewIdentityForwarding(store as any, appConfig)(
        { body, headers: {} } as any,
        res as any,
        () => undefined,
      );
      expect(res.statusCode).to.equal(200);
      expect(sent.workload).to.equal('chat');
      expect(sent.configuration.identityForwardingEnabled).to.equal(true);
      expect(sent.configuration.identityForwardingServiceApiKey).to.equal('sk-svc');
      expect(sent.configuration.connectionId).to.equal(undefined);
    });

    it('maps an error answer that was not JSON, so the client gets its status and Retry-After', async () => {
      execute.resolves({ statusCode: 503, data: undefined, msg: 'Service Unavailable', headers: { 'retry-after': '5' } });
      const body = identityPreviewSchema.parse({
        body: { connectionId: 'conn-1', configuration: { identityForwardingEnabled: true } },
      }).body;
      const res = response();
      let passed: any;
      await previewIdentityForwarding(keyedStore({ [MODELS_PATH]: seed() }) as any, appConfig)(
        { body, headers: {} } as any,
        res as any,
        (error: unknown) => { passed = error; },
      );
      expect(res.body).to.equal(undefined);
      expect(passed.statusCode).to.equal(503);
      expect(passed.metadata.retryAfter).to.equal('5');
    });

    it('restores a redacted template before previewing', async () => {
      const models = seed();
      (models.llm[0]!.configuration as any).identityForwardingHeaderTemplates = {
        Authorization: 'Bearer static-secret',
      };
      const store = keyedStore({ [MODELS_PATH]: models });
      let sent: any;
      execute.callsFake(async function (this: { body: string }) {
        sent = JSON.parse(this.body);
        return { statusCode: 200, data: { success: true } };
      });
      await previewIdentityForwarding(store as any, appConfig)(
        {
          body: {
            connectionId: 'conn-1',
            workload: 'chat',
            configuration: { identityForwardingHeaderTemplates: { Authorization: '****************' } },
          },
          headers: {},
        } as any,
        response() as any,
        () => undefined,
      );
      expect(sent.configuration.identityForwardingHeaderTemplates).to.deep.equal({
        Authorization: 'Bearer static-secret',
      });
    });

    it('answers 404 for an unknown connection and calls nothing', async () => {
      const store = keyedStore({ [MODELS_PATH]: seed() });
      const res = response();
      await previewIdentityForwarding(store as any, appConfig)(
        { body: { connectionId: 'nope', workload: 'chat', configuration: {} }, headers: {} } as any,
        res as any,
        () => undefined,
      );
      expect(res.statusCode).to.equal(404);
      expect(execute.called).to.equal(false);
    });
  });
});
