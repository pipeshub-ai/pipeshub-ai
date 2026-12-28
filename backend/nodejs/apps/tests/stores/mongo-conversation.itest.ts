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
import { RedactedRecord } from '../../src/modules/enterprise_search/schema/redacted.record.schema';
import sinon from 'sinon';
import { ChatSession } from '../../src/modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../src/modules/enterprise_search/schema/chat.session.message.schema';
import { Conversation } from '../../src/modules/enterprise_search/schema/conversation.schema';
import { AgentConversation } from '../../src/modules/enterprise_search/schema/agent.conversation.schema';
import { MongoService } from '../../src/libs/services/mongo.service';
import { ConflictError } from '../../src/libs/repositories/errors';
import { MongoUnitOfWork, sessionOf } from '../../src/libs/repositories/mongo';
import { transactionWrites } from '../../src/libs/repositories/agent-harness/transaction-writes/mongo';
import { inMongoDurableTransaction } from '../../src/libs/repositories/agent-harness/durable-transaction/mongo';
import type { Tx } from '../../src/libs/repositories/uow';
import { MongoConversationRepository, UNLINK_BATCH } from '../../src/libs/repositories/conversation/mongo';
import { describeConversationContract } from './contract/conversation.contract';
import { describeCitationVerificationContract } from './contract/citation-verification.contract';
import { MongoCitationVerificationStore } from '../../src/libs/repositories/citation-verification/mongo';
import { CitationVerificationModel } from '../../src/modules/enterprise_search/schema/citation.verification.schema';
import { planOf, readsOf, seedProjectWorld, type ProjectWorld } from './project-sections-world';
import { Logger } from '../../src/libs/services/logger.service';
import {
  OWN_PROJECT_CHATS_INDEX,
  PROJECT_LIST_INDEX,
  SHARED_PROJECT_CHATS_INDEX,
  forgetMissingIndexWarnings,
} from '../../src/libs/repositories/conversation/list/mongo-hints';
import { describeConversationChangeContract } from './contract/conversation-changes.contract';
import { describeMemoryServeGateContract } from './contract/memory-serve-gate.contract';
import { describeChatRecordsContract } from './contract/chat-records.contract';
import { describePartRegistryContract } from '../modules/agent-harness/support/part-registry-contract';
import { describeMemoryPartsContract, type MemoryPartsFixture } from './contract/memory-parts.contract';
import { describeAnswerOwnWordsContract } from './contract/memory-answers-own-words.contract';
import { MongoPartRegistry } from '../../src/libs/repositories/agent-harness/memory-parts/mongo';
import { MongoMemoryIndexFeed } from '../../src/libs/repositories/agent-harness/memory-index-feed/mongo';
import { MongoOutboxRepository } from '../../src/libs/repositories/outbox/mongo';
import { BrokerTopic } from '../../src/libs/types/messaging.types';
import { AgentMemoryPartHolderModel } from '../../src/libs/repositories/agent-harness/memory-parts/schema/memory-parts.schema';
import { registrationOf } from '../../src/modules/agent-harness/domain/memory-parts';
import { makeOrgContext, runWithOrgContext } from '../../src/libs/context/orgContext';
import { THREAD_LINES_OPEN, TYPED_AFTER_LINES } from '../../src/libs/utils/thread-text';
import { OutboxEvent } from '../../src/libs/repositories/outbox/schema/outbox.schema';
import { copySessionUpToMessage } from '../../src/modules/enterprise_search/utils/fork-conversation';
import { retireRows, setMessageFields } from '../../src/libs/repositories/conversation/row-writer/mongo';
import type { ConversationChange, ConversationListSection } from '../../src/libs/repositories/conversation';
import { CONVERSATION_ORG_ARGS, OrgLedger, inOrg, scoped } from './pg-store-harness';
import { mostExamined } from './most-examined';
import { CURRENT_REDACTION_VERSION } from '../../src/libs/repositories/conversation/record-redaction';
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
  describeChatRecordsContract({
    repo: scoped(new MongoConversationRepository(), ledger, CONVERSATION_ORG_ARGS),
    newId: () => new mongoose.Types.ObjectId().toHexString(),
  });

  describe('citation verification contract (CIT-03)', () => {
    describeCitationVerificationContract({
      store: new MongoCitationVerificationStore(),
      newOrg: () => new mongoose.Types.ObjectId().toHexString(),
      countRows: (orgId) => CitationVerificationModel.countDocuments({ orgId }),
      plantRow: async (orgId, citationId, asOrg) => {
        await CitationVerificationModel.collection.insertOne({
          _id: `${orgId}:${citationId}`, orgId: asOrg, citationId, status: 'verified', lastVerifiedAt: null, verifiedRevision: null,
          checks: [], policy: { mode: 'on_event', maxAgeMs: null }, lastAttemptAt: null, lastAttemptStatus: null, version: 1,
        } as never);
      },
    });
  });

  describeConversationContract({
    repo: scoped(new MongoConversationRepository(), ledger, CONVERSATION_ORG_ARGS),
    unbound: new MongoConversationRepository(),
    uow: new MongoUnitOfWork(rsAvailable),
    transactional: rsAvailable,
    editionPolicies: true,
    aclVersions: true,
    newId: () => new mongoose.Types.ObjectId().toHexString(),
    verifications: new MongoCitationVerificationStore(),
    storeRawAppliedFilters: async (sessionId, appliedFilters) => {
      const { matchedCount } = await ChatSessionMessage.collection.updateMany(
        { sessionId: new mongoose.Types.ObjectId(sessionId) },
        { $set: { appliedFilters } },
      );
      expect(matchedCount).to.be.greaterThan(0);
    },
    storeRawRedactionVersion: async (orgId, recordId, version) => {
      const { matchedCount } = await RedactedRecord.collection.updateOne(
        { _id: `${orgId}/${recordId}` as never },
        { $set: { version, doneAt: new Date() }, $unset: { request: '' } },
      );
      expect(matchedCount).to.equal(1);
    },
  });

  describeMemoryServeGateContract({
    repo: scoped(new MongoConversationRepository(), ledger, CONVERSATION_ORG_ARGS),
    newId: () => new mongoose.Types.ObjectId().toHexString(),
  });

  describeConversationChangeContract({
    repo: scoped(
      new MongoConversationRepository(),
      ledger,
      CONVERSATION_ORG_ARGS,
    ),
    uow: new MongoUnitOfWork(rsAvailable),
    transactional: rsAvailable,
    newId: () => new mongoose.Types.ObjectId().toHexString(),
    changeRowsOf: async (orgId, sessionId) =>
      (
        await OutboxEvent.find({
          orderingKey: `conversation:${orgId}:${sessionId}`,
        })
          .sort({ createdAt: 1, _id: 1 })
          .lean()
      ).map(
        (row) =>
          (JSON.parse(row.value) as { payload: ConversationChange }).payload,
      ),
    breakChangeRows: () => {
      const stub = sinon
        .stub(OutboxEvent, 'insertMany')
        .rejects(new Error('the outbox is down'));
      return () => stub.restore();
    },
    betweenReads: async (read, write) => {
      // The write lands right after the messages were read, so whatever is read of their sessions comes after it.
      const find = ChatSessionMessage.find.bind(ChatSessionMessage);
      let wrote = false;
      const stub = sinon.stub(ChatSessionMessage, 'find').callsFake(((
        ...args: Parameters<typeof ChatSessionMessage.find>
      ) => {
        const query = find(...args);
        const exec = query.exec.bind(query);
        query.exec = (async () => {
          const rows = await exec();
          if (!wrote) {
            wrote = true;
            stub.restore();
            await write();
          }
          return rows;
        }) as typeof query.exec;
        return query;
      }) as never);
      try {
        const out = await read();
        expect(wrote, 'the write landed between the reads').to.equal(true);
        return out;
      } finally {
        stub.restore();
      }
    },
    shareAsEdition: async (orgId, sessionId, share) => {
      await ChatSession.collection.updateOne(
        {
          _id: new mongoose.Types.ObjectId(sessionId),
          orgId: new mongoose.Types.ObjectId(orgId),
        },
        {
          $set: { isShared: true },
          $push: {
            sharedWith: {
              $each: [
                {
                  principalType: 'user',
                  userId: new mongoose.Types.ObjectId(share.userId),
                  accessLevel: 'read',
                },
                {
                  principalType: 'team',
                  teamId: share.teamId,
                  accessLevel: 'read',
                },
              ],
            },
          },
        } as never,
      );
    },
    rawMemoryOn: async (sessionId) =>
      ((
        await ChatSession.collection.findOne({
          _id: new mongoose.Types.ObjectId(sessionId),
        })
      )?.['memoryOn'] as boolean | undefined) ?? null,
    classicFork: async (sourceId, orgId, userId, messageId) => {
      const source = await ChatSession.findById(sourceId).lean();
      const out = await inOrg(orgId, () =>
        copySessionUpToMessage(source as never, messageId, userId, orgId, {
          sessionType: 'chat',
        }),
      );
      return String(out.conversation._id);
    },
    countStatements: async (fn) => {
      let statements = 0;
      mongoose.set('debug', () => {
        statements += 1;
      });
      try {
        return { out: await fn(), statements };
      } finally {
        mongoose.set('debug', false);
      }
    },
  });

  const partsFixture: MemoryPartsFixture = {
    repo: new MongoConversationRepository(),
    registry: new MongoPartRegistry(),
    docStore: 'mongo',
    marking: {
      registry: (marks) => new MongoPartRegistry(marks),
      feed: new MongoMemoryIndexFeed(),
      outbox: new MongoOutboxRepository(),
      wakeUps: (partitionKey) => OutboxEvent.countDocuments({ topic: BrokerTopic.MEMORY_INDEX_EVENTS, key: partitionKey }),
    },
    newId: () => new mongoose.Types.ObjectId().toHexString(),
    rewritePartsLikeOldCode: async (orgId, messageId, parts) => {
      const { modifiedCount } = await ChatSessionMessage.collection.updateOne(
        { _id: new mongoose.Types.ObjectId(messageId), orgId: new mongoose.Types.ObjectId(orgId) },
        { $set: { parts } },
      );
      expect(modifiedCount).to.equal(1);
    },
    dropContentRow: async (orgId, contentKey) => {
      const { deletedCount } = await mongoose.connection
        .collection<{ _id: string }>('agentMemoryParts')
        .deleteOne({ _id: `${orgId}:${contentKey}` });
      expect(deletedCount).to.equal(1);
    },
    standalone: () => process.env.REPLICA_SET_AVAILABLE !== 'true',
    dropHolderRow: async (orgId, sessionId, messageId) => {
      const { deletedCount } = await mongoose.connection
        .collection<{ _id: string }>('agentMemoryPartHolders')
        .deleteOne({ _id: `${orgId}:${sessionId}:${messageId}` });
      expect(deletedCount).to.equal(1);
    },
    rewriteLikeOldCode: async (orgId, messageId, text) => {
      const { modifiedCount } = await ChatSessionMessage.collection.updateOne(
        { _id: new mongoose.Types.ObjectId(messageId), orgId: new mongoose.Types.ObjectId(orgId) },
        { $set: { content: text } },
      );
      expect(modifiedCount).to.equal(1);
    },
  };
  describeMemoryPartsContract(partsFixture);
  describeAnswerOwnWordsContract(partsFixture);
  describePartRegistryContract(partsFixture);

  it('an edit says who wrote the new text on a row whose stored metadata is null', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'q' },
    );
    const [row] = await repo.listMessages(s._id, { orgId: org });
    await ChatSessionMessage.collection.updateOne({ _id: new mongoose.Types.ObjectId(row!.dto._id) }, { $set: { metadata: null } });
    const edited = await inOrg(org, () =>
      repo.updateUserQueryContent(row!.dto._id, org, s._id, 'edited', undefined, undefined, { userId: user, saidBy: user }),
    );
    expect(edited).to.include({ content: 'edited' });
    expect(edited!.metadata?.partAuthorId).to.equal(user);
  });

  it('without transactions, a put that writes back a lost holder\'s content between the repair\'s check and its delete keeps the holder', async () => {
    const registry = new MongoPartRegistry();
    const org = new mongoose.Types.ObjectId().toHexString();
    const registration = registrationOf(
      's1',
      'author',
      { messageId: 'm1', messageType: 'user_query', content: 'restored meanwhile', createdAt: 1_000 },
      { contentRev: 0, suspended: false, projectId: null, agentKey: null },
    )!;
    const before = process.env.REPLICA_SET_AVAILABLE;
    process.env.REPLICA_SET_AVAILABLE = 'false';
    try {
      await runWithOrgContext(makeOrgContext({ orgId: org, userId: org, kind: 'user', source: 'jwt' }), async () => {
        await registry.putHolders(org, [registration]);
        await partsFixture.dropContentRow!(org, registration.part.contentKey);
        // The put runs just before the repair's delete: after the repair found the content gone.
        const deleteMany = AgentMemoryPartHolderModel.deleteMany.bind(AgentMemoryPartHolderModel);
        const raced = sinon.stub(AgentMemoryPartHolderModel, 'deleteMany').callsFake(((filter: never) => {
          raced.restore();
          return registry.putHolders(org, [registration]).then(() => deleteMany(filter));
        }) as never);
        await registry.repairOrphans(org);
        expect(await registry.counts(org)).to.deep.equal({ parts: 1, holders: 1 });
        expect(await registry.holdersOfSession(org, 's1')).to.have.length(1);
      });
    } finally {
      sinon.restore();
      if (before === undefined) delete process.env.REPLICA_SET_AVAILABLE;
      else process.env.REPLICA_SET_AVAILABLE = before;
    }
  });

  it("the audience descriptor names an edition's team share rows, and a row with neither a person nor a team names nobody", async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const bob = new mongoose.Types.ObjectId();
    const s = await repo.openSession(
      {
        orgId: org,
        userId: user,
        initiator: user,
        lastActivityAt: 1,
        status: 'Complete',
        sessionType: 'chat',
      },
      { messageType: 'user_query', content: 'q' },
    );
    // As an edition's sharing stores them, past this schema: a team row, a row naming nobody, a person.
    await ChatSession.collection.updateOne(
      { _id: new mongoose.Types.ObjectId(s._id) },
      {
        $set: {
          isShared: true,
          sharedWith: [
            { principalType: 'team', teamId: 't2', accessLevel: 'read' },
            { accessLevel: 'read' },
            { teamId: 't1' },
            { userId: bob, accessLevel: 'read' },
          ],
        },
      },
    );
    const [row] = await repo.listMessages(s._id, { orgId: org });
    const [v] = await inOrg(org, () =>
      repo.currentPartVersions(org, [row!.dto._id]),
    );
    expect(v!.session.audience).to.deep.equal({
      owner: user,
      shareUsers: [bob.toHexString()],
      shareTeams: ['t1', 't2'],
    });
  });

  // Transactions need a replica set; the standalone job registers nothing here (it fails on a skip).
  if (rsAvailable)
    it("a copy whose transaction began before its source's memory switch was turned off retries and comes out off", async () => {
      const repo = new MongoConversationRepository();
      const org = new mongoose.Types.ObjectId().toHexString();
      const user = new mongoose.Types.ObjectId().toHexString();
      const base = {
        orgId: org,
        userId: user,
        initiator: user,
        lastActivityAt: 1,
        status: 'Complete',
        sessionType: 'chat',
      } as const;
      const source = await repo.createSession({ ...base, title: 'source' });
      const copyId = new mongoose.Types.ObjectId().toHexString();
      let attempts = 0;
      await new MongoUnitOfWork(true).run(async (tx) => {
        attempts += 1;
        // The copy's snapshot starts here, with memory on.
        await ChatSession.findOne(
          { _id: source._id },
          { _id: 1 },
          { session: sessionOf(tx) },
        ).lean();
        if (attempts === 1) {
          // Another person's request turns the switch off and commits while the copy's transaction is open.
          expect(
            await inOrg(org, () =>
              repo.setMemoryOn(source._id, { orgId: org, userId: user }, false),
            ),
          ).to.equal(true);
        }
        await repo.createSession(
          { ...base, id: copyId, title: 'copy', copyOf: source._id },
          tx,
        );
      });
      expect(attempts, 'the copy conflicted and retried').to.equal(2);
      const raw = await ChatSession.collection.findOne({
        _id: new mongoose.Types.ObjectId(copyId),
      });
      expect(raw?.memoryOn).to.equal(false);
    });

  it("an edition's text write through setMessageFields moves the revision and writes its row, for a path inside the text or an unset of it", async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      {
        orgId: org,
        userId: user,
        initiator: user,
        lastActivityAt: 1,
        status: 'Complete',
        sessionType: 'chat',
      },
      { messageType: 'user_query', content: 'q' },
    );
    const [a] = await repo.appendMessages(s._id, org, [
      {
        messageType: 'bot_response',
        content: 'answer',
        parts: [{ type: 'text', content: 'answer' }],
      } as never,
    ]);
    const rev = async () =>
      (await inOrg(org, () => repo.currentPartVersions(org, [a!._id])))[0]
        ?.contentRev;
    const rows = async () =>
      (
        await OutboxEvent.find({
          orderingKey: `conversation:${org}:${s._id}`,
          value: { $regex: 'messages.rewritten' },
        }).lean()
      ).length;
    expect(
      await inOrg(org, () =>
        setMessageFields(
          s._id,
          org,
          { _id: a!._id },
          { 'parts.0.content': 'edited' },
        ),
      ),
    ).to.equal(true);
    expect([await rev(), await rows()]).to.deep.equal([1, 1]);
    const stored = async () => ChatSessionMessage.findById(a!._id).lean<{ content?: string; status?: string; parts: Array<{ content: string }> }>();
    expect((await stored())?.parts[0]?.content, 'the path was written').to.equal('edited');
    // The same text written again is the same version: no new revision, no row.
    expect(
      await inOrg(org, () =>
        setMessageFields(s._id, org, { _id: a!._id }, { 'parts.0.content': 'edited' }),
      ),
    ).to.equal(true);
    expect([await rev(), await rows()], 'same text again').to.deep.equal([1, 1]);
    // Text that differs only by U+0000 is the same text on PostgreSQL, which cannot hold it: the same version here too.
    expect(
      await inOrg(org, () =>
        setMessageFields(s._id, org, { _id: a!._id }, { 'parts.0.content': 'edi\u0000ted' }),
      ),
    ).to.equal(true);
    expect([await rev(), await rows()], 'differs only by NUL').to.deep.equal([1, 1]);
    expect((await stored())?.parts[0]?.content, 'kept as written').to.equal('edi\u0000ted');
    expect(
      await inOrg(org, () =>
        setMessageFields(
          s._id,
          org,
          { _id: a!._id },
          { status: 'stopped' },
          null,
          ['content'],
        ),
      ),
    ).to.equal(true);
    expect([await rev(), await rows()]).to.deep.equal([2, 2]);
    expect(await stored(), 'content removed, status set').to.not.have.property('content');
    expect((await stored())?.status).to.equal('stopped');
    const named = (
      await OutboxEvent.find({ orderingKey: `conversation:${org}:${s._id}`, value: { $regex: 'messages.rewritten' } }).lean()
    ).map((r) => (JSON.parse(r.value) as { payload: ConversationChange }).payload.messageIds);
    expect(named, 'each notice names the row').to.deep.equal([[a!._id], [a!._id]]);
    expect(
      await inOrg(org, () =>
        setMessageFields(s._id, org, { _id: a!._id }, {}, null, ['content']),
      ),
    ).to.equal(true);
    expect([await rev(), await rows()], 'an unset of what is already gone').to.deep.equal([2, 2]);
    // A write that changes a field that is not text: the field changes, the version does not.
    expect(
      await inOrg(org, () =>
        setMessageFields(s._id, org, { _id: a!._id }, {}, null, ['status']),
      ),
    ).to.equal(true);
    expect((await ChatSessionMessage.findById(a!._id).lean())?.status).to.equal(undefined);
    expect([await rev(), await rows()], 'not a text write').to.deep.equal([
      2, 2,
    ]);
  });

  // Transactions need a replica set; the standalone job registers nothing here (it fails on a skip).
  for (const [batched, empty] of rsAvailable ? ([[false, 'builder'], [true, 'builder'], [false, 'list'], [true, 'list'], [false, 'rows'], [true, 'rows']] as const) : [])
    it(`a second append (${empty}) is checked against the counters, even on a session this unit bound${batched ? ' (writes batched)' : ''}`, async () => {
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
      let firstRows: unknown[] | null = null;
      let secondRefusedBeforeItReturned: unknown = null;
      const work = async (tx: Tx) => {
        firstRows = await repo.appendDurableRows(ref, [{ messageType: 'user_query', content: 'q' } as never], { accounted: held, ledgerAfter }, tx);
        // The same held counters again: they are stale now, and this call itself refuses them (not a later flush).
        await repo
          .appendDurableRows(ref, empty === 'list' ? [] : empty === 'rows' ? [{ messageType: 'bot_response', content: 'a' } as never] : { citations: [], build: () => [] }, { accounted: held, ledgerAfter, state: { status: 'Complete' } }, tx)
          .catch((e: unknown) => {
            secondRefusedBeforeItReturned = e;
            throw e;
          });
      };
      // As when the harness's bind created or bound the session in this unit: its held counters are taken as current.
      const owns = sinon.stub(transactionWrites, 'owns').returns(true);
      const refused = await (batched ? inMongoDurableTransaction(work, { batchWrites: true }) : new MongoUnitOfWork(true).run(work))
        .then(() => null, (e: unknown) => e)
        .finally(() => owns.restore());
      expect(owns.called, 'the owned path was taken').to.equal(true);
      expect(firstRows, 'the first append returned its row').to.have.length(1);
      expect(secondRefusedBeforeItReturned, 'the second call itself refused').to.be.instanceOf(ConflictError);
      expect(refused, 'and it escaped the unit').to.equal(secondRefusedBeforeItReturned);
    });

  // A replica set: there the change row's own transaction is what the cleanup could end.
  if (rsAvailable)
    it('a Compare-branch cleanup that fails after the repository committed its own unit undoes neither an archive nor a delete', async () => {
      const repo = new MongoConversationRepository();
      const org = new mongoose.Types.ObjectId().toHexString();
      const user = new mongoose.Types.ObjectId().toHexString();
      const make = () => repo.createSession({ orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' });
      const [archived, deleted] = [await make(), await make()];
      // As a server error would: the cleanup's failure ends the transaction it ran in.
      const cleanup = sinon.stub(MongoConversationRepository.prototype, 'discardBranches').callsFake((async (...args: unknown[]) => {
        const session = sessionOf(args[3] as never);
        if (session?.inTransaction()) await session.abortTransaction();
        throw new Error('branch cleanup failed');
      }) as never);
      let answers: [unknown, unknown];
      try {
        // No caller unit: the repository's own unit commits, then the cleanup runs and fails.
        answers = [
          await inOrg(org, () => repo.setArchived({ kind: 'chat' }, archived._id, org, { by: user }), user),
          await inOrg(org, () => repo.softDelete(deleted._id, { orgId: org, userId: user }), user),
        ];
      } finally {
        cleanup.restore();
      }
      expect(cleanup.callCount, 'the cleanup ran for both').to.equal(2);
      expect((answers[0] as { isArchived?: boolean } | null)?.isArchived, 'the archive answers with the archived chat').to.equal(true);
      expect((answers[1] as { session?: { isDeleted?: boolean } } | null)?.session?.isDeleted, 'the delete answers with the deleted chat').to.equal(true);
      const noticed = async (id: string) =>
        (await OutboxEvent.find({ orderingKey: `conversation:${org}:${id}` }).lean()).map((r) => (JSON.parse(r.value) as { payload: ConversationChange }).payload.kind);
      expect(await noticed(archived._id)).to.include('session.visibility');
      expect(await noticed(deleted._id)).to.include('session.deleted');
      expect((await ChatSession.findById(archived._id).lean())?.isArchived, 'archived').to.equal(true);
      expect((await ChatSession.findById(deleted._id).lean())?.isDeleted, 'deleted').to.equal(true);
    });

  if (rsAvailable)
    it("a Compare-branch cleanup that fails undoes neither an archive nor a delete made in the caller's unit", async () => {
      const repo = new MongoConversationRepository();
      const org = new mongoose.Types.ObjectId().toHexString();
      const user = new mongoose.Types.ObjectId().toHexString();
      const make = () => repo.createSession({ orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' });
      const [archived, deleted] = [await make(), await make()];
      const cleanup = sinon.stub(MongoConversationRepository.prototype, 'discardBranches').callsFake((async (...args: unknown[]) => {
        const session = sessionOf(args[3] as never);
        if (session?.inTransaction()) await session.abortTransaction();
        throw new Error('branch cleanup failed');
      }) as never);
      try {
        await inOrg(org, () => new MongoUnitOfWork(true).run(async (tx) => {
          await repo.setArchived({ kind: 'chat' }, archived._id, org, { by: user }, tx);
          await repo.softDelete(deleted._id, { orgId: org, userId: user }, tx);
        }), user);
      } finally {
        cleanup.restore();
      }
      expect(cleanup.callCount, 'the cleanup ran for both, after the commit').to.equal(2);
      expect((await ChatSession.findById(archived._id).lean())?.isArchived, 'archived').to.equal(true);
      expect((await ChatSession.findById(deleted._id).lean())?.isDeleted, 'deleted').to.equal(true);
    });

  it('a positional text write moves the revision and tells readers; unsetting an index past the end changes nothing', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'bot_response', content: 'x', parts: [{ type: 'text', content: 'X' }], createdAt: new Date(), updatedAt: new Date() } as never,
    );
    const [m] = await repo.listMessages(s._id, { orgId: org });
    const id = m!.dto._id;
    const state = async () => {
      const row = await ChatSessionMessage.findById(id).select('+contentRev').lean<{ parts: Array<{ content: string }>; contentRev?: number }>();
      const notices = (await OutboxEvent.find({ orderingKey: `conversation:${org}:${s._id}`, value: { $regex: 'messages.rewritten' } }).lean()).length;
      return [row?.parts.map((p) => p.content), row?.contentRev ?? 0, notices];
    };
    expect(await inOrg(org, () => setMessageFields(s._id, org, { _id: id, 'parts.type': 'text' }, { 'parts.$.content': 'Y' }), user)).to.equal(true);
    expect(await state(), 'positional write').to.deep.equal([['Y'], 1, 1]);
    expect(await inOrg(org, () => setMessageFields(s._id, org, { _id: id }, {}, null, ['parts.3']), user)).to.equal(true);
    expect(await state(), 'unset past the end').to.deep.equal([['Y'], 1, 1]);
  });

  // Standalone only, as above.
  if (!rsAvailable)
  it('a path write of text takes its revision in the same command: a text write right after it is a version of its own', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'bot_response', content: 'x', parts: [{ type: 'text', content: 'X' }], createdAt: new Date(), updatedAt: new Date() } as never,
    );
    const [m] = await repo.listMessages(s._id, { orgId: org });
    const id = m!.dto._id;
    // B is written right after A's first command reaches the server.
    const write = ChatSessionMessage.updateOne.bind(ChatSessionMessage);
    const stub = sinon.stub(ChatSessionMessage, 'updateOne').callsFake(((...args: Parameters<typeof ChatSessionMessage.updateOne>) => {
      stub.restore();
      const query = write(...args);
      const exec = query.exec.bind(query);
      query.exec = (async () => {
        const out = await exec();
        await inOrg(org, () => setMessageFields(s._id, org, { _id: id }, { 'parts.0.content': 'B' }), user);
        return out;
      }) as typeof query.exec;
      return query;
    }) as never);
    try {
      expect(await inOrg(org, () => setMessageFields(s._id, org, { _id: id }, { 'parts.0.content': 'A' }), user)).to.equal(true);
    } finally {
      stub.restore();
    }
    const row = await ChatSessionMessage.findById(id).select('+contentRev').lean<{ parts: Array<{ content: string }>; contentRev?: number }>();
    // X, A and B are three versions.
    expect([row?.parts[0]?.content, row?.contentRev]).to.deep.equal(['B', 2]);
  });

  // Standalone only: on a replica set the write and the edit are each a transaction, so one waits for the other.
  if (!rsAvailable)
  it('a text write that restores a question edited in between is a new version, and readers are told', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'A', createdAt: new Date(), updatedAt: new Date() } as never,
    );
    const [q] = await repo.listMessages(s._id, { orgId: org });
    const id = q!.dto._id;
    // The edit to B commits after the write of A read the row, before its write reaches the server.
    const write = ChatSessionMessage.updateOne.bind(ChatSessionMessage);
    const stub = sinon.stub(ChatSessionMessage, 'updateOne').callsFake(((...args: Parameters<typeof ChatSessionMessage.updateOne>) => {
      stub.restore();
      const query = write(...args);
      const exec = query.exec.bind(query);
      query.exec = (async () => {
        await inOrg(org, () => repo.updateUserQueryContent(id, org, s._id, 'B'), user);
        return exec();
      }) as typeof query.exec;
      return query;
    }) as never);
    try {
      expect(await inOrg(org, () => setMessageFields(s._id, org, { _id: id }, { content: 'A' }), user)).to.equal(true);
    } finally {
      stub.restore();
    }
    const row = await ChatSessionMessage.findById(id).select('+contentRev').lean();
    expect([row?.content, row?.contentRev]).to.deep.equal(['A', 2]);
    const kinds = (await OutboxEvent.find({ orderingKey: `conversation:${org}:${s._id}` }).sort({ createdAt: 1, _id: 1 }).lean())
      .map((r) => (JSON.parse(r.value) as { payload: ConversationChange }).payload.kind);
    expect(kinds).to.deep.equal(['messages.added', 'messages.rewritten', 'messages.rewritten']);
  });

  it('without a transaction, a removal says what a message came with that joined the answer after the removal read it', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'A', createdAt: new Date(), updatedAt: new Date() } as never,
    );
    const [answer] = await repo.appendMessages(s._id, org, [{ messageType: 'bot_response', content: 'ten days', createdAt: new Date(), updatedAt: new Date() } as never]);
    const id = answer!._id;
    // row-writer-exempt: a row from before labels, whose removal archives none
    await ChatSessionMessage.collection.updateOne({ _id: new mongoose.Types.ObjectId(id) }, { $unset: { labelVer: 1, provenance: 1, labelHistory: 1, sourcesRead: 1 } });
    const parts = [{ type: 'user_input', content: `${THREAD_LINES_OPEN}\nBot: 25 days.\n\n${TYPED_AFTER_LINES}and sick leave?`, messageSeq: 1 }];
    const read = ChatSessionMessage.findOne.bind(ChatSessionMessage);
    const stub = sinon.stub(ChatSessionMessage, 'findOne').callsFake(((...args: Parameters<typeof ChatSessionMessage.findOne>) => {
      stub.restore();
      const query = read(...args);
      const exec = query.exec.bind(query);
      query.exec = (async () => {
        const row = await exec();
        await setMessageFields(s._id, org, { _id: id }, { parts });
        return row;
      }) as typeof query.exec;
      return query;
    }) as never);
    try {
      expect((await inOrg(org, () => retireRows(s._id, org, [id], user), user)).ids).to.deep.equal([id]);
    } finally {
      stub.restore();
    }
    const row = await ChatSessionMessage.findById(id).select('+carriedThread').lean();
    expect(row).to.deep.include({ content: '', parts: [], carriedThread: true });
  });

  it('an unshare of a chat whose stored share rows the schema would cast differently (no _id, an undeclared field, no accessLevel) still writes', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const bob = new mongoose.Types.ObjectId();
    const s = await repo.createSession({ orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' });
    // As an edition or an older build stored them: raw, past the schema.
    await ChatSession.collection.updateOne(
      { _id: new mongoose.Types.ObjectId(s._id) },
      // one row with a field the schema does not declare, one from before `accessLevel` was stored
      { $set: { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read', grantedVia: 'team-1' }, { userId: new mongoose.Types.ObjectId() }] } },
    );
    const cleared = await inOrg(org, () => repo.setSharing({ kind: 'chat' }, s._id, { isShared: false, sharedWith: [], orgId: org }), user);
    expect(cleared, 'the unshare answers').to.not.equal(null);
    expect((await ChatSession.findById(s._id).lean())?.sharedWith ?? []).to.deep.equal([]);
  });

  // Standalone only: in a transaction both tries read one snapshot.
  if (!rsAvailable)
  it('a question edit that keeps losing to concurrent edits is a conflict, never a missing question', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'A', createdAt: new Date(), updatedAt: new Date() } as never,
    );
    const [q] = await repo.listMessages(s._id, { orgId: org });
    // Every try misses, as when another edit lands between each read and write.
    const miss = sinon.stub(ChatSessionMessage, 'findOneAndUpdate').returns({ exec: () => Promise.resolve(null), then: (r: (v: null) => unknown) => Promise.resolve(null).then(r) } as never);
    const outcome = await inOrg(org, () => repo.updateUserQueryContent(q!.dto._id, org, s._id, 'B'), user)
      .then((value) => ({ value }), (error: unknown) => ({ error }))
      .finally(() => miss.restore());
    expect((outcome as { error?: unknown }).error, 'a conflict the caller can retry').to.be.instanceOf(ConflictError);
  });

  // Standalone only: on a replica set the bulk delete reads and writes one snapshot.
  if (!rsAvailable)
  it('a bulk delete deletes only the chats it read, so each deleted chat has its notice', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const make = () => repo.createSession({ orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' });
    await make();
    let late: { _id: string } | undefined;
    // A chat of the same owner appears after the delete read its chats, before its write.
    const write = ChatSession.updateMany.bind(ChatSession);
    const stub = sinon.stub(ChatSession, 'updateMany').callsFake(((...args: Parameters<typeof ChatSession.updateMany>) => {
      stub.restore();
      const query = write(...args);
      const exec = query.exec.bind(query);
      query.exec = (async () => {
        late = await make();
        return exec();
      }) as typeof query.exec;
      return query;
    }) as never);
    try {
      await inOrg(org, () => repo.softDeleteByOwner(org, user, Date.now()), user);
    } finally {
      stub.restore();
    }
    const deleted = (await ChatSession.find({ orgId: org, isDeleted: true }, { _id: 1 }).lean()).map((r) => String(r._id));
    const told = new Set(
      (await OutboxEvent.find({ value: { $regex: 'session.deleted' } }).lean())
        .map((r) => (JSON.parse(r.value) as { payload: ConversationChange }).payload)
        .filter((p) => p.orgId === org)
        .map((p) => p.sessionId),
    );
    expect(late, 'the late chat was made').to.not.equal(undefined);
    expect(deleted.filter((id) => !told.has(id)), 'deleted without a notice').to.deep.equal([]);
  });

  // Standalone only: on a replica set the share's transaction holds the chat until it commits.
  if (!rsAvailable)
  it("a share answers with what its own write saved, not a write that lands after it", async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const bob = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.createSession({ orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat' });
    const write = ChatSession.findOneAndUpdate.bind(ChatSession);
    const stub = sinon.stub(ChatSession, 'findOneAndUpdate').callsFake(((...args: Parameters<typeof ChatSession.findOneAndUpdate>) => {
      stub.restore();
      const query = write(...args);
      const exec = query.exec.bind(query);
      query.exec = (async () => {
        const out = await exec();
        // An unshare lands right after this share's write.
        unshared = await repo.setSharing({ kind: 'chat' }, s._id, { isShared: false, sharedWith: [], orgId: org });
        return out;
      }) as typeof query.exec;
      return query;
    }) as never);
    let answer: { isShared?: boolean } | null;
    let unshared: { isShared?: boolean } | null = null;
    try {
      answer = await inOrg(org, () => repo.setSharing({ kind: 'chat' }, s._id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: org }), user);
    } finally {
      stub.restore();
    }
    expect((unshared as { isShared?: boolean } | null)?.isShared, 'the unshare in between happened').to.equal(false);
    expect((await ChatSession.findById(s._id).lean())?.isShared, 'stored: unshared').to.equal(false);
    expect(answer?.isShared, "this write's own state").to.equal(true);
  });

  it('an unshare that lands right after a concurrent share is told to readers: the change is judged on what the write replaced', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const bob = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.createSession({
      orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: 1, status: 'Complete', sessionType: 'chat',
    });
    const sharing = async () =>
      (await OutboxEvent.find({ orderingKey: `conversation:${org}:${s._id}` }).lean())
        .map((row) => (JSON.parse(row.value) as { payload: ConversationChange }).payload.kind)
        .filter((kind) => kind === 'session.sharing').length;
    // The share commits just before the unshare's write reaches the server.
    const write = ChatSession.findOneAndUpdate.bind(ChatSession);
    const stub = sinon.stub(ChatSession, 'findOneAndUpdate').callsFake(((...args: Parameters<typeof ChatSession.findOneAndUpdate>) => {
      stub.restore();
      const query = write(...args);
      const exec = query.exec.bind(query);
      query.exec = (async () => {
        await repo.setSharing({ kind: 'chat' }, s._id, { isShared: true, sharedWith: [{ userId: bob, accessLevel: 'read' }], orgId: org });
        return exec();
      }) as typeof query.exec;
      return query;
    }) as never);
    try {
      await inOrg(org, () => repo.setSharing({ kind: 'chat' }, s._id, { isShared: false, sharedWith: [], orgId: org }), user);
    } finally {
      stub.restore();
    }
    expect((await ChatSession.findById(s._id).lean())?.isShared).to.equal(false);
    expect(await sharing(), 'the share and the unshare after it').to.equal(2);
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
    // The route's scope (any kind, the caller's own, those shared by name, the projects they can read) and no count cap.
    const listed = (w: ProjectWorld, section?: ConversationListSection) =>
      readsOf(() =>
        repo.listConversations({
          scope: { access: { kind: 'any', owned: true, shareRows: true, projectIds: [w.project, w.elsewhere] } },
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
          expect(plan.keys, said).to.be.at.most(method === 'find' ? Math.min(12, w.mine) + 1 : w.mine + 1);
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

        // The whole list (the project page's one-row read): page and count through the project's index, as before there
        // were sections, so a page stops at its rows and a count reads the project alone, however the caller's chats lie.
        const all = await listed(w);
        // The two sections split the whole list.
        expect(all.result.total, caller).to.equal(w.own.length + w.shared.length);
        for (const method of ['find', 'countDocuments'] as const) {
          expect(all.sent.find((s) => s.method === method)?.options.hint, `${caller} whole ${method} hint`).to.deep.equal(PROJECT_LIST_INDEX);
          const plan = await planOf(all.sent, method);
          const said = `${caller} whole ${method} ${JSON.stringify(plan)}`;
          expect(plan.indexes, said).to.deep.equal(['projectId_1_orgId_1_isDeleted_1_lastActivityAt_-1__id_-1']);
          expect(plan.sorted, said).to.equal(false);
          expect(plan.keys, said).to.be.at.most(method === 'find' ? w.wholePageKeys + 1 : w.projectSize + 1);
        }

        // The shared count is the whole list's less the caller's own, each counted as its own list counts it.
        const counts = shared.sent.filter((s) => s.method === 'countDocuments');
        const sentCount = (reads: typeof shared.sent) => reads.find((s) => s.method === 'countDocuments');
        expect(counts.map((s) => JSON.stringify(s.filter)), `${caller} shared counts`).to.deep.equal(
          [sentCount(all.sent), sentCount(own.sent)].map((s) => JSON.stringify(s?.filter)),
        );
        expect(counts.map((s) => s.options.hint), `${caller} shared count hints`).to.deep.equal([PROJECT_LIST_INDEX, OWN_PROJECT_CHATS_INDEX]);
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
      // A project with only private chats of the caller's: the shared section is empty.
      const w = await seedProjectWorld('light', 20);
      await ChatSession.collection.deleteMany({ projectId: new mongoose.Types.ObjectId(w.project), _id: { $nin: w.own.map((id) => new mongoose.Types.ObjectId(id)) } });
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
    // Its only source was deleted: the whole answer goes, and the row says so.
    expect(rawRows.find((r) => r.messageType === 'bot_response')).to.deep.include({ content: '', sourceRemoved: true });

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

  it('the check before an agent run, and marking records finished, read no more as deleted records pile up', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId();
    const orgId = org.toHexString();
    await RedactedRecord.syncIndexes();
    const yesterday = new Date(Date.now() - 86_400_000);
    await RedactedRecord.collection.insertMany(
      Array.from({ length: 5000 }, (_, i) => ({
        _id: `${orgId}/old-${i}`, orgId: org, recordId: `old-${i}`, at: yesterday, version: CURRENT_REDACTION_VERSION, doneAt: yesterday, request: 'r',
      })) as never[],
    );
    const examinedBy = (fn: () => Promise<unknown>) => mostExamined(mongo.getConnection(), 'redactedRecords', fn);
    const minuteAgo = () => Date.now() - 60_000;
    expect(await examinedBy(async () => {
      expect(await repo.redactionsSince(orgId, minuteAgo())).to.equal(false);
    })).to.be.at.most(10);

    const ids = Array.from({ length: 200 }, (_, i) => `new-${i}`);
    await repo.requestRedaction(orgId, ids, 'now');
    expect(await repo.redactionsSince(orgId, minuteAgo())).to.equal(true);
    // The records just requested come first in the check's own index: reading them through it means reading on through every row.
    expect(await examinedBy(async () => {
      await repo.finishRedaction(orgId, ids, 'now');
      expect(await repo.listRedactedRecordIds(orgId, ids, { finished: true })).to.have.length(200);
      expect((await repo.listUnfinishedRedactions(orgId, null, 100)).recordIds).to.deep.equal([]);
    })).to.be.at.most(401);
    expect(await repo.redactionsSince(orgId, minuteAgo())).to.equal(true);
    expect(await repo.redactionsSince(orgId, Date.now() + 60_000)).to.equal(false);

    // Finished by an older release: redacted again, so a run is checked. By a newer one beside this one: finished.
    await RedactedRecord.collection.insertOne({ _id: `${orgId}/v1`, orgId: org, recordId: 'v1', at: yesterday, version: CURRENT_REDACTION_VERSION - 1, doneAt: yesterday } as never);
    expect(await repo.redactionsSince(orgId, Date.now() + 60_000)).to.equal(true);
    await RedactedRecord.collection.updateOne({ _id: `${orgId}/v1` } as never, { $set: { version: CURRENT_REDACTION_VERSION + 1, doneAt: new Date() } });
    expect(await repo.redactionsSince(orgId, Date.now() + 60_000)).to.equal(false);
    expect(await repo.redactionsSince(orgId, minuteAgo())).to.equal(true);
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
        { messageType: 'bot_response', content: 'older', reasoning: [{ content: SECRET }], parts: [tool(SECRET)] },
      ],
    });
    const chat = await Conversation.collection.insertOne(legacyChat(true));
    const agentChat = await AgentConversation.collection.insertOne({ ...legacyChat(true), isMigrated: true });
    const other = await Conversation.collection.insertOne(legacyChat(false));

    expect(await repo.redactRecordText(org.toHexString(), ['gone'])).to.deep.equal({ citations: 1, messages: 4 });

    for (const [model, id] of [[Conversation, chat.insertedId], [AgentConversation, agentChat.insertedId]] as const) {
      const raw = await (model as typeof Conversation).collection.findOne({ _id: id });
      expect(JSON.stringify(raw)).to.not.include('185000');
      // It cites the deleted record: the whole answer goes.
      expect(raw!.messages[1].parts).to.deep.equal([{ type: 'tool_call', toolName: 'search' }, { type: 'text', content: '' }]);
      expect(raw!.messages[1]).to.deep.include({ content: '', sourceRemoved: true });
      // It cannot say what it read, in a chat that cites the record: its tool results and reasoning go, its text stays. So does the question.
      expect(raw!.messages[2]).to.deep.equal({ messageType: 'bot_response', content: 'older', reasoning: [], parts: [{ type: 'tool_call', toolName: 'search' }] });
      expect(raw!.messages[0]).to.deep.equal({ messageType: 'user_query', content: 'q' });
    }
    expect(JSON.stringify(await Conversation.collection.findOne({ _id: other.insertedId }))).to.include('185000');
    expect(await repo.redactRecordText(org.toHexString(), ['gone'])).to.deep.equal({ citations: 0, messages: 0 });
  });

  it('rows a stopped copy of a legacy chat left behind are judged by the chat they came from', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId();
    const SECRET = 'Carol earns 185000';
    const [cit] = await repo.createCitations([{
      content: SECRET, chunkIndex: 1, citationType: 'vectordb|document',
      metadata: { orgId: org.toHexString(), recordId: 'gone', mimeType: 'm', recordName: 'n', origin: 'UPLOAD' },
    }]);
    const older = { messageType: 'bot_response', content: 'older', parts: [{ type: 'reasoning', content: SECRET }, { type: 'tool_call', toolName: 'search', resultPreview: SECRET }, { type: 'text', content: 'older' }] };
    const chat = await Conversation.collection.insertOne({
      orgId: org,
      messages: [{ messageType: 'bot_response', content: SECRET, citations: [{ citationId: new mongoose.Types.ObjectId(cit!._id) }] }, older],
    } as never);
    // The copy stopped before the citing answer: only the legacy chat says that this session cites the record.
    // row-writer-exempt: the test plays a copy that stopped half way
    const row = await ChatSessionMessage.collection.insertOne({ orgId: org, sessionId: chat.insertedId, seq: 2, ...older } as never);

    await repo.redactRecordText(org.toHexString(), ['gone']);

    const raw = await ChatSessionMessage.collection.findOne({ _id: row.insertedId });
    expect(JSON.stringify(raw)).to.not.include('185000');
    expect(raw!.content).to.equal('older');
    expect(raw!.parts).to.deep.equal([{ type: 'reasoning', content: '' }, { type: 'tool_call', toolName: 'search' }, { type: 'text', content: 'older' }]);
    expect(raw).to.not.have.property('sourceRemoved');
  });

  it("a concurrent change to an answer's references is read again, never overwritten with what the redaction read before it", async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const s = await repo.openSession(
      { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'q' },
    );
    const [row] = await repo.appendMessages(s._id, org, [{
      messageType: 'bot_response', content: 'An answer.', createdAt: new Date(), updatedAt: new Date(),
      sourcesRead: { recordIds: ['gone', 'kept'], complete: true },
      referenceData: [{ id: 'gone', name: 'gone.pdf' }, { id: 'kept', name: 'Q3 deck' }],
    } as never]);
    const realFind = ChatSessionMessage.find.bind(ChatSessionMessage);
    let landed = false;
    // Between the page read and the write, another redaction removes the other entry; parts and content stay as read.
    const find = sinon.stub(ChatSessionMessage, 'find').callsFake(((...args: Parameters<typeof ChatSessionMessage.find>) => {
      const query = realFind(...args);
      const projection = args[1] as Record<string, unknown> | undefined;
      if (projection?.['referenceData'] !== 1 || landed) return query;
      landed = true;
      const exec = query.exec.bind(query);
      query.exec = (async () => {
        const rows = await exec();
        // row-writer-exempt: the test plays a concurrent redaction
        await ChatSessionMessage.collection.updateOne({ _id: new mongoose.Types.ObjectId(row!._id) }, { $set: { referenceData: [] } });
        return rows;
      }) as never;
      return query;
    }) as never);
    try {
      await repo.redactRecordText(org, ['gone']);
    } finally {
      find.restore();
    }
    const raw = await ChatSessionMessage.collection.findOne({ _id: new mongoose.Types.ObjectId(row!._id) });
    expect(raw!.referenceData).to.deep.equal([]);
    expect(raw!.sourceRemoved).to.equal(true);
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
      sourcesRead: { recordIds: ['gone', 'kept'], complete: true },
    } as never]);
    const regenerated = [{ type: 'tool_call', toolName: 'lookup', resultPreview: 'new text' }, { type: 'text', content: 'new answer' }];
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
    // Judged and written over the parts it holds now: the regenerated answer still read the record, so it goes whole.
    expect(raw!.parts).to.deep.equal([{ type: 'tool_call', toolName: 'lookup' }, { type: 'text', content: '' }]);
    expect(raw!.sourceRemoved).to.equal(true);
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

  it('memory v2: historyRevisions leaves out a row with no seq and every anchor of its conversation, and reads 50 anchors in one aggregate', async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const asOrg = <T>(fn: () => Promise<T>): Promise<T> =>
      runWithOrgContext(makeOrgContext({ orgId: org, userId: user, kind: 'user', source: 'jwt' }), fn);
    const chat = (first: string) =>
      repo.openSession(
        { orgId: org, userId: user, initiator: user, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' },
        { messageType: 'user_query', content: first, createdAt: new Date(), updatedAt: new Date() },
      );
    const { ids, unplacedChat, placed } = await asOrg(async () => {
      const full = await chat('start');
      const rows = await repo.appendMessages(
        full._id,
        org,
        Array.from({ length: 49 }, (_, i) => ({ messageType: 'user_query', content: `m${i}`, createdAt: new Date(), updatedAt: new Date() })) as never,
      );
      const other = await chat('elsewhere');
      const [later] = await repo.appendMessages(other._id, org, [{ messageType: 'user_query', content: 'later', createdAt: new Date(), updatedAt: new Date() }] as never);
      return { ids: rows.map((r) => r._id), unplacedChat: other._id, placed: later!._id };
    });
    const unseq = new mongoose.Types.ObjectId();
    // row-writer-exempt: a row no writer can store any more (no seq), to pin that the read leaves it out
    await ChatSessionMessage.collection.insertOne({ _id: unseq, sessionId: new mongoose.Types.ObjectId(unplacedChat), orgId: new mongoose.Types.ObjectId(org), messageType: 'user_query', content: 'old' });
    const aggregate = sinon.spy(ChatSessionMessage, 'aggregate');
    try {
      const read = await repo.historyRevisions(org, [...ids, unseq.toHexString(), placed]);
      expect(aggregate.callCount).to.equal(1);
      // Its place in the order is unknown, so a numbered row of its conversation is unknown too: never counted around it.
      expect(read.map((r) => r.messageId)).to.have.members(ids);
      expect(read.find((r) => r.messageId === ids[48])?.rows).to.equal(49);
    } finally {
      aggregate.restore();
    }
  });

  it("memory v2: an answer another run rewrote with the same words while it was being marked is not marked (review of #9236)", async () => {
    const repo = new MongoConversationRepository();
    const org = new mongoose.Types.ObjectId().toHexString();
    const user = new mongoose.Types.ObjectId().toHexString();
    const asOrg = <T>(fn: () => Promise<T>): Promise<T> =>
      runWithOrgContext(makeOrgContext({ orgId: org, userId: user, kind: 'user', source: 'jwt' }), fn);
    const { session, answer } = await asOrg(async () => {
      const opened = await repo.openSession(
        { orgId: org, userId: user, initiator: user, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' },
        { messageType: 'user_query', content: 'which venue?', createdAt: new Date(), updatedAt: new Date() },
      );
      const [row] = await repo.appendMessages(opened._id, org, [
        { messageType: 'bot_response', content: 'the lakeside one', createdAt: new Date(), updatedAt: new Date(), runId: 'run-a' } as never,
      ]);
      return { session: opened._id, answer: row!._id };
    });
    const realFindOne = ChatSessionMessage.findOne.bind(ChatSessionMessage);
    const findOne = sinon.stub(ChatSessionMessage, 'findOne').callsFake(((...args: Parameters<typeof ChatSessionMessage.findOne>) => {
      const query = realFindOne(...args);
      const exec = query.exec.bind(query);
      query.exec = (async () => {
        const row = await exec();
        // row-writer-exempt: the test plays another run's identical rewrite landing between the read and the mark
        await ChatSessionMessage.collection.updateOne({ _id: new mongoose.Types.ObjectId(answer) }, { $set: { runId: 'run-b' } });
        return row;
      }) as never;
      return query;
    }) as never);
    try {
      expect(await asOrg(() => repo.markAnswerServable(org, session, 'run-a', { messageId: answer, contentRev: 0 }, { messageId: answer, history: { rows: 0, live: 0, revs: 0 } }))).to.equal(false);
    } finally {
      findOne.restore();
    }
    const raw = await ChatSessionMessage.collection.findOne({ _id: new mongoose.Types.ObjectId(answer) });
    expect(raw).to.not.have.property('memoryServable');
  });
});
