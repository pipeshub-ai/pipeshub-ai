import 'reflect-metadata';
import { isDeepStrictEqual } from 'node:util';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { Notifications } from '../../../../src/modules/notification/schema/notification.schema';
import {
  archiveNotification,
  deleteNotification,
  getNotificationStats,
  listNotifications,
  markAllRead,
  markRead,
  markUnread,
  unarchiveNotification,
} from '../../../../src/modules/notification/controllers/notification.controller';

// Every notification query a token can reach leaves chat notices out when the token lacks conversation:read, and
// none does for a session or a conversation:read token. Each per-id write is listed, so a route that loses the filter
// (and would let a kb:read token read a chat notice back through its answer) fails here.
const HIDDEN = { $not: /^chat\./ };
const ids = () => ({ userId: new mongoose.Types.ObjectId().toString(), orgId: new mongoose.Types.ObjectId().toString() });

const tokens: [string, Record<string, unknown>, boolean][] = [
  ['kb:read PAT', { isOAuth: true, oauthScopes: ['kb:read'] }, true],
  ['conversation:write only', { isOAuth: true, oauthScopes: ['conversation:write'] }, true],
  ['conversation:chat only', { isOAuth: true, oauthScopes: ['conversation:chat'] }, true],
  ['empty scope list', { isOAuth: true, oauthScopes: [] }, true],
  ['missing scope list', { isOAuth: true }, true],
  ['scopes as a string, not a list', { isOAuth: true, oauthScopes: 'conversation:read' }, true],
  ['conversation:read', { isOAuth: true, oauthScopes: ['conversation:read'] }, false],
  ['browser session', {}, false],
];

const RUNS = { type: { $not: /^(AGENT|ARTIFACT)_/ } };
const LIMIT = { apps: [], recordGroups: ['kb-1'], records: [] };
const limits: [string, Record<string, unknown>, boolean][] = [
  ['personal access token limited to certain knowledge', { isOAuth: true, oauthScopes: ['conversation:read'], knowledgeLimit: LIMIT }, true],
  ['connected app limited to certain knowledge', { isOAuth: true, oauthScopes: ['conversation:read'], oauthAppKnowledgeLimit: LIMIT }, true],
  ['personal access token without a limit', { isOAuth: true, oauthScopes: ['conversation:read'], knowledgeLimit: null }, false],
  ['browser session', {}, false],
];

const perId = {
  markRead: markRead(),
  markUnread: markUnread(),
  archiveNotification: archiveNotification(),
  unarchiveNotification: unarchiveNotification(),
  deleteNotification,
};

describe('notification controller: the token-scope filter on every query', () => {
  afterEach(() => sinon.restore());

  const res = () => ({ status: sinon.stub().returnsThis(), json: sinon.stub() });

  for (const [tokenName, token, hidden] of tokens) {
    for (const [name, handler] of Object.entries(perId)) {
      it(`${name}: ${tokenName} ${hidden ? 'cannot' : 'can'} reach a chat notice`, async () => {
        const update = sinon.stub(Notifications, 'findOneAndUpdate').returns({ lean: sinon.stub().resolves(null) } as never);
        const next = sinon.stub();
        await (handler as (...a: unknown[]) => Promise<void>)(
          { user: { ...ids(), ...token }, params: { id: new mongoose.Types.ObjectId().toString() } },
          res(),
          next,
        );
        expect(next.called, String(next.firstCall?.args[0])).to.equal(false);
        const filter = update.firstCall.args[0] as unknown as Record<string, unknown>;
        if (hidden) expect(filter.type).to.deep.equal(HIDDEN);
        else expect(filter).to.not.have.property('type');
      });
    }

    it(`list, stats and read-all: ${tokenName} ${hidden ? 'skip' : 'include'} chat notices`, async () => {
      const find = sinon.stub(Notifications, 'find').returns({
        sort: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves([]),
      } as never);
      const count = sinon.stub(Notifications, 'countDocuments').resolves(0 as never);
      const many = sinon.stub(Notifications, 'updateMany').resolves({ modifiedCount: 0 } as never);
      const user = { ...ids(), ...token };
      const next = sinon.stub();
      await listNotifications()({ user, query: {} } as never, res() as never, next);
      await getNotificationStats({ user } as never, res() as never, next);
      await markAllRead({ user } as never, res() as never, next);
      const filters = [find.firstCall.args[0], ...count.getCalls().map((c) => c.args[0]), many.firstCall.args[0]] as unknown as Record<string, unknown>[];
      expect(filters).to.have.length(5);
      for (const f of filters) {
        if (hidden) expect(f.type).to.deep.equal(HIDDEN);
        else expect(f).to.not.have.property('type');
      }
    });
  }

  for (const [tokenName, token, without] of limits) {
    it(`every query: ${tokenName} ${without ? 'leaves out' : 'includes'} notices of runs and workflows`, async () => {
      const one = sinon.stub(Notifications, 'findOneAndUpdate').returns({ lean: sinon.stub().resolves(null) } as never);
      const find = sinon.stub(Notifications, 'find').returns({
        sort: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        lean: sinon.stub().resolves([]),
      } as never);
      const count = sinon.stub(Notifications, 'countDocuments').resolves(0 as never);
      const many = sinon.stub(Notifications, 'updateMany').resolves({ modifiedCount: 0 } as never);
      const req = { user: { ...ids(), ...token }, query: {}, params: { id: new mongoose.Types.ObjectId().toString() } };
      for (const handler of [listNotifications(), getNotificationStats, markAllRead, ...Object.values(perId)])
        await (handler as (...a: unknown[]) => Promise<void>)(req, res(), sinon.stub());
      const filters = [find, count, many, one].flatMap((stub) => stub.getCalls().map((c) => c.args[0])) as unknown as { $and: unknown[] }[];
      expect(filters).to.have.length(10);
      for (const { $and } of filters) {
        if (without) expect($and).to.deep.include(RUNS);
        else expect($and).to.not.deep.include(RUNS);
      }
    });
  }
});

