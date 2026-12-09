import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import type { Request, Response } from 'express';
import { xssSanitizationMiddleware } from '../../../src/libs/middlewares/xss-sanitization.middleware';
import { OAuthScopeNames } from '../../../src/libs/enums/oauth-scopes.enum';
import { OAuthScopes } from '../../../src/modules/oauth_provider/config/scopes.config';
import { importPromptDocs } from '../../../src/libs/repositories/prompt/pg-import';
import { setPromptRepository, type PromptRepository } from '../../../src/libs/repositories/prompt';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { PromptLibraryFeature, requirePromptLibraryEnabled, setPromptLibrarySettingsSource } from '../../../src/modules/prompt_library/utils/prompt-library-feature';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import * as cmConfig from '../../../src/modules/configuration_manager/config/config';
import { createPromptSchema, listPromptsSchema, updatePromptSchema } from '../../../src/modules/prompt_library/validators/prompt.validators';
import * as util from '../../../src/modules/configuration_manager/utils/util';
import { PLATFORM_FEATURE_FLAGS } from '../../../src/modules/configuration_manager/constants/constants';
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service';
import { deletePrompt, updatePrompt } from '../../../src/modules/prompt_library/controller/prompt.controller';

const ID = 'a'.repeat(24);

/** What the app-wide markup filter does to one request. */
function filtered(method: string, path: string, body: Record<string, unknown>): { error: unknown; body: any } {
  const req = { method, path, body, query: {}, params: {} } as unknown as Request;
  let error: unknown;
  xssSanitizationMiddleware(req, {} as Response, (e?: unknown) => {
    error = e;
  });
  return { error, body: req.body };
}

describe('prompt library: the markup filter exemption', () => {
  const text = '  keep <id> and List<String>  ';

  for (const [method, path] of [
    ['POST', '/api/v1/prompt-library'],
    ['POST', '/api/v1/prompt-library/'],
    ['PATCH', `/api/v1/prompt-library/${ID}`],
  ] as const) {
    it(`passes content through untouched on ${method} ${path}`, () => {
      const r = filtered(method, path, { title: 't', content: text });
      expect(r.error).to.equal(undefined);
      expect(r.body.content).to.equal(text);
    });

    it(`still checks every other field on ${method} ${path}`, () => {
      expect(filtered(method, path, { title: '<b>x</b>', content: 'c' }).error).to.exist;
      expect(filtered(method, path, { content: 'c', extra: '<b>x</b>' }).error).to.exist;
      expect(filtered(method, path, { content: 'c', nested: { content: '<b>x</b>' } }).error).to.exist;
      expect(filtered(method, path, { content: ['<b>x</b>'] }).error).to.exist;
    });
  }

  for (const [method, path] of [
    ['PUT', '/api/v1/prompt-library'],
    ['PATCH', '/api/v1/prompt-library'],
    ['POST', `/api/v1/prompt-library/${ID}`],
    ['POST', `/api/v1/prompt-library/${ID}/publish`],
    ['PATCH', `/api/v1/prompt-library/${ID}/extra`],
    ['PATCH', '/api/v1/prompt-library/not-an-id'],
    ['POST', '/api/v1/prompt-library-other'],
    ['POST', '/api/v1/projects'],
    ['PATCH', `/api/v1/projects/${ID}`],
  ] as const) {
    it(`does not exempt ${method} ${path}`, () => {
      expect(filtered(method, path, { content: text }).error).to.exist;
    });
  }

  it('refuses content past the filter’s own length ceiling', () => {
    expect(filtered('POST', '/api/v1/prompt-library', { content: 'x'.repeat(100_001) }).error).to.exist;
  });
});

describe('prompt library: OAuth scopes', () => {
  it('defines both scopes, with consent', () => {
    for (const scope of [OAuthScopeNames.PROMPT_READ, OAuthScopeNames.PROMPT_WRITE]) {
      expect(OAuthScopes[scope]).to.include({ name: scope, requiresUserConsent: true });
    }
  });
});

describe('prompt library: refusing a write', () => {
  afterEach(() => {
    sinon.restore();
    setPromptRepository();
  });

  const run = async (handler: typeof updatePrompt, visible: boolean, isAdmin: boolean): Promise<{ error: any; writer: unknown }> => {
    let writer: unknown;
    setPromptRepository({
      update: async (_o: string, _i: string, w: unknown) => ((writer = w), null),
      delete: async (_o: string, _i: string, w: unknown) => ((writer = w), false),
      findVisible: async () => (visible ? ({ _id: ID } as never) : null),
    } as unknown as PromptRepository);
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(isAdmin);
    let error: unknown;
    await runWithOrgContext(makeOrgContext({ orgId: ID, userId: ID, kind: 'user', source: 'jwt' }), () =>
      handler(
        { user: { orgId: ID, userId: ID }, params: { promptId: ID }, body: { title: 't' } } as never,
        {} as Response,
        (e?: unknown) => {
          error = e;
        },
      ),
    );
    return { error, writer };
  };

  for (const [name, handler] of [['edit', updatePrompt], ['delete', deletePrompt]] as const) {
    it(`${name}: 403 for a prompt the caller can see, 404 for one they cannot`, async () => {
      expect((await run(handler, true, false)).error.statusCode).to.equal(403);
      sinon.restore();
      expect((await run(handler, false, false)).error.statusCode).to.equal(404);
    });

    it(`${name}: hands the repository the caller's admin standing`, async () => {
      expect((await run(handler, true, true)).writer).to.deep.equal({ userId: ID, isAdmin: true });
    });
  }
});

