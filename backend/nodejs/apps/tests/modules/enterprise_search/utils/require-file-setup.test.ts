import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as configUtil from '../../../../src/modules/configuration_manager/utils/util';
import { SetupRequiredError } from '../../../../src/libs/errors/setup-required.error';
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths';
import {
  requireChatModelForFiles,
  requireEmbeddingModel,
  requireFileSetup,
} from '../../../../src/modules/enterprise_search/utils/default-chat-model';

const noModels = () =>
  sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves(null);

const run = async (values: Record<string, string>) => {
  const next = sinon.spy();
  await requireFileSetup({
    get: async (key: string) => values[key] ?? null,
  } as never)({} as never, {} as never, next);
  return next.firstCall.args[0] as SetupRequiredError | undefined;
};

const BARE = JSON.stringify({ storageType: 'local' });
const SAVED = JSON.stringify({ storageType: 'local', local: '{}' });

describe('requireFileSetup', () => {
  afterEach(() => sinon.restore());

  it('asks for both while neither was chosen', async () => {
    noModels();
    const error = await run({ [configPaths.storageService]: BARE });
    expect(error).to.be.instanceOf(SetupRequiredError);
    expect(error?.publicDetails).to.deep.equal({
      missing: ['embedding', 'storage'],
    });
  });

  it('asks for nothing once both were chosen', async () => {
    sinon
      .stub(configUtil, 'readStoredAiModelsConfig')
      .resolves({ embedding: [{ provider: 'default' }] } as never);
    expect(await run({ [configPaths.storageService]: SAVED })).to.equal(undefined);
  });
});

describe('requireChatModelForFiles', () => {
  it('lets text and spreadsheet uploads through without reading the models', async () => {
    const get = sinon.spy();
    const next = sinon.spy();
    await requireChatModelForFiles({ get } as never)(
      { body: { fileBuffers: ['notes.txt', 'a.csv', 'a.tsv', 'a.xls', 'a.xlsx', 'a.xlsm'].map((originalname) => ({ originalname })) } } as never,
      {} as never,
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
          fileBuffers: [{ originalname: 'a.txt', filePath: 'a.png' }],
        },
      } as never,
      {} as never,
      next,
    );
    expect(next.firstCall.args[0]).to.be.instanceOf(SetupRequiredError);
  });
});

describe('requireEmbeddingModel', () => {
  afterEach(() => sinon.restore());

  const run = async (store: unknown) => {
    const next = sinon.spy();
    await requireEmbeddingModel(store as never)({} as never, {} as never, next);
    return next.firstCall.args[0] as SetupRequiredError | undefined;
  };
  const kv = (values: Record<string, string> = {}) => ({
    get: async (key: string) => values[key] ?? null,
  });

  it('asks for the embedding model alone, even while storage was never chosen either', async () => {
    noModels();
    const error = await run(kv({ [configPaths.storageService]: BARE }));
    expect(error).to.be.instanceOf(SetupRequiredError);
    expect(error?.publicDetails).to.deep.equal({ missing: ['embedding'] });
  });

  it('asks for nothing once an embedding model was chosen, whatever else is missing', async () => {
    sinon
      .stub(configUtil, 'readStoredAiModelsConfig')
      .resolves({ embedding: [{ provider: 'default' }] } as never);
    expect(await run(kv({ [configPaths.storageService]: BARE }))).to.equal(
      undefined,
    );
  });

  it('lets the request go on when the setting cannot be read, as the upload gate does', async () => {
    sinon
      .stub(configUtil, 'readStoredAiModelsConfig')
      .rejects(new Error('store down'));
    expect(await run(kv())).to.equal(undefined);
  });

  it('lets the request go on when there is no store to read', async () => {
    expect(await run(undefined)).to.equal(undefined);
  });
});
