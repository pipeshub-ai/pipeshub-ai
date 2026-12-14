import 'reflect-metadata';
import { expect } from 'chai';
import { Request, Response } from 'express';
import sinon from 'sinon';
import * as configUtil from '../../../../src/modules/configuration_manager/utils/util';
import { SetupRequiredError } from '../../../../src/libs/errors/setup-required.error';
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths';
import {
  requireChatModelForFiles,
  requireFileSetup,
} from '../../../../src/modules/enterprise_search/utils/default-chat-model';

const noModels = () =>
  sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves(null);

const run = async (values: Record<string, string>) => {
  const next = sinon.spy();
  await requireFileSetup({
    get: async (key: string) => values[key] ?? null,
  } as never)({} as Request, {} as Response, next);
  return next.firstCall.args[0] as SetupRequiredError | undefined;
};

const PENDING = JSON.stringify({ storageType: 'local', confirmPending: true });

describe('requireFileSetup', () => {
  beforeEach(noModels);
  afterEach(() => sinon.restore());

  it('asks a new install for both', async () => {
    const error = await run({
      [configPaths.storageService]: PENDING,
      [configPaths.freshInstall]: 'true',
    });
    expect(error).to.be.instanceOf(SetupRequiredError);
    expect(error?.publicDetails).to.deep.equal({
      missing: ['embedding', 'storage'],
    });
  });

  it('asks an upgraded install for nothing', async () => {
    const error = await run({
      [configPaths.storageService]: JSON.stringify({ storageType: 'local' }),
    });
    expect(error).to.equal(undefined);
  });
});

describe('requireChatModelForFiles', () => {
  it('lets a text upload through without reading the models', () => {
    const get = sinon.spy();
    const next = sinon.spy();
    requireChatModelForFiles({ get } as never)(
      { body: { fileBuffers: [{ originalname: 'notes.txt' }] } } as Request,
      {} as Response,
      next,
    );
    expect(next.calledOnceWithExactly()).to.equal(true);
    expect(get.called).to.equal(false);
  });
});

describe('requireChatModelForFiles with a renamed upload', () => {
  beforeEach(noModels);
  afterEach(() => sinon.restore());

  it('judges the name the file is stored under, not only the part name', async () => {
    const next = sinon.spy();
    await requireChatModelForFiles({ get: async () => null } as never)(
      {
        body: {
          fileBuffers: [{ originalname: 'a.txt', filePath: 'a.csv' }],
        },
      } as Request,
      {} as Response,
      next,
    );
    expect(next.firstCall.args[0]).to.be.instanceOf(SetupRequiredError);
  });
});