// A token with a knowledge limit gets, of the notices about a connector or collection, only those of the ones it names.
describe('notification controller: a token\'s knowledge limit on every query', () => {
  afterEach(() => sinon.restore());

  const limit = { apps: ['c-in'], recordGroups: ['g'], records: [] };
  const all = { isOAuth: true, oauthScopes: ['conversation:read'] };
  const cases: [string, Record<string, unknown>, string[] | undefined][] = [
    ['a personal access token with a limit', { ...all, knowledgeLimit: limit }, ['c-in']],
    ['a connected app with a limit', { ...all, oauthAppKnowledgeLimit: limit }, ['c-in']],
    ['a limit that names no source whole', { ...all, knowledgeLimit: { ...limit, apps: [] } }, []],
    ['a limit that cannot be read', { ...all, knowledgeLimit: 'c-in' }, []],
    ['a token without a limit', { ...all, knowledgeLimit: null }, undefined],
    ['a browser session', {}, undefined],
  ];

  for (const [name, token, sources] of cases) {
    it(name, async () => {
      const query = { sort: sinon.stub().returnsThis(), limit: sinon.stub().returnsThis(), lean: sinon.stub().resolves([]) };
      const find = sinon.stub(Notifications, 'find').returns(query as never);
      const count = sinon.stub(Notifications, 'countDocuments').resolves(0 as never);
      const many = sinon.stub(Notifications, 'updateMany').resolves({ modifiedCount: 0 } as never);
      const one = sinon.stub(Notifications, 'findOneAndUpdate').returns({ lean: sinon.stub().resolves(null) } as never);
      const res = { status: sinon.stub().returnsThis(), json: sinon.stub() };
      const req = { user: { ...ids(), ...token }, query: {}, params: { id: new mongoose.Types.ObjectId().toString() } };
      const next = sinon.stub();
      const handlers = [listNotifications(), getNotificationStats, markAllRead, ...Object.values(perId)];
      for (const handler of handlers) await (handler as (...a: unknown[]) => Promise<void>)(req, res, next);
      expect(next.called, String(next.firstCall?.args[0])).to.equal(false);
      const filters = [find, count, many, one].flatMap((stub) => stub.getCalls().map((c) => c.args[0])) as unknown as { $and: unknown[] }[];
      expect(filters).to.have.length(5 + Object.keys(perId).length);
      for (const { $and } of filters) {
        // the notices of runs, left out for a limited token too, have their own test above
        expect($and.slice(1).filter((part) => !isDeepStrictEqual(part, RUNS))).to.deep.equal(
          sources
            ? [
                {
                  $or: [
                    { 'payload.connectorId': { $in: sources } },
                    {
                      type: { $not: /^(CONNECTOR_|collection\.)/ },
                      originService: { $nin: ['Connector Service', 'Indexing Service'] },
                    },
                  ],
                },
              ]
            : [],
        );
      }
    });
  }
});
