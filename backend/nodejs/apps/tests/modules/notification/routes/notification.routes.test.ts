/// <reference types="mocha" />
import 'reflect-metadata';
import express from 'express';
import type { Server } from 'http';
import { expect } from 'chai';
import sinon from 'sinon';
import { Container } from 'inversify';
import mongoose from 'mongoose';
import { createNotificationRouter } from '../../../../src/modules/notification/routes/notification.routes';
import {
  INotificationContextResolver,
  NOTIFICATION_CONTEXT_RESOLVER,
} from '../../../../src/modules/notification/controllers/notification.controller';
import { AuthMiddleware } from '../../../../src/libs/middlewares/auth.middleware';
import { Notifications } from '../../../../src/modules/notification/schema/notification.schema';
import { encodeCursor } from '../../../../src/modules/notification/utils/notification-api.utils';

// Mimics the subset of Mongo query semantics buildRetentionFilter relies on
// ($ne, $gte, plain equality) so tests can assert that mismatched docs are
// actually excluded, not just that the filter object has the right shape.
function matchesFilter(
  doc: Record<string, unknown>,
  filter: Record<string, unknown>,
): boolean {
  return Object.entries(filter).every(([key, condition]) => {
    const value = doc[key];
    const isPlainOperatorObject =
      condition !== null &&
      typeof condition === 'object' &&
      !(condition instanceof Date) &&
      !(condition instanceof mongoose.Types.ObjectId);
    if (isPlainOperatorObject) {
      if ('$not' in condition) {
        const pattern = (condition as { $not: unknown }).$not;
        return !(pattern instanceof RegExp && pattern.test(String(value)));
      }
      if ('$ne' in condition) {
        return String(value) !== String((condition as { $ne: unknown }).$ne);
      }
      if ('$gte' in condition) {
        return (value as Date) >= (condition as { $gte: Date }).$gte;
      }
      return true;
    }
    return String(value) === String(condition);
  });
}

interface FakeNotificationsFindQuery {
  sort: sinon.SinonStub;
  limit: sinon.SinonStub;
  lean: sinon.SinonStub;
}

// Mongoose's real Model.find overloads don't line up with this simplified
// mock, so the cast is isolated to the stub itself; the callback below stays
// fully typed (no any).
function stubNotificationsFind(
  callsFake: (filter: Record<string, unknown>) => FakeNotificationsFindQuery,
): sinon.SinonStub<[filter: Record<string, unknown>], FakeNotificationsFindQuery> {
  const stub = sinon.stub(Notifications, 'find') as unknown as sinon.SinonStub<
    [filter: Record<string, unknown>],
    FakeNotificationsFindQuery
  >;
  return stub.callsFake(callsFake);
}

