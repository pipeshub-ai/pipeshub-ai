/**
 * Every write and read here names its org in the filter itself, as the PostgreSQL twin's `org_id = $1` does, not
 * only in an earlier read: given another org's id it finds and changes nothing. Where the earlier org-filtered read
 * leaves no way to name another org's document, the filter the server receives is checked instead.
 * Run as execution-store.mongo.itest.ts says.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import mongoose, { ClientSession, Types } from 'mongoose';
import type { CommandStartedEvent, Document } from 'mongodb';
import { mongoActorReader } from '../../../src/libs/repositories/agent-harness/actor-authority/mongo';
import { linkAllPendingAudit, pendingAuditAppend, AUDIT_PENDING } from '../../../src/libs/repositories/agent-harness/audit-linking/mongo';
import { HarnessConversationWriter } from '../../../src/libs/repositories/agent-harness/conversation-writer/mongo';
import { harnessLedgerAfter } from '../../../src/libs/repositories/agent-harness/history-source/mongo';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { getConversationRepository } from '../../../src/libs/repositories/conversation';
import { MongoTx } from '../../../src/libs/repositories/mongo';
import { HarnessChatSessionRepository } from '../../../src/libs/repositories/agent-harness/chat-session-repository/mongo';
import { MongoOrgData } from '../../../src/libs/repositories/agent-harness/principal-erasure/mongo';
import { inMongoTransaction } from '../../../src/libs/repositories/agent-harness/durable-transaction/mongo';
import { MongoChildRunStore } from '../../../src/libs/repositories/agent-harness/child-runs/mongo';
import { ChildRunService } from '../../../src/modules/agent-harness/application/child-run-service';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import { NotFoundError } from '../../../src/libs/errors/http.errors';
import { auditEntry } from './support/audit-chain-store-contract';
import { connectHarnessMongo, disconnectHarnessMongo, mongoBackend, resetHarnessMongo } from './support/harness-mongo';
import { contractClock, createContractHarness } from './support/execution-store-contract';
import { agentDefinition } from './support/agent-definition';
import { HARNESS_ENABLED } from './support/rollout';
import { testCipher } from './support/data-protection';

const oid = (): string => new Types.ObjectId().toHexString();

/** The commands `fn` sends for `collection`. */
async function commandsOn(collection: string, fn: () => Promise<unknown>): Promise<Document[]> {
  const seen: Document[] = [];
  const client = mongoose.connection.getClient();
  const listen = (event: CommandStartedEvent) => {
    if (event.command[event.commandName] === collection) seen.push(event.command);
  };
  client.on('commandStarted', listen);
  try {
    await fn();
  } finally {
    client.off('commandStarted', listen);
  }
  return seen;
}

async function seedSession(orgId: string): Promise<string> {
  const user = new Types.ObjectId();
  const session = await ChatSession.create({ userId: user, orgId: new Types.ObjectId(orgId), initiator: user, title: 't' });
  return String(session._id);
}

