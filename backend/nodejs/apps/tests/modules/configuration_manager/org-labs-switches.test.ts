/**
 * Two Labs switches for features people already use, both on unless an admin turns them off: the OpenAI-compatible
 * API and people choosing a reasoning effort. Off, every /api/v1/openai request is refused and a chat request's
 * reasoning effort is ignored; on, or while the settings cannot be read, everything works as before.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import express from 'express';
import { AddressInfo } from 'net';
import { Server } from 'http';
import * as cmConfig from '../../../src/modules/configuration_manager/config/config';
import * as encryptorModule from '../../../src/libs/encryptor/encryptor';
import { PLATFORM_FEATURE_FLAGS } from '../../../src/modules/configuration_manager/constants/constants';
import {
  isLabsFlagOn,
  reasoningEffortChoice,
  requireLabsFlag,
  scheduleReasoningEffortChoice,
  setLabsFlagSettingsSource,
} from '../../../src/modules/configuration_manager/utils/labs-flag';
import {
  createOpenAICompatRouter,
  OPENAI_COMPATIBLE_API_DISABLED_MESSAGE,
} from '../../../src/modules/openai_compat/routes/openai_compat.routes';
import { ForbiddenError } from '../../../src/libs/errors/http.errors';

const OPENAI = 'ENABLE_OPENAI_COMPATIBLE_API';
const REASONING = 'ENABLE_REASONING_EFFORT_CHOICE';

/** Reads the settings document `stored` (null: never saved), as the Labs page saved it. */
const settingsSource = (stored: Record<string, unknown> | null) => () => ({
  store: async () => ({
    get: async <T>() =>
      (stored === null ? null : `encrypted:${JSON.stringify(stored)}`) as T,
  }),
});

const savedWith = (featureFlags: Record<string, boolean>) =>
  settingsSource({ featureFlagsVersion: 2, featureFlags });