describe('notification/routes/notification.routes', () => {
  let container: Container;
  let userId: string;
  let orgId: string;
  let token: Record<string, unknown>;
  let app: express.Express;
  let server: Server | undefined;

  beforeEach(() => {
    userId = new mongoose.Types.ObjectId().toString();
    orgId = new mongoose.Types.ObjectId().toString();
    token = {};
    container = new Container();
    const authMiddleware = {
      authenticate: sinon.stub().callsFake((req: any, _res: any, next: any) => {
        req.user = { userId, orgId, ...token };
        next();
      }),
    };
    container.bind<AuthMiddleware>('AuthMiddleware').toConstantValue(authMiddleware as any);

    const router = createNotificationRouter(container);
    app = express();
    app.use(express.json());
    app.use('/api/v1/notifications', router);
  });

  afterEach(async () => {
    sinon.restore();
    if (server) {
      await new Promise<void>((resolve, reject) => {
        server!.close((err) => (err ? reject(err) : resolve()));
      });
      server = undefined;
    }
  });

  async function listen(): Promise<number> {
    return new Promise((resolve, reject) => {
      server = app.listen(0, () => {
        const addr = server!.address();
        if (addr && typeof addr === 'object') {
          resolve(addr.port);
        } else {
          reject(new Error('no port'));
        }
      });
    });
  }

  it('GET / returns paginated notifications for user', async () => {
    const lean = [{ _id: userId, title: 'Hello', status: 'unread' }];
    sinon.stub(Notifications, 'find').returns({
      sort: sinon.stub().returnsThis(),
      limit: sinon.stub().returnsThis(),
      lean: sinon.stub().resolves(lean),
    } as any);

    const port = await listen();
    const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/`);
    expect(res.status).to.equal(200);
    const body = await res.json();
    expect(body.notifications).to.deep.equal(lean);
    expect(body.hasMore).to.equal(false);
    expect(body.cursor).to.equal(null);
    expect(body.unreadCount).to.equal(undefined);
  });

  it('GET / returns 400 for invalid cursor', async () => {
    const port = await listen();
    const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/?cursor=bad`);
    expect(res.status).to.equal(400);
  });

  it('GET / applies cursor filter when cursor provided', async () => {
    const createdAt = new Date('2026-05-20T10:30:00.000Z');
    const id = new mongoose.Types.ObjectId();
    const cursor = encodeCursor({ createdAt, _id: id });
    const findStub = sinon.stub(Notifications, 'find').returns({
      sort: sinon.stub().returnsThis(),
      limit: sinon.stub().returnsThis(),
      lean: sinon.stub().resolves([]),
    } as any);

    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/?cursor=${encodeURIComponent(cursor)}`,
    );
    expect(res.status).to.equal(200);

    const filterArg = findStub.firstCall.args[0] as Record<string, unknown>;
    expect(filterArg.$or).to.deep.equal([
      { createdAt: { $lt: createdAt } },
      { createdAt, _id: { $lt: id } },
    ]);
  });

  it('GET / filters out notifications belonging to a different org', async () => {
    const mine = {
      _id: new mongoose.Types.ObjectId().toString(),
      orgId,
      assignedTo: userId,
      isDeleted: false,
      status: 'unread',
      createdAt: new Date(),
    };
    const otherOrg = {
      ...mine,
      _id: new mongoose.Types.ObjectId().toString(),
      orgId: new mongoose.Types.ObjectId().toString(),
    };
    stubNotificationsFind((filter) => {
      const results = [mine, otherOrg].filter((doc) => matchesFilter(doc, filter));
      return {
        sort: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves(results),
      };
    });

    const port = await listen();
    const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/`);
    expect(res.status).to.equal(200);
    const body = await res.json();
    expect(body.notifications).to.have.lengthOf(1);
    expect(body.notifications[0]._id).to.equal(mine._id);
  });

  it('GET / filters out notifications assigned to a different user', async () => {
    const mine = {
      _id: new mongoose.Types.ObjectId().toString(),
      orgId,
      assignedTo: userId,
      isDeleted: false,
      status: 'unread',
      createdAt: new Date(),
    };
    const otherUser = {
      ...mine,
      _id: new mongoose.Types.ObjectId().toString(),
      assignedTo: new mongoose.Types.ObjectId().toString(),
    };
    stubNotificationsFind((filter) => {
      const results = [mine, otherUser].filter((doc) => matchesFilter(doc, filter));
      return {
        sort: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves(results),
      };
    });

    const port = await listen();
    const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/`);
    expect(res.status).to.equal(200);
    const body = await res.json();
    expect(body.notifications).to.have.lengthOf(1);
    expect(body.notifications[0]._id).to.equal(mine._id);
  });

  it('GET / returns 401 when userId missing', async () => {
    container.unbind('AuthMiddleware');
    container
      .bind<AuthMiddleware>('AuthMiddleware')
      .toConstantValue({
        authenticate: sinon.stub().callsFake((req: any, _res: any, next: any) => {
          req.user = {};
          next();
        }),
      } as any);
    const router = createNotificationRouter(container);
    const app401 = express();
    app401.use('/api/v1/notifications', router);
    const srv = app401.listen(0);
    const port = await new Promise<number>((resolve, reject) => {
      srv.on('listening', () => {
        const a = srv.address();
        if (a && typeof a === 'object') resolve(a.port);
        else reject(new Error('no port'));
      });
    });
    const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/`);
    expect(res.status).to.equal(401);
    await new Promise<void>((resolve, reject) => srv.close((err) => (err ? reject(err) : resolve())));
  });

  it('PATCH /read-all marks all unread notifications read', async () => {
    const updateManyStub = sinon.stub(Notifications, 'updateMany').resolves({
      acknowledged: true,
      modifiedCount: 3,
      matchedCount: 3,
      upsertedCount: 0,
      upsertedId: null,
    });

    const port = await listen();
    const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/read-all`, {
      method: 'PATCH',
    });
    expect(res.status).to.equal(200);
    const body = await res.json();
    expect(body.success).to.equal(true);
    expect(body.modifiedCount).to.equal(3);

    const filterArg = updateManyStub.firstCall.args[0] as Record<string, unknown>;
    expect(filterArg.status).to.equal('unread');
    expect(String(filterArg.assignedTo)).to.equal(userId);
    expect(String(filterArg.orgId)).to.equal(orgId);
    expect(filterArg.isDeleted).to.equal(false);
  });

  it('PATCH /read-all returns 401 when userId missing', async () => {
    container.unbind('AuthMiddleware');
    container
      .bind<AuthMiddleware>('AuthMiddleware')
      .toConstantValue({
        authenticate: sinon.stub().callsFake((req: any, _res: any, next: any) => {
          req.user = {};
          next();
        }),
      } as any);
    const router = createNotificationRouter(container);
    const app401 = express();
    app401.use('/api/v1/notifications', router);
    const srv = app401.listen(0);
    const port = await new Promise<number>((resolve, reject) => {
      srv.on('listening', () => {
        const a = srv.address();
        if (a && typeof a === 'object') resolve(a.port);
        else reject(new Error('no port'));
      });
    });
    const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/read-all`, {
      method: 'PATCH',
    });
    expect(res.status).to.equal(401);
    await new Promise<void>((resolve, reject) =>
      srv.close((err) => (err ? reject(err) : resolve())),
    );
  });

  it('PATCH /:id/read marks notification read', async () => {
    const notifId = new mongoose.Types.ObjectId().toString();
    const doc = { _id: notifId, status: 'read' };
    sinon.stub(Notifications, 'findOneAndUpdate').returns({
      lean: sinon.stub().resolves(doc),
    } as any);

    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/${notifId}/read`,
      { method: 'PATCH' },
    );
    expect(res.status).to.equal(200);
    const body = await res.json();
    expect(body.notification).to.deep.equal(doc);
  });

  it('GET / and every PATCH of one notification answer through the bound context resolver', async () => {
    const notifId = new mongoose.Types.ObjectId().toString();
    const doc = { _id: notifId, type: 't', status: 'read', payload: { hidden: 'words' } };
    const lean = sinon.stub().resolves(doc);
    sinon.stub(Notifications, 'findOneAndUpdate').returns({ lean } as any);
    sinon.stub(Notifications, 'find').returns({
      sort: sinon.stub().returnsThis(),
      limit: sinon.stub().returnsThis(),
      lean: sinon.stub().resolves([doc]),
    } as any);
    container.bind<INotificationContextResolver>(NOTIFICATION_CONTEXT_RESOLVER).toConstantValue({
      resolve: async () => new Map(),
      shown: async (_req, rows) => rows.map((r) => ({ ...r, payload: {} })),
    });
    app = express();
    app.use('/api/v1/notifications', createNotificationRouter(container));

    const base = `http://127.0.0.1:${await listen()}/api/v1/notifications`;
    const shown = { ...doc, payload: {} };
    expect((await (await fetch(base)).json()).notifications).to.deep.equal([shown]);
    for (const change of ['read', 'unread', 'archive', 'unarchive']) {
      const res = await fetch(`${base}/${notifId}/${change}`, { method: 'PATCH' });
      expect(await res.json(), change).to.deep.equal({ notification: shown });
    }
  });

  it('PATCH /:id/unread marks notification unread', async () => {
    const notifId = new mongoose.Types.ObjectId().toString();
    const doc = { _id: notifId, status: 'unread' };
    const stub = sinon.stub(Notifications, 'findOneAndUpdate').returns({
      lean: sinon.stub().resolves(doc),
    } as any);

    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/${notifId}/unread`,
      { method: 'PATCH' },
    );
    expect(res.status).to.equal(200);
    const body = await res.json();
    expect(body.notification).to.deep.equal(doc);

    const update = stub.firstCall.args[1] as Record<string, unknown>;
    expect((update as any).$set.status).to.equal('unread');
  });

  it('PATCH /:id/unread returns 404 when notification not found', async () => {
    const notifId = new mongoose.Types.ObjectId().toString();
    sinon.stub(Notifications, 'findOneAndUpdate').returns({
      lean: sinon.stub().resolves(null),
    } as any);

    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/${notifId}/unread`,
      { method: 'PATCH' },
    );
    expect(res.status).to.equal(404);
  });

  it('PATCH /:id/unread returns 400 for invalid id', async () => {
    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/not-an-objectid/unread`,
      { method: 'PATCH' },
    );
    expect(res.status).to.equal(400);
  });

  it('DELETE /:id soft-deletes notification', async () => {
    const notifId = new mongoose.Types.ObjectId().toString();
    sinon.stub(Notifications, 'findOneAndUpdate').returns({
      lean: sinon.stub().resolves({ _id: notifId }),
    } as any);

    const port = await listen();
    const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/${notifId}`, {
      method: 'DELETE',
    });
    expect(res.status).to.equal(200);
    const body = await res.json();
    expect(body.success).to.equal(true);
  });

  it('PATCH /:id/archive archives notification', async () => {
    const notifId = new mongoose.Types.ObjectId().toString();
    const doc = { _id: notifId, status: 'archived' };
    const stub = sinon.stub(Notifications, 'findOneAndUpdate').returns({
      lean: sinon.stub().resolves(doc),
    } as any);

    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/${notifId}/archive`,
      { method: 'PATCH' },
    );
    expect(res.status).to.equal(200);
    const body = await res.json();
    expect(body.notification).to.deep.equal(doc);

    const update = stub.firstCall.args[1] as Record<string, unknown>;
    expect((update as any).$set.status).to.equal('archived');
  });

  it('PATCH /:id/archive returns 404 when notification not found', async () => {
    const notifId = new mongoose.Types.ObjectId().toString();
    sinon.stub(Notifications, 'findOneAndUpdate').returns({
      lean: sinon.stub().resolves(null),
    } as any);

    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/${notifId}/archive`,
      { method: 'PATCH' },
    );
    expect(res.status).to.equal(404);
  });

  it('PATCH /:id/archive returns 400 for invalid id', async () => {
    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/not-an-objectid/archive`,
      { method: 'PATCH' },
    );
    expect(res.status).to.equal(400);
  });

  it('PATCH /:id/unarchive unarchives notification and sets status to read', async () => {
    const notifId = new mongoose.Types.ObjectId().toString();
    const doc = { _id: notifId, status: 'read' };
    const stub = sinon.stub(Notifications, 'findOneAndUpdate').returns({
      lean: sinon.stub().resolves(doc),
    } as any);

    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/${notifId}/unarchive`,
      { method: 'PATCH' },
    );
    expect(res.status).to.equal(200);
    const body = await res.json();
    expect(body.notification).to.deep.equal(doc);

    const filter = stub.firstCall.args[0] as Record<string, unknown>;
    expect(filter.status).to.equal('archived');
    const update = stub.firstCall.args[1] as Record<string, unknown>;
    expect((update as any).$set.status).to.equal('read');
  });

  it('PATCH /:id/unarchive returns 404 when notification not found', async () => {
    const notifId = new mongoose.Types.ObjectId().toString();
    sinon.stub(Notifications, 'findOneAndUpdate').returns({
      lean: sinon.stub().resolves(null),
    } as any);

    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/${notifId}/unarchive`,
      { method: 'PATCH' },
    );
    expect(res.status).to.equal(404);
  });

  it('PATCH /:id/unarchive returns 400 for invalid id', async () => {
    const port = await listen();
    const res = await fetch(
      `http://127.0.0.1:${port}/api/v1/notifications/not-an-objectid/unarchive`,
      { method: 'PATCH' },
    );
    expect(res.status).to.equal(400);
  });

  it('GET /stats returns unreadCount, readCount, archivedCount', async () => {
    const countStub = sinon.stub(Notifications, 'countDocuments');
    countStub.onFirstCall().resolves(5);   // unread
    countStub.onSecondCall().resolves(12); // read
    countStub.onThirdCall().resolves(3);   // archived

    const port = await listen();
    const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/stats`);
    expect(res.status).to.equal(200);
    const body = await res.json();
    expect(body.unreadCount).to.equal(5);
    expect(body.readCount).to.equal(12);
    expect(body.archivedCount).to.equal(3);
  });

  it('GET /stats returns 401 when userId missing', async () => {
    container.unbind('AuthMiddleware');
    container
      .bind<AuthMiddleware>('AuthMiddleware')
      .toConstantValue({
        authenticate: sinon.stub().callsFake((req: any, _res: any, next: any) => {
          req.user = {};
          next();
        }),
      } as any);
    const router = createNotificationRouter(container);
    const app401 = express();
    app401.use('/api/v1/notifications', router);
    const srv = app401.listen(0);
    const port = await new Promise<number>((resolve, reject) => {
      srv.on('listening', () => {
        const a = srv.address();
        if (a && typeof a === 'object') resolve(a.port);
        else reject(new Error('no port'));
      });
    });
    const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/stats`);
    expect(res.status).to.equal(401);
    await new Promise<void>((resolve, reject) =>
      srv.close((err) => (err ? reject(err) : resolve())),
    );
  });
  describe('chat notices and token scopes', () => {
    const KB_ONLY = { isOAuth: true, oauthScopes: ['kb:read', 'notification:read', 'notification:write'] };
    const CONVERSATION_READ = { isOAuth: true, oauthScopes: ['notification:read', 'conversation:read'] };
    let rows: Record<string, unknown>[];

    beforeEach(() => {
      const row = (type: string, status: string) => ({
        _id: new mongoose.Types.ObjectId().toString(),
        orgId,
        assignedTo: userId,
        isDeleted: false,
        type,
        status,
        createdAt: new Date(),
      });
      rows = [
        row('chat.mentioned', 'unread'),
        row('chat.shared', 'unread'),
        row('chat.accessChanged', 'read'),
        row('mail.deliveryFailed', 'unread'),
        row('user.bulkInvite', 'read'),
      ];
      stubNotificationsFind((filter) => ({
        sort: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves(rows.filter((doc) => matchesFilter(doc, filter))),
      }));
      sinon
        .stub(Notifications, 'countDocuments')
        .callsFake(((filter: Record<string, unknown>) =>
          Promise.resolve(rows.filter((doc) => matchesFilter(doc, filter)).length)) as never);
    });

    async function listTypes(): Promise<string[]> {
      const port = await listen();
      const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/`);
      expect(res.status).to.equal(200);
      const body = await res.json();
      return body.notifications.map((n: { type: string }) => n.type);
    }

    async function stats(): Promise<Record<string, number>> {
      const port = await listen();
      const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/stats`);
      expect(res.status).to.equal(200);
      return res.json();
    }

    it('a token without conversation:read lists no chat notices and every other notice', async () => {
      token = KB_ONLY;
      expect(await listTypes()).to.deep.equal(['mail.deliveryFailed', 'user.bulkInvite']);
    });

    it('a token without conversation:read counts no chat notices in stats', async () => {
      token = KB_ONLY;
      expect(await stats()).to.deep.equal({ unreadCount: 1, readCount: 1, archivedCount: 0 });
    });

    for (const [name, scopes] of [
      ['a conversation:read token', CONVERSATION_READ],
      ['a session token', {}],
    ] as const) {
      it(`${name} lists and counts chat notices as before`, async () => {
        token = scopes;
        expect(await listTypes()).to.deep.equal(rows.map((row) => row.type));
        server?.close();
        server = undefined;
        expect(await stats()).to.deep.equal({ unreadCount: 3, readCount: 2, archivedCount: 0 });
      });
    }

    it('a token without conversation:read cannot read a chat notice back through a write', async () => {
      token = KB_ONLY;
      const chat = rows[0]!;
      const update = sinon.stub(Notifications, 'findOneAndUpdate').callsFake(((filter: Record<string, unknown>) => ({
        lean: sinon.stub().resolves(matchesFilter(chat, { ...filter, _id: chat._id }) ? chat : null),
      })) as never);
      const port = await listen();
      const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/${String(chat._id)}/read`, {
        method: 'PATCH',
      });
      expect(res.status).to.equal(404);
      expect(update.calledOnce).to.equal(true);
    });

    it('refuses a token without the notification scope the route needs', async () => {
      const id = String(rows[0]!._id);
      const ask = async (port: number, method: string, path: string) =>
        (await fetch(`http://127.0.0.1:${port}/api/v1/notifications${path}`, { method })).status;

      token = { isOAuth: true, oauthScopes: ['kb:read', 'conversation:read'] };
      let port = await listen();
      expect(await ask(port, 'GET', '/')).to.equal(403);
      expect(await ask(port, 'GET', '/stats')).to.equal(403);

      server?.close();
      server = undefined;
      token = { isOAuth: true, oauthScopes: ['notification:read'] };
      port = await listen();
      for (const [method, path] of [
        ['PATCH', '/read-all'],
        ['PATCH', `/${id}/read`],
        ['PATCH', `/${id}/unread`],
        ['PATCH', `/${id}/archive`],
        ['PATCH', `/${id}/unarchive`],
        ['DELETE', `/${id}`],
      ] as const) {
        expect(await ask(port, method, path), `${method} ${path}`).to.equal(403);
      }
    });

    it('mark all read leaves chat notices alone for a token without conversation:read', async () => {
      token = KB_ONLY;
      const updateMany = sinon.stub(Notifications, 'updateMany').resolves({ modifiedCount: 1 } as never);
      const port = await listen();
      const res = await fetch(`http://127.0.0.1:${port}/api/v1/notifications/read-all`, { method: 'PATCH' });
      expect(res.status).to.equal(200);
      const filter = updateMany.firstCall.args[0] as unknown as Record<string, unknown>;
      expect(rows.filter((doc) => matchesFilter(doc, filter)).map((doc) => doc.type)).to.deep.equal([
        'mail.deliveryFailed',
      ]);
    });
  });
});