describe('harness stores filter by org on MongoDB, as on PostgreSQL', function () {
  this.timeout(60_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);
  beforeEach(resetHarnessMongo);

  it("actor-authority: org A's read of org B's user finds nothing; its own user is found", async () => {
    const [orgA, orgB, userA, userB] = [oid(), oid(), oid(), oid()];
    await mongoose.connection.collection('users').insertMany([
      { _id: new Types.ObjectId(userA), orgId: new Types.ObjectId(orgA), slug: userA, email: 'a@example.com', isDeleted: false },
      { _id: new Types.ObjectId(userB), orgId: new Types.ObjectId(orgB), slug: userB, email: 'b@example.com', isDeleted: false },
    ] as never[]);
    try {
      expect(await mongoActorReader(orgA, userB)).to.equal(null);
      expect(String((await mongoActorReader(orgA, userA))?.orgId)).to.equal(orgA);
    } finally {
      await mongoose.connection.collection('users').deleteMany({ _id: { $in: [userA, userB].map((id) => new Types.ObjectId(id)) } });
    }
  });

  it("conversation-writer: a user turn for org A naming org B's session is refused and B's session is unchanged", async () => {
    const [orgA, orgB] = [oid(), oid()];
    const sessionA = await seedSession(orgA);
    const sessionB = await seedSession(orgB);
    const writer = new HarnessConversationWriter();
    const turn = { query: 'q', chatMode: 'quick', attachments: [] };
    const refused = await inMongoTransaction((tx) => writer.appendUserTurn({ orgId: orgA, sessionId: sessionB }, turn, tx)).then(
      () => null,
      (error: unknown) => error,
    );
    expect(refused).to.be.instanceOf(NotFoundError);
    // With counters the caller says it holds, as admission passes them: still refused, and nothing written.
    const refusedAccounted = await inMongoTransaction((tx) =>
      writer.appendUserTurn({ orgId: orgA, sessionId: sessionB }, turn, tx, { lastSeq: 0, ledger: null, rev: 0 }),
    ).then(
      () => null,
      (error: unknown) => error,
    );
    expect(refusedAccounted).to.be.instanceOf(NotFoundError);
    expect(await ChatSessionMessage.countDocuments({ sessionId: new Types.ObjectId(sessionB) })).to.equal(0);
    expect((await ChatSession.findById(sessionB).select('+nextSeq').lean())?.nextSeq ?? 0).to.equal(0);
    await inMongoTransaction((tx) => writer.appendUserTurn({ orgId: orgA, sessionId: sessionA }, turn, tx));
    expect(await ChatSessionMessage.countDocuments({ sessionId: new Types.ObjectId(sessionA), orgId: new Types.ObjectId(orgA) })).to.equal(1);
  });

  it("the durable append: an accounted append for org A naming org B's session leaves B's session as it was", async () => {
    const [orgA, orgB] = [oid(), oid()];
    const ownerA = new Types.ObjectId();
    const sessionA = String((await ChatSession.create({ userId: ownerA, orgId: new Types.ObjectId(orgA), initiator: ownerA, title: 't' }))._id);
    const sessionB = await seedSession(orgB);
    const counters = { lastSeq: 0, ledger: null, rev: 0 };
    const append = (sessionId: string, tx: ClientSession | null = null) =>
      getConversationRepository().appendDurableRows(
        { orgId: orgA, sessionId },
        [{ messageType: 'user_query', content: 'q' } as never],
        { accounted: counters, ledgerAfter: harnessLedgerAfter },
        new MongoTx(tx ?? undefined),
      );
    const bindA = (tx: ClientSession) =>
      new HarnessChatSessionRepository().bindDurableSession({ orgId: orgA, actorId: String(ownerA), sessionId: sessionA }, 1, tx);
    const rowsOfB = () => ChatSessionMessage.countDocuments({ sessionId: new Types.ObjectId(sessionB) });

    // Counters the caller holds, naming org B's session as org A's: refused before any write.
    expect(await append(sessionB)).to.equal(null);
    // In a transaction that bound another session of org A, the ref is still not one it bound: refused too.
    const echoed = await inMongoTransaction(async (tx) => {
      expect(await bindA(tx)).to.not.equal(null);
      return append(sessionB, tx);
    }, { batchWrites: true });
    expect(echoed).to.equal(null);
    expect(await rowsOfB()).to.equal(0);
    const b = await ChatSession.findById(sessionB).select('+nextSeq').lean();
    expect(b?.nextSeq ?? 0).to.equal(0);
    expect((b as { rev?: number } | null)?.rev ?? 0).to.equal(0);

    // Org A's own session: found in its org without a bind, and taken as known once this attempt bound it.
    expect(await append(sessionA)).to.have.length(1);
    const reads = await commandsOn('chatSessions', () =>
      inMongoTransaction(async (tx) => {
        const binding = await bindA(tx);
        return getConversationRepository().appendDurableRows(
          { orgId: orgA, sessionId: sessionA },
          [{ messageType: 'user_query', content: 'q2' } as never],
          { accounted: binding!.accounted, ledgerAfter: harnessLedgerAfter },
          new MongoTx(tx),
        );
      }, { batchWrites: true }),
    );
    expect(reads.filter((c) => c['find'] !== undefined), 'a session this attempt bound is not read again').to.have.length(0);
    expect(await ChatSessionMessage.countDocuments({ sessionId: new Types.ObjectId(sessionA), orgId: new Types.ObjectId(orgA) })).to.equal(2);
  });

  it('a turn that binds the chat takes it: a run that took it before is not its last any more, so it ends nothing', async () => {
    const [org, user] = [oid(), oid()];
    const sessionId = String((await ChatSession.create({ userId: new Types.ObjectId(user), orgId: new Types.ObjectId(org), initiator: new Types.ObjectId(user), title: 't', status: 'Complete' }))._id);
    const repo = getConversationRepository();
    const status = async () => (await ChatSession.findOne({ _id: sessionId, orgId: org }).lean())?.status;
    // The conversation store runs only as the bound org, as a request binds it.
    const as = <T>(fn: () => Promise<T>) => runWithOrgContext(makeOrgContext({ orgId: org, userId: user, kind: 'user', source: 'jwt' }), fn);
    const reserve = () => as(() => repo.reserveRun({ kind: 'chat' }, sessionId, { orgId: org, userId: user }, 0));
    const first = (await reserve())!;
    await as(() => repo.releaseRun(first));
    expect(await status()).to.equal('Complete');
    const earlier = (await reserve())!;
    await inMongoTransaction((tx) => new HarnessChatSessionRepository().bindDurableSession({ orgId: org, actorId: user, sessionId }, Date.now(), tx));
    await as(() => repo.releaseRun(earlier));
    expect(await status()).to.equal('Inprogress');
  });

  it("audit-linking: the delete of linked appends names the org; another org's appends stay", async () => {
    const [orgA, orgB] = [oid(), oid()];
    const ts = new Date(Date.UTC(2026, 0, 1)).toISOString();
    const db = mongoose.connection.db!;
    await db.collection(AUDIT_PENDING).insertMany([
      pendingAuditAppend(orgA, [auditEntry(1, { streamId: 's-a', sessionId: 's-a' })], ts),
      pendingAuditAppend(orgB, [auditEntry(1, { streamId: 's-b', sessionId: 's-b' })], ts),
    ]);
    const deletes = (await commandsOn(AUDIT_PENDING, () => linkAllPendingAudit(db, orgA))).filter((c) => c['delete'] !== undefined);
    expect(deletes).to.have.length(1);
    for (const statement of deletes[0]!['deletes'] as Array<{ q: Document }>) expect(statement.q['orgId']).to.equal(orgA);
    expect(await db.collection(AUDIT_PENDING).countDocuments({ orgId: orgA })).to.equal(0);
    expect(await db.collection(AUDIT_PENDING).countDocuments({ orgId: orgB })).to.equal(1);
  });

  it("principal-erasure: every batched delete of an org's stores repeats the org's filter; another org's documents stay", async () => {
    const [orgA, orgB] = [oid(), oid()];
    const runs = mongoose.connection.collection('agentRuns');
    await runs.insertMany([
      { orgId: orgA, runId: 'a-1', sessionId: 's' },
      { orgId: orgB, runId: 'b-1', sessionId: 's' },
    ]);
    const deletes = (await commandsOn('agentRuns', () => new MongoOrgData().eraseStores(orgA))).filter((c) => c['delete'] !== undefined);
    expect(deletes).to.have.length(1);
    for (const statement of deletes[0]!['deletes'] as Array<{ q: Document }>) {
      expect(statement.q['$and']?.[0]).to.deep.equal({ orgId: orgA });
    }
    expect(await runs.countDocuments({ orgId: orgA })).to.equal(0);
    expect(await runs.countDocuments({ orgId: orgB })).to.equal(1);
  });

  it("execution commit: a join's deadline write names the run's org", async () => {
    const clock = contractClock();
    const backend = mongoBackend({ clock });
    const h = createContractHarness(backend, clock);
    h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
    h.setAgentDefinition((agentKey) => agentDefinition({ agentKey, maxChildren: 1 }));
    const { run } = await h.admit({ agentKey: 'agent-1', authorization: 'Bearer user' });
    const parent = await h.claim(run, 'worker-p', 30_000);
    await new ChildRunService({
      runs: backend.executionStore,
      children: backend.childRuns as MongoChildRunStore,
      journals: new JournalService(backend.payloads, testCipher()),
      inputs: backend.inputs,
    }).spawn(
      { orgId: parent.orgId, runId: parent.runId, workerId: 'worker-p', attemptId: parent.attemptId as string, fence: parent.fence },
      { invocationId: 't1.0', goal: 'go', grants: {} },
    );
    // Work left on the clock: the join writes its deadline in a second, by-id update.
    await mongoose.connection.collection('agentRuns').updateOne({ orgId: parent.orgId, runId: parent.runId }, { $set: { workLeftMs: 5_000 } });
    const updates = await commandsOn('agentRuns', () =>
      h.service.commit({
        commandId: 'join',
        orgId: parent.orgId,
        runId: parent.runId,
        workerId: 'worker-p',
        attemptId: parent.attemptId as string,
        fence: parent.fence,
        events: [],
        legacyEvents: [],
        transition: { status: 'paused', detail: { kind: 'suspend', reason: 'join' } },
        outbox: [],
      }),
    );
    const byId = updates
      .filter((c) => c['updates'] !== undefined)
      .flatMap((c) => c['updates'] as Array<{ q: Document }>)
      .filter((statement) => statement.q['_id'] !== undefined);
    expect(byId, 'the join wrote its deadline by id').to.not.have.length(0);
    for (const statement of byId) expect(statement.q['orgId']).to.equal(parent.orgId);
    expect((await h.service.get(parent.orgId, parent.runId))?.status).to.equal('paused');
  });
});
