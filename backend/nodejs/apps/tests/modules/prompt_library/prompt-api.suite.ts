/**
 * The prompt library over HTTP: the real router, validators, admin check and app-wide markup filter, in front of whatever
 * repository the caller selected. Only sign-in and the admin lookup are stood in for.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import express, { NextFunction, Request, Response } from 'express';
import type { Server } from 'http';
import type { AddressInfo } from 'net';
import { Container } from 'inversify';
import { createPromptLibraryRouter } from '../../../src/modules/prompt_library/routes/prompt.routes';
import { xssSanitizationMiddleware } from '../../../src/libs/middlewares/xss-sanitization.middleware';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { PromptLibraryFeature } from '../../../src/modules/prompt_library/utils/prompt-library-feature';
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service';

export function describePromptApi(fx: () => { newId(): string }): void {
  describe('prompt library API', () => {
    let server: Server;
    let base: string;
    let orgId: string;
    let owner: string;
    let other: string;
    let admin: string;
    let admin2: string;
    const admins = new Set<string>();
    let flag: sinon.SinonStub;

    before((done) => {
      const container = new Container();
      container.bind('AuthMiddleware').toConstantValue({
        // `x-user` and `x-org` stand in for a verified session
        authenticate: (req: Request, _res: Response, next: NextFunction) => {
          const userId = req.header('x-user');
          if (!userId) return next(Object.assign(new Error('Unauthorized'), { statusCode: 401 }));
          const orgId = req.header('x-org') as string;
          (req as unknown as { user: object }).user = { userId, orgId };
          return runWithOrgContext(makeOrgContext({ orgId, userId, kind: 'user', source: 'jwt' }), next);
        },
      });
      const app = express();
      app.use(express.json());
      app.use(xssSanitizationMiddleware);
      app.use('/api/v1/prompt-library', createPromptLibraryRouter(container));
      // Express knows an error handler by its four parameters
      // eslint-disable-next-line @typescript-eslint/no-unused-vars
      app.use((err: { statusCode?: number; message: string }, _req: Request, res: Response, _next: NextFunction) => {
        res.status(err.statusCode ?? 500).json({ message: err.message });
      });
      server = app.listen(0, () => {
        base = `http://127.0.0.1:${String((server.address() as AddressInfo).port)}/api/v1/prompt-library`;
        done();
      });
    });
    after((done) => {
      server.close(() => done());
    });

    beforeEach(() => {
      [orgId, owner, other, admin, admin2] = [fx().newId(), fx().newId(), fx().newId(), fx().newId(), fx().newId()];
      admins.clear();
      admins.add(admin).add(admin2);
      flag = sinon.stub(PromptLibraryFeature, 'isEnabled').resolves(true);
      sinon.stub(userAdminService, 'isUserOrgAdmin').callsFake(async (userId: string) => admins.has(userId));
    });
    afterEach(() => sinon.restore());

    async function call(user: string | null, method: string, path: string, body?: unknown, org = orgId): Promise<{ status: number; body: any }> {
      const res = await fetch(`${base}${path}`, {
        method,
        headers: { 'content-type': 'application/json', 'x-org': org, ...(user ? { 'x-user': user } : {}) },
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
      });
      const text = await res.text();
      return { status: res.status, body: text ? JSON.parse(text) : undefined };
    }

    const save = async (user: string, title = 'Title', content = 'Text'): Promise<string> => {
      const r = await call(user, 'POST', '', { title, content });
      expect(r.status, JSON.stringify(r.body)).to.equal(201);
      return r.body.prompt._id as string;
    };
    const publish = async (id: string, user = admin): Promise<void> => {
      expect((await call(user, 'POST', `/${id}/publish`)).status).to.equal(200);
    };

    it('refuses every route while the Labs flag is off, and changes nothing', async () => {
      const id = await save(admin);
      flag.resolves(false);
      const calls: Array<[string, string, unknown?]> = [
        ['GET', ''],
        ['POST', '', { title: 't', content: 'c' }],
        ['PATCH', `/${id}`, { title: 'x' }],
        ['DELETE', `/${id}`],
        ['POST', `/${id}/publish`],
        ['POST', `/${id}/unpublish`],
      ];
      for (const [method, path, body] of calls) {
        const r = await call(admin, method, path, body);
        expect(r.status, `${method} ${path}`).to.equal(403);
        expect(r.body.message).to.match(/turned off/);
      }
      flag.resolves(true);
      const kept = await call(admin, 'GET', '');
      expect(kept.body.prompts).to.have.length(1);
      expect(kept.body.prompts[0]).to.include({ _id: id, title: 'Title', visibility: 'private' });
    });

    it('refuses a caller who is not signed in', async () => {
      expect((await call(null, 'GET', '')).status).to.equal(401);
      expect((await call(null, 'POST', '', { title: 't', content: 'c' })).status).to.equal(401);
    });

    it('saves a private prompt owned by the caller and lists it', async () => {
      const r = await call(owner, 'POST', '', { title: '  Padded  ', content: '  indented\n' });
      expect(r.status).to.equal(201);
      expect(r.body.prompt).to.include({ title: 'Padded', content: '  indented\n', visibility: 'private', createdBy: owner, orgId });
      const list = await call(owner, 'GET', '');
      expect(list.body.pagination).to.deep.equal({ page: 1, limit: 20, totalCount: 1, totalPages: 1 });
      expect(list.body.prompts[0]._id).to.equal(r.body.prompt._id);
    });

    it('refuses owner, organisation and visibility from the body', async () => {
      for (const extra of [{ visibility: 'org' }, { createdBy: other }, { orgId: fx().newId() }]) {
        const r = await call(owner, 'POST', '', { title: 't', content: 'c', ...extra });
        expect(r.status, JSON.stringify(extra)).to.equal(400);
        const id = await save(owner);
        expect((await call(owner, 'PATCH', `/${id}`, { title: 't2', ...extra })).status).to.equal(400);
      }
      expect((await call(other, 'GET', '?scope=org')).body.pagination.totalCount).to.equal(0);
    });

    it('validates input and its limits', async () => {
      const bad: unknown[] = [
        {},
        { title: 't' },
        { content: 'c' },
        { title: '   ', content: 'c' },
        { title: 't', content: ' \n ' },
        { title: 'x'.repeat(121), content: 'c' },
        { title: 't', content: 'x'.repeat(10_001) },
        { title: 't', content: 'a\u0000b' },
        { title: 'a\u0000b', content: 'c' },
        { title: 5, content: 'c' },
        { title: 't', content: ['c'] },
      ];
      for (const body of bad) {
        expect((await call(owner, 'POST', '', body)).status, JSON.stringify(body).slice(0, 60)).to.equal(400);
      }
      await save(owner, 'x'.repeat(120), 'x'.repeat(10_000));
      const id = await save(owner);
      expect((await call(owner, 'PATCH', `/${id}`, {})).status).to.equal(400);
      expect((await call(owner, 'PATCH', '/not-an-id', { title: 't' })).status).to.equal(400);
      for (const q of ['?scope=all', '?limit=101', '?limit=0', '?page=0', '?extra=1']) {
        expect((await call(owner, 'GET', q)).status, q).to.equal(400);
      }
    });

    it('stores angle brackets in content exactly, on create and on edit, but not in the title', async () => {
      const text = 'Explain List<String> and cite <id> <script>alert(1)</script> onclick=x';
      const id = await save(owner, 'Generics', text);
      expect((await call(owner, 'GET', '')).body.prompts[0].content).to.equal(text);
      const edit = await call(owner, 'PATCH', `/${id}`, { content: `${text} <b>` });
      expect(edit.status).to.equal(200);
      expect(edit.body.prompt.content).to.equal(`${text} <b>`);
      expect((await call(owner, 'POST', '', { title: '<b>x</b>', content: 'c' })).status).to.equal(400);
      expect((await call(owner, 'PATCH', `/${id}`, { title: '<img src=x>' })).status).to.equal(400);
      expect((await call(owner, 'POST', '', { title: 't', content: 'c', note: '<b>x</b>' })).status).to.equal(400);
      expect((await call(owner, 'GET', '?search=%3Cscript%3E')).status).to.equal(400);
    });

    it('follows the permission table for a private prompt', async () => {
      const id = await save(owner);
      for (const user of [other, admin]) {
        expect((await call(user, 'PATCH', `/${id}`, { title: 'x' })).status).to.equal(404);
        expect((await call(user, 'DELETE', `/${id}`)).status).to.equal(404);
        expect((await call(user, 'GET', '')).body.prompts).to.deep.equal([]);
      }
      expect((await call(admin, 'POST', `/${id}/publish`)).status).to.equal(404);
      expect((await call(admin, 'POST', `/${id}/unpublish`)).status).to.equal(404);
      expect((await call(owner, 'PATCH', `/${id}`, { title: 'mine' })).status).to.equal(200);
      expect((await call(owner, 'DELETE', `/${id}`)).status).to.equal(204);
      expect((await call(owner, 'DELETE', `/${id}`)).status).to.equal(404);
    });

    it('lets only an admin publish or unpublish, and only their own prompt', async () => {
      const mine = await save(owner);
      expect((await call(owner, 'POST', `/${mine}/publish`)).status).to.equal(403);
      expect((await call(owner, 'POST', `/${mine}/unpublish`)).status).to.equal(403);
      const id = await save(admin);
      await publish(id);
      const refused = await call(admin2, 'POST', `/${id}/publish`);
      expect(refused.status).to.equal(403);
      expect(refused.body.message).to.match(/only your own/i);
      expect((await call(other, 'POST', `/${id}/unpublish`)).status).to.equal(403);
    });

    it('follows the permission table for a published prompt', async () => {
      const id = await save(admin, 'Shared', 'for all');
      await publish(id);
      expect((await call(other, 'GET', '?scope=org')).body.prompts[0]).to.include({ _id: id, content: 'for all' });
      expect((await call(other, 'PATCH', `/${id}`, { title: 'no' })).status).to.equal(403);
      expect((await call(other, 'DELETE', `/${id}`)).status).to.equal(403);
      expect((await call(admin2, 'PATCH', `/${id}`, { title: 'by admin2' })).status).to.equal(200);

      admins.delete(admin); // the creator stops being an admin
      expect((await call(admin, 'PATCH', `/${id}`, { title: 'no' })).status).to.equal(403);
      expect((await call(admin, 'DELETE', `/${id}`)).status).to.equal(403);
      expect((await call(admin2, 'DELETE', `/${id}`)).status).to.equal(204);
    });

    it('returns a prompt to its creator on unpublish, and repeating it is harmless', async () => {
      const id = await save(admin);
      await publish(id);
      const off = await call(admin2, 'POST', `/${id}/unpublish`);
      expect(off.body.prompt).to.include({ visibility: 'private', createdBy: admin });
      expect((await call(other, 'GET', '?scope=org')).body.prompts).to.deep.equal([]);
      expect((await call(admin2, 'POST', `/${id}/unpublish`)).status).to.equal(404);
      expect((await call(admin, 'POST', `/${id}/unpublish`)).status).to.equal(200);
    });

    it('never crosses organisations', async () => {
      const id = await save(admin);
      await publish(id);
      const elsewhere = fx().newId();
      expect((await call(admin2, 'GET', '?scope=org', undefined, elsewhere)).body.prompts).to.deep.equal([]);
      expect((await call(admin2, 'PATCH', `/${id}`, { title: 'x' }, elsewhere)).status).to.equal(404);
      expect((await call(admin2, 'DELETE', `/${id}`, undefined, elsewhere)).status).to.equal(404);
      expect((await call(admin2, 'POST', `/${id}/unpublish`, undefined, elsewhere)).status).to.equal(404);
    });
  });
}
