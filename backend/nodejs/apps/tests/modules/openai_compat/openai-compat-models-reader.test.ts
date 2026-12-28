/// <reference types="mocha" />
import { expect } from 'chai';
import express from 'express';
import { AddressInfo } from 'net';
import { Server } from 'http';

import { EncryptionService } from '../../../src/libs/encryptor/encryptor';
import { loadConfigurationManagerConfig } from '../../../src/modules/configuration_manager/config/config';
import { createOpenAICompatRouter } from '../../../src/modules/openai_compat/routes/openai_compat.routes';
import { setLabsFlagSettingsSource } from '../../../src/modules/configuration_manager/utils/labs-flag';

/** Where the router reads the AI models config: the stored key by default, or a reader bound in the container. */

describe('openai_compat models reader', () => {
  // Nothing saved: the Labs switches read their defaults (on). Without a source they would take their safe value, off.
  before(() => setLabsFlagSettingsSource(() => ({ store: async () => ({ get: async () => null }) })));
  after(() => setLabsFlagSettingsSource());

  const saved = { key: process.env.SECRET_KEY, alg: process.env.ALGORITHM };
  // The service is a process-wide singleton that keeps the first algorithm and key it was given;
  // another test may have left one behind, so it is reset around this file.
  const priorInstance = (EncryptionService as unknown as { instance?: unknown }).instance;
  let api: Server | undefined;

  before(() => {
    process.env.SECRET_KEY = 'models-reader-test-secret-7b1e44c09a3d25f8';
    process.env.ALGORITHM = 'aes-256-gcm';
    (EncryptionService as unknown as { instance?: unknown }).instance = undefined;
  });

  afterEach(() => {
    api?.close();
    api = undefined;
  });

  after(() => {
    (EncryptionService as unknown as { instance?: unknown }).instance = priorInstance;
    if (saved.key === undefined) delete process.env.SECRET_KEY;
    else process.env.SECRET_KEY = saved.key;
    if (saved.alg === undefined) delete process.env.ALGORITHM;
    else process.env.ALGORITHM = saved.alg;
  });

  const config = (model: string) => ({
    llm: [
      {
        modelKey: `k-${model}`,
        provider: 'openAICompatible',
        configuration: { model },
        isDefault: true,
      },
    ],
  });

  const stored = (model: string) => {
    const cfg = loadConfigurationManagerConfig();
    return EncryptionService.getInstance(cfg.algorithm, cfg.secretKey).encrypt(
      JSON.stringify(config(model)),
    );
  };

  async function modelIds(
    extra: Record<string, unknown>,
    storedValue: string | null,
  ): Promise<string[]> {
    const bindings: Record<string, unknown> = {
      AuthMiddleware: {
        authenticate: (req: any, _res: any, next: any) => {
          req.user = { orgId: 'o', userId: 'u' };
          next();
        },
      },
      KeyValueStoreService: { get: async () => storedValue },
      AppConfig: { esBackend: 'http://127.0.0.1:1', frontendUrl: 'https://app.test' },
      ...extra,
    };
    const container = {
      isBound: (id: string) => id in bindings,
      get: (id: string) => bindings[id],
    } as any;
    const app = express();
    app.use('/openai', createOpenAICompatRouter(container));
    api = await new Promise<Server>((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s));
    });
    const url = `http://127.0.0.1:${(api.address() as AddressInfo).port}/openai/models`;
    return ((await (await fetch(url)).json()) as any).data.map((m: any) => m.id);
  }

  it('reads the stored config when no reader is bound', async () => {
    expect(await modelIds({}, stored('stored-model'))).to.deep.equal(['stored-model']);
  });

  it('uses a bound reader instead of the stored config', async () => {
    const ids = await modelIds(
      { AiModelsReader: async () => config('bound-model') },
      stored('stored-model'),
    );
    expect(ids).to.deep.equal(['bound-model']);
  });
});
