/// <reference types="mocha" />
import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import { AddressInfo } from 'net';
import { Server } from 'http';

import { createOpenAICompatRouter } from '../../../src/modules/openai_compat/routes/openai_compat.routes';
import { setLabsFlagSettingsSource } from '../../../src/modules/configuration_manager/utils/labs-flag';

// Upload and copy routes ask a token up front for every KB scope their downstream KB calls need.

describe('openai_compat upload routes refuse a token missing a scope the handler needs', () => {
  // Nothing saved: the Labs switches read their defaults (on). Without a source they would take their safe value, off.
  before(() => setLabsFlagSettingsSource(() => ({ store: async () => ({ get: async () => null }) })));
  after(() => setLabsFlagSettingsSource());

  let api: Server;
  let base = '';

  before(async () => {
    const authenticate = (req: any, _res: any, next: any) => {
      const scopes = req.headers['x-scopes'];
      req.user =
        typeof scopes === 'string'
          ? { isOAuth: true, oauthScopes: scopes.split(' ') }
          : { isOAuth: false };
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

  after(() => api.close());

  const post = (path: string, body: unknown, scopes?: string) =>
    fetch(`${base}${path}`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(scopes === undefined ? {} : { 'x-scopes': scopes }),
      },
      body: JSON.stringify(body),
    });

  for (const scopes of ['kb:upload kb:write', 'kb:read kb:write', 'kb:upload kb:read']) {
    it(`POST /files refuses ${scopes}`, async () => {
      expect((await post('/files', {}, scopes)).status).to.equal(403);
    });
  }

  it('POST /files lets a token with kb:upload, kb:read and kb:write, and a session, reach the handler', async () => {
    // The handler answers 400 for the missing file, so every guard passed.
    expect((await post('/files', {}, 'kb:upload kb:read kb:write')).status).to.equal(400);
    expect((await post('/files', {})).status).to.equal(400);
  });

  for (const scopes of ['kb:upload kb:write', 'kb:read kb:write']) {
    it(`POST /vector_stores with file_ids refuses ${scopes}`, async () => {
      expect((await post('/vector_stores', { file_ids: ['bad'] }, scopes)).status).to.equal(403);
    });

    it(`POST /vector_stores without file_ids still lets ${scopes} through`, async () => {
      expect((await post('/vector_stores', {}, scopes)).status).to.not.equal(403);
      expect((await post('/vector_stores', { file_ids: [] }, scopes)).status).to.not.equal(403);
    });
  }

  it('POST /vector_stores with file_ids lets kb:upload, kb:read and kb:write reach the handler', async () => {
    // 400 from the handler: `bad` is not a file id we issued.
    expect(
      (await post('/vector_stores', { file_ids: ['bad'] }, 'kb:upload kb:read kb:write')).status,
    ).to.equal(400);
  });
});
