/**
 * ConversationRepository against a real MongoDB, as a replica set and as a single server.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017/?replicaSet=rs0 REPLICA_SET_AVAILABLE=true
 *   MONGO_IT_URI=mongodb://localhost:27017                 REPLICA_SET_AVAILABLE=false
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import { expect } from 'chai';
import mongoose from 'mongoose';
import sinon from 'sinon';
import { ChatSession } from '../../src/modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../src/modules/enterprise_search/schema/chat.session.message.schema';
import { Conversation } from '../../src/modules/enterprise_search/schema/conversation.schema';
import { AgentConversation } from '../../src/modules/enterprise_search/schema/agent.conversation.schema';
import { MongoService } from '../../src/libs/services/mongo.service';
import { MongoUnitOfWork } from '../../src/libs/repositories/mongo';
import { transactionWrites } from '../../src/libs/repositories/agent-harness/transaction-writes/mongo';
import { inMongoDurableTransaction } from '../../src/libs/repositories/agent-harness/durable-transaction/mongo';
import type { Tx } from '../../src/libs/repositories/uow';
import { MongoConversationRepository, UNLINK_BATCH } from '../../src/libs/repositories/conversation/mongo';
import { describeConversationContract } from './contract/conversation.contract';
import { planOf, readsOf, seedProjectWorld, type ProjectWorld } from './project-sections-world';
import { Logger } from '../../src/libs/services/logger.service';
import {
  OWN_PROJECT_CHATS_INDEX,
  PROJECT_LIST_INDEX,
  SHARED_PROJECT_CHATS_INDEX,
  forgetMissingIndexWarnings,
} from '../../src/libs/repositories/conversation/list/mongo-hints';
import { CONVERSATION_ORG_ARGS, OrgLedger, inOrg, scoped } from './pg-store-harness';
import {
  Fold,
  closureFromStored,
  isStoredClosure,
  storedClosure,
} from '../../src/modules/enterprise_search/services/conversation/privacy/closure';

function requireEnv(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`${name} must be set for the MongoDB tests`);
  return value;
}

describe('MongoConversationRepository against a real MongoDB', function () {
  this.timeout(60000);
  const uri = requireEnv('MONGO_IT_URI');
  const rsFlag = requireEnv('REPLICA_SET_AVAILABLE');
  if (rsFlag !== 'true' && rsFlag !== 'false') throw new Error(`REPLICA_SET_AVAILABLE must be true or false, got '${rsFlag}'`);
  const rsAvailable = rsFlag === 'true';
  const dbName = `pipeshub_it_${randomUUID().slice(0, 8)}`;
  let mongo: MongoService;

  before(async () => {
    mongo = new MongoService({ uri, db: dbName });
    await mongo.initialize();
    // Collections must exist before a transaction touches them.
    for (const model of Object.values(mongoose.models)) await model.createCollection().catch(() => undefined);
    for (const model of Object.values(mongoose.models)) await model.syncIndexes();
  });

  after(async () => {
    if (mongo?.isConnected()) {
      await mongo.getConnection().dropDatabase();
      await mongo.destroy();
    }
  });

  // Each call runs as a request of its org does, as on PostgreSQL: methods that name no org act for the bound one.
  const ledger = new OrgLedger();
  describeConversationContract({
    repo: scoped(new MongoConversationRepository(), ledger, CONVERSATION_ORG_ARGS),
    unbound: new MongoConversationRepository(),
    uow: new MongoUnitOfWork(rsAvailable),
    transactional: rsAvailable,
    editionPolicies: true,
    aclVersions: true,
    newId: () => new mongoose.Types.ObjectId().toHexString(),
    storeRawAppliedFilters: async (sessionId, appliedFilters) => {
      const { matchedCount } = await ChatSessionMessage.collection.updateMany(
        { sessionId: new mongoose.Types.ObjectId(sessionId) },
        { $set: { appliedFilters } },
      );
      expect(matchedCount).to.be.greaterThan(0);
    },
  });

  // Transactions need a replica set; the standalone job registers nothing here (it fails on a skip).
  for (const [batched, empty] of rsAvailable ? ([[false, 'builder'], [true, 'builder'], [false, 'list'], [true, 'list']] as const) : [])
    it(`an append that gives no rows (${empty}) is checked against the counters, even on a session this unit bound${batched ? ' (writes batched)' : ''}`, async () => {
      const repo = new MongoConversationRepository();
      const org = new mongoose.Types.ObjectId().toHexString();
      const user = new mongoose.Types.ObjectId().toHexString();
      const s = await repo.createSession({
        orgId: org, userId: user, initiator: user, lastActivityAt: 5, status: 'Inprogress', sessionType: 'chat',
        harnessVersion: 'durable-v1', harnessLedger: { seq: 0, digest: 'd0' },
      });
      const ref = { sessionId: s._id, orgId: org };
      const ledgerAfter = (ledger: { seq: number; digest: string }, lastSeq: number, rows: readonly unknown[]) => ({
        seq: lastSeq + rows.length,
        digest: `${ledger.digest}+${String(rows.length)}`,
      });
      const held = { lastSeq: 0, ledger: { seq: 0, digest: 'd0' }, rev: 0 };
      const work = async (tx: Tx) => {
        await repo.appendDurableRows(ref, [{ messageType: 'user_query', content: 'q' } as never], { accounted: held, ledgerAfter }, tx);
        // The same held counters again, with a builder that gives nothing: they are stale now.
        await repo.appendDurableRows(ref, empty === 'list' ? [] : { citations: [], build: () => [] }, { accounted: held, ledgerAfter, state: { status: 'Complete' } }, tx);
      };
      // As when the harness's bind created or bound the session in this unit: its held counters are taken as current.
      const owns = sinon.stub(transactionWrites, 'owns').returns(true);
      const refused = await (batched ? inMongoDurableTransaction(work, { batchWrites: true }) : new MongoUnitOfWork(true).run(work))
        .then(() => null, (e: unknown) => e)
        .finally(() => owns.restore());
      expect(owns.called, 'the owned path was taken').to.equal(true);
      expect((refused as Error | null)?.message, 'stale counters on an empty build').to.match(/changed while its run was being saved/);
    });

  it('a quiet close of share asks moves neither the chat\'s rev nor the row\'s change stamp; a plain one moves both', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const dana = new mongoose.Types.ObjectId().toHexString();
    const bob = new mongoose.Types.ObjectId().toHexString();
    const carol = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      { orgId: org, userId: dana, initiator: dana, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'q' },
    );
    const [a] = await repo.appendMessages(s._id, org, [{ messageType: 'bot_response', content: 'The launch is on the 3rd.', requestedBy: dana } as never]);
    if (!a) throw new Error('appendMessages returned no message');
    const ref = { orgId: org, sessionId: s._id, messageId: a._id };
    const ver = (a.labelVer as string | undefined) ?? 'legacy';
    for (const by of [bob, carol]) {
      expect(await repo.addShareRequest(ref, a.labelVer as string | undefined, { by, at: new Date(), ver, state: 'open' }, null)).to.equal(true);
    }
    const stamps = async () => {
      const m = await ChatSessionMessage.findById(a._id).lean<{ changeRev?: number; updatedAt?: Date }>();
      return { rev: (await ChatSession.findById(s._id).lean<{ rev?: number }>())?.rev, changeRev: m?.changeRev, updatedAt: m?.updatedAt?.getTime() };
    };
    const before = await stamps();
    expect(await repo.closeShareRequests(ref, { ver, state: 'dismissed', by: [bob], quiet: true })).to.deep.equal([bob]);
    expect(await stamps(), 'quiet').to.deep.equal(before);
    // Another org's id closes nothing, quiet or not.
    expect(await repo.closeShareRequests({ ...ref, orgId: new mongoose.Types.ObjectId().toHexString() }, { ver, state: 'dismissed', quiet: true })).to.deep.equal([]);
    expect(await repo.closeShareRequests(ref, { ver, state: 'dismissed', by: [carol] })).to.deep.equal([carol]);
    const after = await stamps();
    expect(after.rev).to.be.greaterThan(before.rev as number);
    expect(after.changeRev).to.be.greaterThan(before.changeRev as number);
  });

  it('clearing the share link removes the stored field', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'q' },
    );
    const scope = { kind: 'chat' } as const;
    await ChatSession.updateOne({ _id: s._id }, { $set: { shareLink: 'https://x/chat/1', isShared: true } });

    const cleared = await inOrg(org, () => repo.setSharing(scope, s._id, { isShared: false, sharedWith: [], clearShareLink: true }));

    expect(cleared).to.not.have.property('shareLink');
    const stored = await ChatSession.findById(s._id).lean();
    expect(stored).to.not.have.property('shareLink');
    expect(stored!.isShared).to.equal(false);
  });

  it('unlinks a project in batches, writing and returning only the chats still linked when each batch is written', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId();
    const user = new mongoose.Types.ObjectId();
    const project = new mongoose.Types.ObjectId();
    const elsewhere = new mongoose.Types.ObjectId();
    const docs = Array.from({ length: UNLINK_BATCH + 2 }, () => ({
      orgId: org, userId: user, initiator: user, projectId: project, sessionType: 'chat', status: 'Complete', lastActivityAt: 1,
    }));
    const all = (await ChatSession.insertMany(docs)).map((d) => String(d._id));
    // Between the first batch's read and its write, one chat moves to another project and one is removed.
    const realFind = ChatSession.find.bind(ChatSession);
    let moved = '', removed = '';
    const find = sinon.stub(ChatSession, 'find').callsFake(((...args: Parameters<typeof ChatSession.find>) => {
      const query = realFind(...args);
      if (find.callCount !== 1) return query;
      const exec = query.exec.bind(query);
      query.exec = (async () => {
        const rows = (await exec()) as Array<{ _id: unknown }>;
        [moved, removed] = [String(rows[0]!._id), String(rows[1]!._id)];
        await ChatSession.collection.updateOne({ _id: rows[0]!._id as never }, { $set: { projectId: elsewhere } });
        await ChatSession.collection.deleteOne({ _id: rows[1]!._id as never });
        return rows;
      }) as never;
      return query;
    }) as never);
    try {
      const unlinked = await inOrg(String(org), () => repo.unlinkProject(String(project)));
      expect(find.callCount, 'more than one batch').to.be.greaterThan(2);
      expect(unlinked).to.have.length(all.length - 2);
      expect(unlinked).to.have.members(all.filter((id) => id !== moved && id !== removed));
    } finally {
      find.restore();
    }
    expect(await ChatSession.countDocuments({ projectId: project })).to.equal(0);
    expect(String((await ChatSession.findById(moved).lean())!.projectId)).to.equal(String(elsewhere));
  });

  it('a project delete returns and deletes only the chats still in the project when its write lands', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId();
    const user = new mongoose.Types.ObjectId();
    const project = new mongoose.Types.ObjectId();
    const doc = { orgId: org, userId: user, initiator: user, projectId: project, sessionType: 'chat', status: 'Complete', lastActivityAt: 1 };
    const [goes, stays] = (await ChatSession.insertMany([doc, doc])).map((d) => String(d._id));
    // A chat moved out of the project after the delete started, just before its write.
    const realUpdateMany = ChatSession.updateMany.bind(ChatSession);
    const updateMany = sinon.stub(ChatSession, 'updateMany').callsFake(((...args: Parameters<typeof ChatSession.updateMany>) =>
      (async () => {
        await ChatSession.collection.updateOne({ _id: new mongoose.Types.ObjectId(stays) }, { $set: { projectId: null } });
        return realUpdateMany(...args);
      })()) as never);
    try {
      const took = await inOrg(String(org), () => repo.softDeleteProjectSessions(String(org), String(project), String(user)));
      expect(took).to.deep.equal([goes]);
    } finally {
      updateMany.restore();
    }
    expect((await ChatSession.findById(stays).lean())!.isDeleted).to.not.equal(true);
    expect((await ChatSession.findById(goes).lean())!.isDeleted).to.equal(true);
  });

  it('a second project delete by the same user in the same millisecond returns none of the chats the first took', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId();
    const user = new mongoose.Types.ObjectId();
    const project = new mongoose.Types.ObjectId();
    const doc = { orgId: org, userId: user, initiator: user, projectId: project, sessionType: 'chat', status: 'Complete', lastActivityAt: 1 };
    const ids = (await ChatSession.insertMany([doc, doc])).map((d) => String(d._id));
    const clock = sinon.stub(Date, 'now').returns(1_700_000_000_000);
    try {
      const first = await inOrg(String(org), () => repo.softDeleteProjectSessions(String(org), String(project), String(user)));
      const second = await inOrg(String(org), () => repo.softDeleteProjectSessions(String(org), String(project), String(user)));
      expect(first).to.have.members(ids);
      expect(second).to.deep.equal([]);
    } finally {
      clock.restore();
    }
  });

  it('reads a page of sessions\' messages with one query', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const ids: string[] = [];
    for (let i = 0; i < 5; i++) {
      const s = await repo.openSession(
        { orgId: org, userId: user, initiator: user, lastActivityAt: i, status: 'Complete', sessionType: 'chat' },
        { messageType: 'user_query', content: `q${i}` },
      );
      ids.push(s._id);
    }
    const find = sinon.spy(ChatSessionMessage, 'find');
    try {
      const grouped = await repo.listMessagesOfSessions(ids, { orgId: org, withCitations: true });
      expect(grouped.size).to.equal(5);
      expect(find.callCount).to.equal(1);
    } finally {
      find.restore();
    }
  });

  describe("the reader check's kept closures", () => {
    const closure = (org: string, session: string, rowId: string, ver: string, over: Record<string, unknown> = {}) => ({
      _id: `${rowId}@${ver}`,
      orgId: org,
      sessionId: session,
      rowId,
      ver,
      rev: 3,
      self: { askers: { 'u:x': { ids: ['rec-r'] } } },
      add: {},
      chain: [],
      folded: [],
      size: 1,
      spans: [],
      pub: { self: false, below: false, rows: [], chats: [] },
      shares: {},
      digest: 'd',
      at: new Date(),
      ...over,
    });

    it('are kept whole by key, replaced whole, read only by their org, and removed with a discarded chat', async () => {
      const repo = new MongoConversationRepository();
      const org = new mongoose.Types.ObjectId().toHexString();
      const other = new mongoose.Types.ObjectId().toHexString();
      const user = new mongoose.Types.ObjectId().toHexString();
      const s = await repo.openSession(
        { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
        { messageType: 'user_query', content: 'q' },
      );
      const row = new mongoose.Types.ObjectId().toHexString();
      const ver = new mongoose.Types.ObjectId().toHexString();
      await repo.saveAnswerClosures(org, [closure(org, s._id, row, ver)]);
      const kept = (await repo.listAnswerClosures(org, [`${row}@${ver}`, 'nobody@nothing'])).get(`${row}@${ver}`);
      expect(kept).to.include({ _id: `${row}@${ver}`, orgId: org, sessionId: s._id, rowId: row, ver });
      expect(kept!.self).to.deep.equal({ askers: { 'u:x': { ids: ['rec-r'] } } });
      // An empty fold is a value: stored as it was given.
      expect(kept!.add).to.deep.equal({});
      await repo.saveAnswerClosures(org, [closure(org, s._id, row, ver, { digest: 'e', self: {} })]);
      expect((await repo.listAnswerClosures(org, [`${row}@${ver}`])).get(`${row}@${ver}`)).to.include({ digest: 'e' });
      expect((await repo.listAnswerClosures(other, [`${row}@${ver}`])).size).to.equal(0);
      // A closure saved under another org's id is not written into this one.
      await repo.saveAnswerClosures(org, [closure(other, s._id, row, `${ver}x`)]);
      expect((await repo.listAnswerClosures(org, [`${row}@${ver}x`])).size).to.equal(0);
      await repo.discardSession(s._id, org);
      expect((await repo.listAnswerClosures(org, [`${row}@${ver}`])).size).to.equal(0);
    });

    it('a closure the reader check stores reads back whole, and the reader check takes it', async () => {
      const repo = new MongoConversationRepository();
      const org = new mongoose.Types.ObjectId().toHexString();
      const user = new mongoose.Types.ObjectId().toHexString();
      const s = await repo.openSession(
        { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
        { messageType: 'user_query', content: 'q' },
      );
      const row = new mongoose.Types.ObjectId().toHexString();
      const ver = new mongoose.Types.ObjectId().toHexString();
      const self = new Fold();
      self.part(`u:${user}`).ids.add('rec-r');
      const doc = storedClosure(
        org,
        { id: row, ver, sessionId: s._id, self, rest: new Fold(), folded: [], weight: 1, spans: new Set([s._id]), pub: { self: false, below: false, rows: [], chats: [] } },
        { [s._id]: [] },
        undefined,
        new Date(),
      );
      await repo.saveAnswerClosures(org, [doc as never]);
      const kept = (await repo.listAnswerClosures(org, [doc._id])).get(doc._id);
      // Every field the reader check reads back, as it was given: a field the schema drops makes every kept closure unusable.
      for (const field of ['rev', 'size', 'spans', 'folded', 'chain', 'pub', 'shares', 'digest'] as const) {
        expect(kept?.[field], field).to.deep.equal(doc[field]);
      }
      if (!isStoredClosure(kept)) throw new Error('the stored closure does not read back as one');
      const closure = closureFromStored(kept, new Map());
      expect(closure, 'taken by the reader check').to.not.equal(undefined);
      expect(closure?.weight).to.equal(1);
      expect([...(closure?.spans ?? [])]).to.deep.equal([s._id]);
      expect([...(closure?.self.part(`u:${user}`).ids ?? [])]).to.deep.equal(['rec-r']);
    });

    it('the share marks of a chat: answers shared on their current version or an archived one, read from their indexes', async () => {
      const repo = new MongoConversationRepository();
      const org = new mongoose.Types.ObjectId().toHexString();
      const user = new mongoose.Types.ObjectId().toHexString();
      const s = await repo.openSession(
        { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
        { messageType: 'user_query', content: 'q' },
      );
      const t = await repo.openSession(
        { orgId: org, userId: user, initiator: user, lastActivityAt: 2, status: 'Complete', sessionType: 'chat' },
        { messageType: 'user_query', content: 'q' },
      );
      const [now, archived, plain] = await repo.appendMessages(s._id, org, [
        { messageType: 'bot_response', content: 'a' },
        { messageType: 'bot_response', content: 'b' },
        { messageType: 'bot_response', content: 'c' },
      ] as never);
      const [elsewhere] = await repo.appendMessages(t._id, org, [{ messageType: 'bot_response', content: 'd' }] as never);
      const consent = (ver: string) => ({ by: user, at: new Date(), ver, scope: 'everyone' });
      await ChatSessionMessage.updateOne({ _id: now!._id }, { $set: { consent: consent(now!.labelVer as string) } });
      await ChatSessionMessage.updateOne(
        { _id: archived!._id },
        { $set: { labelHistory: [{ ver: 'v-old', consent: consent('v-old') }] } },
      );
      await ChatSessionMessage.updateOne({ _id: elsewhere!._id }, { $set: { consent: consent(elsewhere!.labelVer as string) } });
      const marks = await repo.listShareMarks(org, [s._id]);
      expect(marks.map((m) => m._id).sort()).to.deep.equal([now!._id, archived!._id].sort());
      const mark = marks.find((m) => m._id === archived!._id)!;
      expect(mark.labelHistory).to.deep.equal([{ ver: 'v-old', consent: { ...consent('v-old'), at: mark.labelHistory![0]!.consent && (mark.labelHistory![0]!.consent as { at: Date }).at } }]);
      expect(marks.every((m) => !('content' in m) && !('provenance' in m))).to.equal(true);
      expect(await repo.listShareMarks(new mongoose.Types.ObjectId().toHexString(), [s._id])).to.deep.equal([]);
      expect(plain).to.not.equal(undefined);
      const plan = await ChatSessionMessage.find({
        $or: [
          { orgId: new mongoose.Types.ObjectId(org), sessionId: { $in: [new mongoose.Types.ObjectId(s._id)] }, consent: { $type: 'object' } },
          { orgId: new mongoose.Types.ObjectId(org), sessionId: { $in: [new mongoose.Types.ObjectId(s._id)] }, 'labelHistory.consent': { $type: 'object' } },
        ],
      }).explain('queryPlanner');
      expect(JSON.stringify(plan)).to.not.include('COLLSCAN');
    });
  });

  describe("a project's chat list by section, as the project route lists it", () => {
    const repo = new MongoConversationRepository();
    // The route's scope (any kind, the caller's own, the projects they can read, no share rows) and no count cap.
    const listed = (w: ProjectWorld, section?: 'own' | 'shared') =>
      readsOf(() =>
        repo.listConversations({
          scope: { access: { kind: 'any', owned: true, shareRows: false, projectIds: [w.project, w.elsewhere] } },
          archived: 'any',
          projectFilter: { kind: 'project', id: w.project },
          ...(section && { section }),
          orgId: w.org, userId: w.me, sort: { lastActivityAt: -1, _id: -1 }, skip: 0, limit: 10, countCap: 0,
        }),
      );
    const ids = (rows: Array<{ _id: unknown }>) => rows.map((r) => String(r._id));

    for (const caller of ['light', 'dense', 'heavy', 'recent'] as const) {
      it(`reads, for a ${caller} caller, only their own chats in the project for Your chats and the chats others may read for the shared section`, async () => {
        const w = await seedProjectWorld(caller, 2400);

        const own = await listed(w, 'own');
        // The scenario first: the page is the caller's ten newest own chats in the project, the count all of them.
        expect(ids(own.result.rows), caller).to.deep.equal(w.own.slice(0, 10));
        expect(own.result.total, caller).to.equal(w.own.length);
        for (const method of ['find', 'countDocuments'] as const) {
          // Through the caller's own index, page and count, whatever the planner would pick on this version.
          expect(own.sent.find((s) => s.method === method)?.options.hint, `${caller} own ${method} hint`).to.deep.equal(OWN_PROJECT_CHATS_INDEX);
          const plan = await planOf(own.sent, method);
          const said = `${caller} own ${method} ${JSON.stringify(plan)}`;
          expect(plan.collscan, said).to.equal(false);
          expect(plan.sorted, said).to.equal(false);
          // Bounded by the caller's own chats in the project: none of their chats elsewhere, nobody else's.
          expect(plan.keys, said).to.be.at.most(method === 'find' ? Math.min(10, w.own.length) + 1 : w.own.length + 1);
        }

        const shared = await listed(w, 'shared');
        expect(ids(shared.result.rows), caller).to.deep.equal(w.shared.slice(0, 10));
        expect(shared.result.total, caller).to.equal(w.shared.length);
        // Through the index of the chats others may read: the project's index would read past every newer private chat
        // of the caller's first (a `recent` caller's 1,200), the caller's own index past every own chat.
        expect(shared.sent.find((s) => s.method === 'find')?.options.hint, `${caller} shared find hint`).to.deep.equal(SHARED_PROJECT_CHATS_INDEX);
        const page = await planOf(shared.sent, 'find');
        const paged = `${caller} shared find ${JSON.stringify(page)}`;
        expect(page.indexes, paged).to.deep.equal(['project_shared_chats']);
        expect(page.collscan, paged).to.equal(false);
        expect(page.sorted, paged).to.equal(false);
        // That index newest first, down to the section's tenth row: a page and a few more, whatever the caller's own chats.
        expect(w.sharedIndexKeys, 'the world keeps shared rows close together').to.be.at.most(30);
        expect(page.keys, paged).to.be.at.most(w.sharedIndexKeys + 1);

        // The whole list (the project page's one-row read): its page through the project's index, as before there were
        // sections, so it stops at its page however the caller's chats lie.
        const all = await listed(w);
        expect(all.result.total, caller).to.equal(w.own.length + w.shared.length);
        expect(all.sent.find((s) => s.method === 'find')?.options.hint, `${caller} whole find hint`).to.deep.equal(PROJECT_LIST_INDEX);
        const wholePage = await planOf(all.sent, 'find');
        const pageSaid = `${caller} whole find ${JSON.stringify(wholePage)}`;
        expect(wholePage.indexes, pageSaid).to.deep.equal(['projectId_1_orgId_1_isDeleted_1_lastActivityAt_-1__id_-1']);
        expect(wholePage.sorted, pageSaid).to.equal(false);
        expect(wholePage.keys, pageSaid).to.be.at.most(w.wholePageKeys + 1);
        // Its count is left to the planner: the caller's own chats through their index and the project's readable ones
        // through the index of the chats others may read, never the project's every chat against the whole filter.
        const wholeCount = all.sent.find((s) => s.method === 'countDocuments');
        expect(wholeCount?.options.hint, `${caller} whole count hint`).to.equal(undefined);
        const wholeCounted = await planOf(all.sent, 'countDocuments');
        const countSaid = `${caller} whole count ${JSON.stringify(wholeCounted)}`;
        expect(wholeCounted.collscan, countSaid).to.equal(false);
        expect(wholeCounted.keys, countSaid).to.be.at.most(w.own.length + w.sharedIndexSize + 1);
        expect(w.own.length + w.sharedIndexSize, 'the bound is below the project').to.be.below(w.projectSize);

        // The two sections split the whole list, and the shared count is the whole list's less the caller's own, each
        // counted as its own list counts it.
        const counts = shared.sent.filter((s) => s.method === 'countDocuments');
        const sentCount = (reads: typeof shared.sent) => reads.find((s) => s.method === 'countDocuments');
        expect(counts.map((s) => JSON.stringify(s.filter)), `${caller} shared counts`).to.deep.equal(
          [sentCount(all.sent), sentCount(own.sent)].map((s) => JSON.stringify(s?.filter)),
        );
        expect(counts.map((s) => s.options.hint), `${caller} shared count hints`).to.deep.equal([undefined, OWN_PROJECT_CHATS_INDEX]);
        const whole = await planOf(counts.slice(0, 1), 'countDocuments');
        const counted = `${caller} shared count, whole list ${JSON.stringify(whole)}`;
        expect(whole.collscan, counted).to.equal(false);
        expect(whole.keys, counted).to.be.at.most(w.own.length + w.sharedIndexSize + 1);
      });
    }

    it('lists both sections while their indexes are not built yet, and says so once for each missing index, with ids only', async () => {
      const w = await seedProjectWorld('light', 300);
      forgetMissingIndexWarnings();
      const warn = sinon.stub(Logger.prototype, 'warn');
      const missing = [
        'userId_1_projectId_1_orgId_1_isDeleted_1_lastActivityAt_-1__id_-1',
        'project_shared_chats',
        'projectId_1_orgId_1_isDeleted_1_lastActivityAt_-1__id_-1',
      ];
      for (const index of missing) await ChatSession.collection.dropIndex(index);
      try {
        for (let i = 0; i < 2; i++) {
          const own = await listed(w, 'own');
          // The scenario: the list asked for an index the collection does not have.
          expect(own.sent.some((s) => s.options.hint !== undefined), 'own was read through a hint').to.equal(true);
          expect(ids(own.result.rows)).to.deep.equal(w.own.slice(0, 10));
          expect(own.result.total).to.equal(w.own.length);
          const shared = await listed(w, 'shared');
          expect(shared.sent.some((s) => s.options.hint !== undefined), 'shared was read through a hint').to.equal(true);
          expect(ids(shared.result.rows)).to.deep.equal(w.shared.slice(0, 10));
          expect(shared.result.total).to.equal(w.shared.length);
          const all = await listed(w);
          expect(all.sent.some((s) => s.options.hint !== undefined), 'the whole list was read through a hint').to.equal(true);
          expect(all.result.rows).to.have.length(10);
          expect(all.result.total).to.equal(w.own.length + w.shared.length);
        }
        // One line for each index that is missing, however many lists read without it: three over six lists.
        const lines = warn.getCalls().filter((c) => c.args[0] === 'A chat list index is not built yet: lists read without it');
        expect(lines.map((c) => c.args[1]), 'one line per missing index').to.have.deep.members(
          missing.map((index) => ({ index, org_id: w.org, project_id: w.project })),
        );
        expect(lines).to.have.length(missing.length);
      } finally {
        warn.restore();
        await ChatSession.createIndexes();
      }
    });

    it("never counts the shared section below zero when one of the caller's chats is written between its two counts", async () => {
      // A project with only two private chats of the caller's: the shared section is empty.
      const w = await seedProjectWorld('light', 20);
      await ChatSession.collection.deleteMany({ projectId: new mongoose.Types.ObjectId(w.project), userId: { $ne: new mongoose.Types.ObjectId(w.me) } });
      // The whole list is counted first; a new private chat of the caller's lands before their own chats are counted.
      const real = ChatSession.countDocuments.bind(ChatSession);
      let wholeCounted: () => void = () => undefined;
      const wholeDone = new Promise<void>((resolve) => { wholeCounted = resolve; });
      const seen: Array<{ own: boolean; n: number }> = [];
      const count = sinon.stub(ChatSession, 'countDocuments').callsFake(((filter: never, options: { hint?: object } | undefined) => (async () => {
        const own = JSON.stringify(options?.hint) === JSON.stringify(OWN_PROJECT_CHATS_INDEX);
        if (own) {
          await wholeDone;
          await ChatSession.collection.insertOne({
            orgId: new mongoose.Types.ObjectId(w.org), userId: new mongoose.Types.ObjectId(w.me), initiator: new mongoose.Types.ObjectId(w.me),
            title: 'new', sessionType: 'chat', projectId: new mongoose.Types.ObjectId(w.project), projectVisibility: 'private',
            isShared: false, sharedWith: [], isDeleted: false, isArchived: false, status: 'Complete', lastActivityAt: new Date(),
          });
        }
        const n = await real(filter, options as never);
        seen.push({ own, n });
        if (!own) wholeCounted();
        return n;
      })()) as never);
      try {
        const shared = await listed(w, 'shared');
        // The scenario: the whole list counted the caller's chats before the write, their own count after it.
        expect(seen.find((s) => !s.own)?.n, 'whole list').to.equal(w.own.length);
        expect(seen.find((s) => s.own)?.n, 'own chats').to.equal(w.own.length + 1);
        expect(shared.result.rows).to.deep.equal([]);
        expect(shared.result.total).to.equal(0);
      } finally {
        count.restore();
      }
    });
  });

  it('counts an upload a legacy chat not migrated yet carries', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId();
    const carrying = (recordId: string) => ({ messages: [{ attachments: [{ recordId }] }] });
    await Conversation.collection.insertOne({ orgId: org, ...carrying('chat-1') });
    await AgentConversation.collection.insertOne({ orgId: org, ...carrying('agent-1') });
    // A migrated copy's messages live in the sessions, so it alone does not count.
    await Conversation.collection.insertOne({ orgId: org, isMigrated: true, ...carrying('migrated-1') });

    const carried = await repo.listCarriedAttachments(org.toHexString(), ['chat-1', 'agent-1', 'migrated-1', 'none']);

    expect(carried.sort()).to.deep.equal(['agent-1', 'chat-1']);
  });

  it("a deleted record's text is in no stored citation or message document, read raw, and its sweeps use their indexes", async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const SECRET = 'Carol earns 185000';
    const [cit] = await repo.createCitations([{
      content: SECRET, chunkIndex: 1, citationType: 'vectordb|document',
      metadata: { orgId: org, recordId: 'gone', mimeType: 'm', recordName: `${SECRET}.pdf`, origin: 'UPLOAD', blockText: SECRET, sheetName: SECRET },
    }]);
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'q' },
    );
    await repo.appendMessages(s._id, org, [{
      messageType: 'bot_response', content: 'the answer', createdAt: new Date(), updatedAt: new Date(),
      citations: [{ citationId: cit!._id }],
      parts: [{ type: 'tool_call', toolCallId: 't', toolName: 'search', status: 'completed', resultPreview: SECRET, resultSummary: SECRET, resultView: { rows: [[SECRET]] } }],
      sourcesRead: { recordIds: ['gone'], complete: true },
    } as never]);

    await repo.redactRecordText(org, ['gone']);

    const rawCitation = await mongoose.connection.collection('citations').findOne({ _id: new mongoose.Types.ObjectId(cit!._id) });
    expect(JSON.stringify(rawCitation)).to.not.include('185000');
    expect(rawCitation!.metadata).to.include({ recordId: 'gone', recordDeleted: true });
    const rawRows = await mongoose.connection.collection('chatSessionMessages').find({ sessionId: new mongoose.Types.ObjectId(s._id) }).toArray();
    expect(JSON.stringify(rawRows)).to.not.include('185000');
    expect(rawRows.map((r) => r.content)).to.include('the answer');

    // Other answers of the org that read other records: an org-wide plan reads them all, the record-reading index none.
    await repo.appendMessages(s._id, org, Array.from({ length: 60 }, (_, i) => ({
      messageType: 'bot_response', content: `other ${String(i)}`, createdAt: new Date(), updatedAt: new Date(),
      sourcesRead: { recordIds: [`other-${String(i)}`], complete: true },
    })) as never);
    const reading = await ChatSessionMessage.find({ orgId: new mongoose.Types.ObjectId(org), 'sourcesRead.recordIds': { $in: ['gone'] } }).explain('queryPlanner') as unknown as { queryPlanner: { winningPlan: unknown } };
    expect(JSON.stringify(reading.queryPlanner.winningPlan)).to.include('"indexName":"orgId_1_sourcesRead.recordIds_1"');
    // The sweep's walk over the answers that say what they read, in id order.
    const walk = await ChatSessionMessage.find({ orgId: new mongoose.Types.ObjectId(org), 'sourcesRead.recordIds': { $exists: true }, _id: { $gt: new mongoose.Types.ObjectId() } })
      .sort({ _id: 1 }).hint({ orgId: 1, _id: 1 }).limit(500).explain('queryPlanner');
    expect(JSON.stringify(walk)).to.not.include('COLLSCAN');
    expect(JSON.stringify(walk)).to.not.include('"stage":"SORT"');
    const cited = await mongoose.connection.collection('citations').find({ 'metadata.orgId': org, 'metadata.recordId': { $gt: 'a' } }).sort({ 'metadata.recordId': 1 }).explain('queryPlanner');
    expect(JSON.stringify(cited)).to.not.include('COLLSCAN');
  });

  it("a legacy chat not dropped yet that cites a deleted record loses every tool result it holds; one that does not is left", async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId();
    const SECRET = 'Carol earns 185000';
    const [cit] = await repo.createCitations([{
      content: SECRET, chunkIndex: 1, citationType: 'vectordb|document',
      metadata: { orgId: org.toHexString(), recordId: 'gone', mimeType: 'm', recordName: 'n', origin: 'UPLOAD' },
    }]);
    const tool = (text: string) => ({ type: 'tool_call', toolName: 'search', resultPreview: text, resultView: { rows: [[text]] } });
    const legacyChat = (citing: boolean) => ({
      orgId: org,
      messages: [
        { messageType: 'user_query', content: 'q' },
        { messageType: 'bot_response', content: 'the answer', parts: [tool(SECRET), { type: 'text', content: 'the answer' }], ...(citing ? { citations: [{ citationId: new mongoose.Types.ObjectId(cit!._id) }] } : {}) },
        { messageType: 'bot_response', content: 'older', parts: [tool(SECRET)] },
      ],
    });
    const chat = await Conversation.collection.insertOne(legacyChat(true));
    const agentChat = await AgentConversation.collection.insertOne({ ...legacyChat(true), isMigrated: true });
    const other = await Conversation.collection.insertOne(legacyChat(false));

    expect(await repo.redactRecordText(org.toHexString(), ['gone'])).to.deep.equal({ citations: 1, messages: 4 });

    for (const [model, id] of [[Conversation, chat.insertedId], [AgentConversation, agentChat.insertedId]] as const) {
      const raw = await (model as typeof Conversation).collection.findOne({ _id: id });
      expect(JSON.stringify(raw)).to.not.include('185000');
      expect(raw!.messages[1].parts).to.deep.equal([{ type: 'tool_call', toolName: 'search' }, { type: 'text', content: 'the answer' }]);
    }
    expect(JSON.stringify(await Conversation.collection.findOne({ _id: other.insertedId }))).to.include('185000');
    expect(await repo.redactRecordText(org.toHexString(), ['gone'])).to.deep.equal({ citations: 0, messages: 0 });
  });

  it("a regenerate that replaced an answer's parts while a deleted record was being redacted is kept, not overwritten with the old parts", async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'q' },
    );
    const [row] = await repo.appendMessages(s._id, org, [{
      messageType: 'bot_response', content: 'old answer', createdAt: new Date(), updatedAt: new Date(),
      parts: [{ type: 'tool_call', toolName: 'search', resultPreview: 'old text' }, { type: 'text', content: 'old answer' }],
      sourcesRead: { recordIds: ['gone'], complete: true },
    } as never]);
    const regenerated = [{ type: 'tool_call', toolName: 'search', resultPreview: 'new text' }, { type: 'text', content: 'new answer' }];
    const realFind = ChatSessionMessage.find.bind(ChatSessionMessage);
    // The first page read that carries `parts`: the regenerate lands once, between it and the write.
    let landed = false;
    const find = sinon.stub(ChatSessionMessage, 'find').callsFake(((...args: Parameters<typeof ChatSessionMessage.find>) => {
      const query = realFind(...args);
      const projection = args[1] as Record<string, unknown> | undefined;
      if (projection?.['parts'] !== 1 || landed) return query;
      landed = true;
      const exec = query.exec.bind(query);
      query.exec = (async () => {
        const rows = await exec();
        // row-writer-exempt: the test plays a regenerate landing mid-redaction
        await ChatSessionMessage.collection.updateOne({ _id: new mongoose.Types.ObjectId(row!._id) }, { $set: { parts: regenerated } });
        return rows;
      }) as never;
      return query;
    }) as never);
    try {
      expect(await repo.redactRecordText(org, ['gone'])).to.deep.equal({ citations: 0, messages: 1 });
    } finally {
      find.restore();
    }
    const raw = await ChatSessionMessage.collection.findOne({ _id: new mongoose.Types.ObjectId(row!._id) });
    expect(raw!.parts).to.deep.equal([{ type: 'tool_call', toolName: 'search' }, { type: 'text', content: 'new answer' }]);
  });

  it('a row pass that fails after the saved searches were dropped leaves the citations unmarked, so the sweep finds the record again', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const [cit] = await repo.createCitations([{
      content: 'Carol earns 185k', chunkIndex: 1, citationType: 'vectordb|document',
      metadata: { orgId: org, recordId: 'gone', mimeType: 'm', recordName: 'n', origin: 'UPLOAD' },
    }] as never);
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'q' },
    );
    await repo.appendMessages(s._id, org, [{
      messageType: 'bot_response', content: 'answer', createdAt: new Date(), updatedAt: new Date(),
      citations: [{ citationId: cit!._id }], parts: [{ type: 'tool_call', toolName: 'search', resultPreview: 'Carol earns 185k' }],
    } as never]);
    // The row pass after the caller's hook fails (the store went away).
    let armed = false;
    const realFind = ChatSessionMessage.find.bind(ChatSessionMessage);
    const find = sinon.stub(ChatSessionMessage, 'find').callsFake(((...args: Parameters<typeof ChatSessionMessage.find>) => {
      if (armed) throw new Error('store down');
      return realFind(...args);
    }) as never);
    let failed = false;
    try {
      await repo.redactRecordText(org, ['gone'], { beforeMarking: async () => { armed = true; } });
    } catch {
      failed = true;
    } finally {
      find.restore();
    }
    expect(failed).to.equal(true);
    const [still] = await repo.getCitations([cit!._id], org);
    expect(still!.metadata).to.not.have.property('recordDeleted');
    expect((await repo.listCitedRecordIds(org, null, 100)).recordIds).to.include('gone');
  });

  for (const when of ['before', 'after'] as const) {
    it(`a regenerate landing ${when} the page read, whose answer reads another record only, keeps its tool results`, async () => {
      const repo = new MongoConversationRepository();
      const org = new mongoose.Types.ObjectId().toHexString();
      const user = new mongoose.Types.ObjectId().toHexString();
      const s = await repo.openSession(
        { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
        { messageType: 'user_query', content: 'q' },
      );
      const [row] = await repo.appendMessages(s._id, org, [{
        messageType: 'bot_response', content: 'old answer', createdAt: new Date(), updatedAt: new Date(),
        parts: [{ type: 'tool_call', toolName: 'search', resultPreview: 'old text' }, { type: 'text', content: 'old answer' }],
        sourcesRead: { recordIds: ['gone'], complete: true },
      } as never]);
      const regenerated = [{ type: 'tool_call', toolName: 'search', resultPreview: 'kept text' }, { type: 'text', content: 'new answer' }];
      // row-writer-exempt: the test plays a regenerate landing mid-redaction
      const regenerate = () => ChatSessionMessage.collection.updateOne(
        { _id: new mongoose.Types.ObjectId(row!._id) },
        { $set: { parts: regenerated, sourcesRead: { recordIds: ['kept'], complete: true } } },
      );
      const realFind = ChatSessionMessage.find.bind(ChatSessionMessage);
      const find = sinon.stub(ChatSessionMessage, 'find').callsFake(((...args: Parameters<typeof ChatSessionMessage.find>) => {
        const query = realFind(...args);
        const projection = args[1] as Record<string, unknown> | undefined;
        if (projection?.['parts'] !== 1) return query;
        const exec = query.exec.bind(query);
        query.exec = (async () => {
          if (when === 'before') await regenerate();
          const rows = await exec();
          if (when === 'after') await regenerate();
          return rows;
        }) as never;
        return query;
      }) as never);
      try {
        expect(await repo.redactRecordText(org, ['gone'])).to.deep.equal({ citations: 0, messages: 0 });
      } finally {
        find.restore();
      }
      const raw = await ChatSessionMessage.collection.findOne({ _id: new mongoose.Types.ObjectId(row!._id) });
      expect(raw!.parts).to.deep.equal(regenerated);
    });
  }
});

