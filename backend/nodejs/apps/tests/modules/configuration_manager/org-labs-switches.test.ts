/**
 * Two Labs switches for features people already use, both on unless an admin turns them off: Temporary chats and the
 * OpenAI-compatible API. Off, new temporary chats and every /api/v1/openai request are refused; on, or while the
 * settings cannot be read, everything works as before.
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
  requireLabsFlag,
  setLabsFlagSettingsSource,
} from '../../../src/modules/configuration_manager/utils/labs-flag';
import * as extensions from '../../../src/modules/enterprise_search/services/conversation/conversation-extensions';
import {
  createFirstTurn,
  TEMPORARY_CHAT_DISABLED_MESSAGE,
} from '../../../src/modules/enterprise_search/utils/first-turn';
import {
  createOpenAICompatRouter,
  OPENAI_COMPATIBLE_API_DISABLED_MESSAGE,
} from '../../../src/modules/openai_compat/routes/openai_compat.routes';
import { ForbiddenError } from '../../../src/libs/errors/http.errors';

const TEMPORARY = 'ENABLE_TEMPORARY_CHAT';
const OPENAI = 'ENABLE_OPENAI_COMPATIBLE_API';

/** Reads the settings document `stored` (null: never saved), as the Labs page saved it. */
const settingsSource = (stored: Record<string, unknown> | null) => () => ({
  store: async () => ({
    get: async <T>() =>
      (stored === null ? null : `encrypted:${JSON.stringify(stored)}`) as T,
  }),
});

const savedWith = (featureFlags: Record<string, boolean>) =>
  settingsSource({ featureFlagsVersion: 2, featureFlags });

describe('Labs switches for temporary chats and the OpenAI-compatible API', () => {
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
    for (const key of [TEMPORARY, OPENAI]) {
      it(`${key} is listed in Labs and on by default`, () => {
        const flag = PLATFORM_FEATURE_FLAGS.find((f) => f.key === key);
        expect(flag?.defaultEnabled).to.equal(true);
        expect(flag?.hidden).to.not.equal(true);
      });
    }

    it('reads on when nothing was ever saved', async () => {
      setLabsFlagSettingsSource(settingsSource(null));
      expect(await isLabsFlagOn(TEMPORARY, true)).to.equal(true);
      expect(await isLabsFlagOn(OPENAI, true)).to.equal(true);
    });

    it("reads an admin's off", async () => {
      setLabsFlagSettingsSource(savedWith({ [TEMPORARY]: false }));
      expect(await isLabsFlagOn(TEMPORARY, true)).to.equal(false);
      expect(await isLabsFlagOn(OPENAI, true)).to.equal(true);
    });

    it('answers whenUnreadable while no store can be read, or the read fails', async () => {
      setLabsFlagSettingsSource(() => null);
      expect(await isLabsFlagOn(TEMPORARY, true)).to.equal(true);
      setLabsFlagSettingsSource(() => ({
        store: async () => ({
          get: async () => {
            throw new Error('store down');
          },
        }),
      }));
      expect(await isLabsFlagOn(TEMPORARY, true)).to.equal(true);
      expect(await isLabsFlagOn(TEMPORARY, false)).to.equal(false);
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

  describe('starting a chat', () => {
    let created: sinon.SinonStub;
    beforeEach(() => {
      created = sinon.stub().resolves({ conversation: { _id: 'c1' } });
      sinon
        .stub(extensions, 'conversationExtensions')
        .returns({ turns: { createFirstTurn: created } } as never);
    });

    const start = (kind: 'assistant' | 'agent', body: Record<string, unknown>) =>
      createFirstTurn({
        target: kind === 'agent' ? { kind, agentKey: 'a1' } : { kind },
        body,
      } as never);

    it('starts a temporary chat while the switch is on', async () => {
      setLabsFlagSettingsSource(settingsSource(null));
      await start('assistant', { query: 'hi', temporary: true });
      expect(created.calledOnce).to.equal(true);
    });

    it('refuses a new temporary chat while the switch is off, and creates nothing', async () => {
      setLabsFlagSettingsSource(savedWith({ [TEMPORARY]: false }));
      let caught: unknown;
      try {
        await start('assistant', { query: 'hi', temporary: true });
      } catch (error) {
        caught = error;
      }
      expect(caught).to.be.instanceOf(ForbiddenError);
      expect((caught as Error).message).to.equal(TEMPORARY_CHAT_DISABLED_MESSAGE);
      expect(created.called).to.equal(false);
    });

    it('still starts ordinary chats and agent chats while the switch is off', async () => {
      setLabsFlagSettingsSource(savedWith({ [TEMPORARY]: false }));
      await start('assistant', { query: 'hi' });
      await start('assistant', { query: 'hi', temporary: false });
      // An agent chat never was temporary, whatever the body says.
      await start('agent', { query: 'hi', temporary: true });
      expect(created.callCount).to.equal(3);
    });

    it('starts a temporary chat when the settings cannot be read', async () => {
      setLabsFlagSettingsSource(() => null);
      await start('assistant', { query: 'hi', temporary: true });
      expect(created.calledOnce).to.equal(true);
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