describe('Labs switches for the OpenAI-compatible API and the reasoning effort choice', () => {
  beforeEach(() => {
    sinon
      .stub(cmConfig, 'loadConfigurationManagerConfig')
      .returns({ algorithm: 'aes-256-gcm', secretKey: 'a'.repeat(64) } as never);
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (value: string) => `encrypted:${value}`,
      decrypt: (value: string) => value.replace('encrypted:', ''),
    } as never);
  });
  afterEach(() => {
    setLabsFlagSettingsSource();
    sinon.restore();
  });

  describe('the flags', () => {
    for (const key of [OPENAI, REASONING]) {
      it(`${key} is listed in Labs and on by default`, () => {
        const flag = PLATFORM_FEATURE_FLAGS.find((f) => f.key === key);
        expect(flag?.defaultEnabled).to.equal(true);
        expect(flag?.hidden).to.not.equal(true);
      });
    }

    it('reads on when nothing was ever saved', async () => {
      setLabsFlagSettingsSource(settingsSource(null));
      expect(await isLabsFlagOn(OPENAI, true)).to.equal(true);
      expect(await isLabsFlagOn(REASONING, true)).to.equal(true);
    });

    it("reads an admin's off", async () => {
      setLabsFlagSettingsSource(savedWith({ [OPENAI]: false }));
      expect(await isLabsFlagOn(OPENAI, true)).to.equal(false);
      expect(await isLabsFlagOn(REASONING, true)).to.equal(true);
    });

    it('answers whenUnreadable while no store can be read, or the read fails', async () => {
      setLabsFlagSettingsSource(() => null);
      expect(await isLabsFlagOn(OPENAI, true)).to.equal(true);
      setLabsFlagSettingsSource(() => ({
        store: async () => ({
          get: async () => {
            throw new Error('store down');
          },
        }),
      }));
      expect(await isLabsFlagOn(OPENAI, true)).to.equal(true);
      expect(await isLabsFlagOn(OPENAI, false)).to.equal(false);
    });

    it('the guard passes while on and refuses with 403 while off', async () => {
      const guard = requireLabsFlag(OPENAI, 'off', true);
      setLabsFlagSettingsSource(settingsSource(null));
      const passed = sinon.spy();
      await guard({} as never, {} as never, passed);
      expect(passed.calledOnceWithExactly()).to.equal(true);

      setLabsFlagSettingsSource(savedWith({ [OPENAI]: false }));
      const refused = sinon.spy();
      await guard({} as never, {} as never, refused);
      const error = refused.firstCall.args[0];
      expect(error).to.be.instanceOf(ForbiddenError);
      expect(error.message).to.equal('off');
    });
  });

  describe('the reasoning effort choice', () => {
    const send = async (body: unknown) => {
      const req = { body } as never as { body: Record<string, unknown> };
      const next = sinon.spy();
      await reasoningEffortChoice(req as never, {} as never, next);
      expect(next.calledOnceWithExactly()).to.equal(true);
      return req.body;
    };

    it("keeps the person's reasoning effort while the choice is on, or nothing was saved", async () => {
      setLabsFlagSettingsSource(settingsSource(null));
      expect(await send({ query: 'hi', reasoningEffort: 'high' })).to.deep.equal({ query: 'hi', reasoningEffort: 'high' });
    });

    it('drops it, and nothing else, while an admin turned the choice off', async () => {
      setLabsFlagSettingsSource(savedWith({ [REASONING]: false }));
      expect(await send({ query: 'hi', reasoningEffort: 'high', modelKey: 'm1' })).to.deep.equal({ query: 'hi', modelKey: 'm1' });
    });

    it('keeps it when the settings cannot be read', async () => {
      setLabsFlagSettingsSource(() => null);
      expect(await send({ reasoningEffort: 'low' })).to.deep.equal({ reasoningEffort: 'low' });
    });

    it('leaves a request without one, or without a body, alone and reads no settings', async () => {
      let reads = 0;
      setLabsFlagSettingsSource(() => {
        reads += 1;
        return null;
      });
      expect(await send({ query: 'hi' })).to.deep.equal({ query: 'hi' });
      expect(await send(undefined)).to.equal(undefined);
      expect(reads).to.equal(0);
    });
  });

  describe("a new schedule's reasoning effort", () => {
    const create = async (body: unknown) => {
      const req = { body } as never as { body: unknown };
      const next = sinon.spy();
      await scheduleReasoningEffortChoice(req as never, {} as never, next);
      expect(next.calledOnceWithExactly()).to.equal(true);
      return req.body;
    };

    it('drops it from the schedule input while the choice is off, and keeps everything else', async () => {
      setLabsFlagSettingsSource(savedWith({ [REASONING]: false }));
      expect(await create({ name: 's', input: { query: 'q', reasoningEffort: 'max', modelKey: 'm1' } })).to.deep.equal({
        name: 's',
        input: { query: 'q', modelKey: 'm1' },
      });
    });

    it('keeps it while the choice is on, and leaves a body without an input alone', async () => {
      setLabsFlagSettingsSource(settingsSource(null));
      expect(await create({ input: { query: 'q', reasoningEffort: 'low' } })).to.deep.equal({
        input: { query: 'q', reasoningEffort: 'low' },
      });
      setLabsFlagSettingsSource(savedWith({ [REASONING]: false }));
      expect(await create({ name: 's', reasoningEffort: 'low' })).to.deep.equal({ name: 's', reasoningEffort: 'low' });
      expect(await create({ input: 'not an object' })).to.deep.equal({ input: 'not an object' });
    });
  });

  describe('the OpenAI-compatible API', () => {
    let api: Server;
    let base = '';
    let signIns = 0;

    beforeEach(async () => {
      signIns = 0;
      const authenticate = (req: any, _res: any, next: any) => {
        signIns += 1;
        if (req.headers['x-signed-out']) {
          next(Object.assign(new Error('No token provided'), { statusCode: 401 }));
          return;
        }
        req.user = { isOAuth: false };
        next();
      };
      const container: any = {
        isBound: () => false,
        get: (key: string) =>
          key === 'AuthMiddleware'
            ? { authenticate }
            : key === 'AppConfig'
              ? { esBackend: 'http://127.0.0.1:9' }
              : {},
      };
      const app = express();
      app.use(express.json());
      app.use(createOpenAICompatRouter(container));
      // eslint-disable-next-line @typescript-eslint/no-unused-vars -- Express treats only a four-parameter handler as an error handler
      app.use((err: any, _req: any, res: any, _next: any) => {
        res.status(err.statusCode ?? 500).json({ message: err.message });
      });
      api = await new Promise<Server>((r) => {
        const s = app.listen(0, '127.0.0.1', () => r(s));
      });
      base = `http://127.0.0.1:${(api.address() as AddressInfo).port}`;
    });
    afterEach(() => api.close());

    const routes: Array<[string, string]> = [
      ['POST', '/chat/completions'],
      ['POST', '/responses'],
      ['GET', '/files'],
      ['POST', '/files'],
      ['GET', '/vector_stores'],
      ['GET', '/organization/projects'],
    ];
    const call = (method: string, path: string, headers: Record<string, string> = {}) =>
      fetch(`${base}${path}`, {
        method,
        headers: { 'Content-Type': 'application/json', ...headers },
        ...(method === 'POST' ? { body: '{}' } : {}),
      });

    for (const [method, path] of routes) {
      it(`${method} ${path} is refused with 403 while the switch is off`, async () => {
        setLabsFlagSettingsSource(savedWith({ [OPENAI]: false }));
        const response = await call(method, path);
        expect(response.status).to.equal(403);
        expect((await response.json()).message).to.equal(OPENAI_COMPATIBLE_API_DISABLED_MESSAGE);
      });

      it(`${method} ${path} gets past the switch while it is on`, async () => {
        setLabsFlagSettingsSource(settingsSource(null));
        expect((await call(method, path)).status).to.not.equal(403);
      });
    }

    it('signs the caller in once per request, and a signed-out caller still gets 401, not the switch', async () => {
      setLabsFlagSettingsSource(savedWith({ [OPENAI]: false }));
      expect((await call('GET', '/files', { 'x-signed-out': '1' })).status).to.equal(401);
      expect(signIns).to.equal(1);
    });
  });
});