describe('prompt library: the move to PostgreSQL', () => {
  const doc = {
    _id: ID,
    orgId: 'b'.repeat(24),
    createdBy: 'c'.repeat(24),
    title: 't',
    content: 'body <x>',
    createdAt: '2026-01-02T03:04:05.000Z',
  };

  it('turns a document into a row, with defaults', async () => {
    const written: any[] = [];
    const tx = {
      async query(_sql: string, params: unknown[]) {
        const rows = JSON.parse(params[0] as string);
        written.push(...rows);
        return { rows: [], rowCount: rows.length };
      },
    } as never;
    const stats = await importPromptDocs(tx, 'prompts', [doc, { _id: ID, title: 'no owner' }]);
    expect(written).to.have.length(1);
    expect(written[0]).to.include({
      org_id: doc.orgId,
      id: ID,
      created_by: doc.createdBy,
      content: 'body <x>',
      visibility: 'private',
      updated_at: doc.createdAt,
    });
    expect(stats.inserted['content.prompts']).to.equal(1);
    expect(stats.skipped).to.have.length(1);
  });

  it('refuses another collection', async () => {
    const error = await importPromptDocs({} as never, 'projects', []).catch((e: Error) => e);
    expect((error as Error).message).to.match(/does not import/);
  });
});

describe('prompt library: the Labs flag', () => {
  afterEach(() => {
    sinon.restore();
    setPromptLibrarySettingsSource();
  });

  const settings = (featureFlags: Record<string, boolean>): void => {
    setPromptLibrarySettingsSource(() => ({ store: async () => ({ get: async () => null }) as never }));
    sinon.stub(util, 'getPlatformSettingsFromStore').resolves({ fileUploadMaxSizeBytes: 1, featureFlags });
  };

  it('is registered for Labs, off by default', () => {
    expect(PLATFORM_FEATURE_FLAGS.find((f) => f.key === 'ENABLE_PROMPT_LIBRARY')).to.include({ defaultEnabled: false });
  });

  it('is on only when the saved setting says so', async () => {
    settings({ ENABLE_PROMPT_LIBRARY: true });
    expect(await PromptLibraryFeature.isEnabled()).to.equal(true);
    sinon.restore();
    settings({});
    expect(await PromptLibraryFeature.isEnabled()).to.equal(false);
  });

  it('is off while no store can be read, or when reading it fails', async () => {
    setPromptLibrarySettingsSource(() => null);
    expect(await PromptLibraryFeature.isEnabled()).to.equal(false);
    setPromptLibrarySettingsSource(() => ({ store: async () => Promise.reject(new Error('down')) }));
    expect(await PromptLibraryFeature.isEnabled()).to.equal(false);
  });

  it('reads the platform settings document by default, and is off while its store is not connected', async () => {
    const store = { isConnected: () => false, get: async () => null };
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({} as never);
    sinon.stub(KeyValueStoreService, 'getInstance').returns(store as never);
    expect(await PromptLibraryFeature.isEnabled()).to.equal(false);
    store.isConnected = () => true;
    const read = sinon.stub(util, 'getPlatformSettingsFromStore').resolves({ fileUploadMaxSizeBytes: 1, featureFlags: { ENABLE_PROMPT_LIBRARY: true } });
    expect(await PromptLibraryFeature.isEnabled()).to.equal(true);
    expect(read.firstCall.args[0]).to.equal(store);
  });

  it('lets a request through only while the flag is on', async () => {
    const run = async (): Promise<unknown> => {
      let passed: unknown = 'not called';
      await requirePromptLibraryEnabled({} as Request, {} as Response, (e?: unknown) => {
        passed = e;
      });
      return passed;
    };
    const on = sinon.stub(PromptLibraryFeature, 'isEnabled').resolves(true);
    expect(await run()).to.equal(undefined);
    on.resolves(false);
    expect(await run()).to.include({ statusCode: 403 });
  });
});

describe('prompt library: what a write may carry', () => {
  const ok = (schema: { safeParse(v: unknown): { success: boolean } }, body: unknown, params?: unknown) =>
    schema.safeParse({ body, ...(params ? { params } : {}) }).success;

  it('keeps the text as typed but refuses blank text and the null character', () => {
    const nul = String.fromCharCode(0);
    expect(ok(createPromptSchema, { title: ' t ', content: '  indented\n' })).to.equal(true);
    expect(ok(createPromptSchema, { title: 't', content: '   ' })).to.equal(false);
    expect(ok(createPromptSchema, { title: `a${nul}b`, content: 'c' })).to.equal(false);
    expect(ok(createPromptSchema, { title: 't', content: `a${nul}b` })).to.equal(false);
  });

  it('refuses the null character in a search too, which PostgreSQL cannot compare', () => {
    expect(listPromptsSchema.safeParse({ query: { search: `a${String.fromCharCode(0)}b` } }).success).to.equal(false);
    expect(listPromptsSchema.safeParse({ query: { search: 'ab' } }).success).to.equal(true);
  });

  it('needs something to change on an edit', () => {
    expect(ok(updatePromptSchema, {}, { promptId: ID })).to.equal(false);
    expect(ok(updatePromptSchema, { title: 'x' }, { promptId: ID })).to.equal(true);
  });
});
