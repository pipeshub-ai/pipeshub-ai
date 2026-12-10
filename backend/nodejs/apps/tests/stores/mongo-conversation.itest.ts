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
import { MongoConversationRepository, UNLINK_BATCH } from '../../src/libs/repositories/conversation/mongo';
import { describeConversationContract } from './contract/conversation.contract';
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

  describeConversationContract({
    repo: new MongoConversationRepository(),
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

    const cleared = await repo.setSharing(scope, s._id, { isShared: false, sharedWith: [], clearShareLink: true });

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
      const unlinked = await repo.unlinkProject(String(project));
      expect(find.callCount, 'more than one batch').to.be.greaterThan(2);
      expect(unlinked).to.have.length(all.length - 2);
      expect(unlinked).to.have.members(all.filter((id) => id !== moved && id !== removed));
    } finally {
      find.restore();
    }
    expect(await ChatSession.countDocuments({ projectId: project })).to.equal(0);
    expect(String((await ChatSession.findById(moved).lean())!.projectId)).to.equal(String(elsewhere));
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
});
