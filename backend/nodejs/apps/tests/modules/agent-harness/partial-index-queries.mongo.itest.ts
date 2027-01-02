/**
 * MongoDB uses a partial index only for a query that states the index's filter. Each case runs the
 * repository method among many documents and reads from the profiler what the server did for it: the
 * index it chose and how many documents it examined. Run as execution-store.mongo.itest.ts says.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import mongoose, { Model, Types } from 'mongoose';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { MongoAuditChainStore } from '../../../src/libs/repositories/agent-harness/audit/mongo';
import { AgentMemoryModel } from '../../../src/libs/repositories/agent-harness/memory/schema/memory.schema';
import { AgentMemoryTombstoneModel } from '../../../src/libs/repositories/agent-harness/memory/schema/memory-tombstone.schema';
import { MongoMemoryStore } from '../../../src/libs/repositories/agent-harness/memory/mongo';
import { MongoSessionBackup } from '../../../src/libs/repositories/agent-harness/session-backup/mongo';
import { MongoSessionStoreEraser } from '../../../src/libs/repositories/agent-harness/session-store-eraser/mongo';
import { CONTROL_PLANE_MIGRATIONS } from '../../../src/libs/repositories/control-plane/migrations/mongo';
import { CpInstallationModel } from '../../../src/libs/repositories/control-plane/installations/schema/installations.schema';
import { MongoConversationRepository } from '../../../src/libs/repositories/conversation/mongo';
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import { MongoInstallationStore } from '../../../src/libs/repositories/control-plane/installations/mongo';
import { AdmitRunCommand } from '../../../src/modules/agent-harness/domain/admission';
import {
  connectHarnessMongo,
  disconnectHarnessMongo,
  mongoBackend,
  registerHarnessModels,
  resetHarnessMongo,
} from './support/harness-mongo';
import { testCipher } from './support/data-protection';

registerHarnessModels([
  AgentMemoryModel,
  AgentMemoryTombstoneModel,
  CpInstallationModel,
] as unknown as Array<Model<never>>);

/** Enough that examining the organization's documents shows against the bound. */
const OTHERS = 400;
const BOUND = 5;
const ORG = new Types.ObjectId().toString();
const DIGEST = `sha256:${'3'.repeat(64)}` as const;

interface Done {
  planSummary?: string;
  docsExamined?: number;
  command?: Record<string, unknown>;
}

const database = () => {
  const db = mongoose.connection.db;
  if (db === undefined) throw new Error('not connected');
  return db;
};

/** What the server ran against `collection` while `work` ran, for the operations whose command `asked` accepts. */
async function ran(
  collection: string,
  asked: (command: string) => boolean,
  work: () => Promise<unknown>,
): Promise<Done[]> {
  const db = database();
  await db.command({ profile: 0 });
  await db.collection('system.profile').drop().catch(() => false);
  await db.command({ profile: 2 });
  try {
    await work();
  } finally {
    await db.command({ profile: 0 });
  }
  const all = await db
    .collection('system.profile')
    .find({ ns: `${db.databaseName}.${collection}` })
    .toArray();
  // An insert's command carries the fields too, and looks nothing up.
  return (all as unknown as Done[]).filter(
    (op) => op.command?.insert === undefined && asked(JSON.stringify(op.command ?? {})),
  );
}

/** Every such operation used the index with these keys and examined no more than the bound. */
function served(operations: Done[], keys: string, bound = BOUND): void {
  expect(operations, 'the query was not seen').to.not.have.length(0);
  for (const operation of operations) {
    expect(operation.planSummary).to.include(`IXSCAN { ${keys} }`);
    expect(operation.docsExamined ?? 0).to.be.at.most(bound);
  }
}

const many = <T>(make: (i: number) => T): T[] => Array.from({ length: OTHERS }, (_, i) => make(i));

/** Past the models: the queries' own fields only, as many as make a scan visible. */
const fill = (collection: string, make: (i: number) => Record<string, unknown>) =>
  database().collection(collection).insertMany(many(make));

const fillRuns = () =>
  fill('agentRuns', (i) => ({ orgId: ORG, runId: `done-${i}`, sessionId: `past-${i}`, status: 'completed' }));

const command = (): AdmitRunCommand => ({
  orgId: ORG,
  actorId: new Types.ObjectId().toString(),
  sessionId: null,
  idempotencyKey: `k-${new Types.ObjectId().toString()}`,
  payloadHash: DIGEST,
  runId: new Types.ObjectId().toString(),
  dispatchCommandId: `dispatch:${new Types.ObjectId().toString()}`,
  absoluteDeadlineAt: Date.now() + 600_000,
  input: { query: 'q', model: { chatMode: 'internal_search' }, filters: {}, attachments: [], recordIds: [], previousConversations: [] } as never,
  harnessMajor: 2,
  via: 'session',
});

const HOLDER = '"activeSessionKey"';

describe('queries served by partial indexes, on a MongoDB replica set', function () {
  this.timeout(120_000);
  before(connectHarnessMongo);
  before(async () => {
    for (const migration of CONTROL_PLANE_MIGRATIONS) await migration.up(database());
  });
  after(disconnectHarnessMongo);
  beforeEach(resetHarnessMongo);

  it('the run holding a session is read by activeSessionKey_1', async () => {
    await fillRuns();
    const { executionStore } = mongoBackend();
    served(
      await ran('agentRuns', (c) => c.includes(HOLDER), () => executionStore.getActive(ORG, 'idle-session')),
      'activeSessionKey: 1',
    );
  });

  it('admission looks for the session\'s run by activeSessionKey_1', async () => {
    await fillRuns();
    const { admissionStore } = mongoBackend();
    const first = command();
    const { run } = await admissionStore.admit(first, Date.now());
    // A second message of the same conversation: admission looks up the run holding it.
    const second = { ...command(), actorId: first.actorId, sessionId: run.sessionId };
    served(
      await ran('agentRuns', (c) => c.includes(HOLDER), () =>
        admissionStore.admit(second, Date.now()).catch(() => undefined),
      ),
      'activeSessionKey: 1',
    );
  });

  it('the idle sessions of the waiting messages are found by activeSessionKey_1', async () => {
    await fillRuns();
    await database().collection('agentNextRuns').insertMany(
      [0, 1].map((i) => ({ _id: `n${i}` as never, orgId: ORG, sessionId: `s${i}`, status: 'pending', createdAt: i })),
    );
    const { admissionStore } = mongoBackend();
    served(
      await ran('agentRuns', (c) => c.includes(HOLDER), () => admissionStore.drainable(10)),
      'activeSessionKey: 1',
    );
  });

  for (const [name, narrowed] of [
    ['by runIds', { runIds: ['mine'] }],
    ['by any of runIds', { anyOf: { runIds: ['mine'] } }],
  ] as const) {
    it(`audit records asked for ${name} are read by the run index`, async () => {
      await fill('agentAuditRecords', (i) => ({
        _id: `${ORG}:${i}`, orgId: ORG, seq: i, kind: 'run_started', runId: `other-${i}`, ts: i,
      }));
      const audit = new MongoAuditChainStore();
      served(
        await ran('agentAuditRecords', (c) => c.includes('"mine"'), () =>
          audit.readKind(ORG, { kinds: ['run_started'] as never, beforeSeq: null, limit: 10, ...narrowed }),
        ),
        'orgId: 1, runId: 1, seq: -1',
      );
    });
  }

  const payloads = () =>
    fill('agentJournalPayloads', (i) => ({
      _id: `p${i}`, orgId: ORG, referenced: true, createdAt: new Date(), owner: { sessionId: `other-${i}`, runId: `r${i}` },
    }));

  it('erasing a session\'s payloads finds them by the owner index', async () => {
    await payloads();
    const eraser = new MongoSessionStoreEraser(testCipher());
    served(
      await ran('agentJournalPayloads', (c) => c.includes('owner.sessionId'), () =>
        eraser.erasePayloads(ORG, 'mine', []),
      ),
      'orgId: 1, owner.sessionId: 1',
    );
  });

  it('a session backup reads the session\'s payloads by the owner index', async () => {
    await payloads();
    const directory = await mkdtemp(join(tmpdir(), 'partial-index-'));
    try {
      served(
        await ran('agentJournalPayloads', (c) => c.includes('owner.sessionId'), () =>
          new MongoSessionBackup(database() as never).export(ORG, 'mine', directory),
        ),
        'orgId: 1, owner.sessionId: 1',
      );
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  it('erasing a session\'s memory tombstones finds them by the session index', async () => {
    await fill('agentMemoryTombstones', (i) => ({
      _id: `${ORG}:t${i}`, orgId: ORG, tombstoneId: `t${i}`, ownerId: 'u', sessionId: `other-${i}`, memoryIds: [],
    }));
    served(
      await ran('agentMemoryTombstones', (c) => c.includes('"mine"'), () =>
        new MongoMemoryStore().eraseSession(ORG, 'mine'),
      ),
      'orgId: 1, sessionId: 1',
    );
  });

  it('erasing a session\'s memories finds what they superseded by the superseded index', async () => {
    const memory = (memoryId: string, sessionId: string, status: string) => ({
      _id: `${ORG}:${memoryId}`, memoryId, orgId: ORG, sessionId, status, scope: 'personal', ownerId: 'u',
    });
    await fill('agentMemories', (i) => memory(`other-${i}`, `other-${i}`, 'accepted'));
    await database().collection('agentMemories').insertMany([
      memory('kept', 'mine', 'accepted'),
      memory('waiting', 'mine', 'proposed'),
    ] as never);
    const operations = await ran('agentMemories', (c) => c.includes('supersededBy":{'), () =>
      new MongoMemoryStore().eraseSession(ORG, 'mine'),
    );
    // One release of what `waiting` hid, one search for what `kept` replaced.
    expect(operations).to.have.length.at.least(2);
    served(operations, 'orgId: 1, supersededBy: 1');
  });

  it('the answers naming a citation are read by the citation index', async () => {
    const org = new Types.ObjectId();
    await fill(ChatSessionMessage.collection.name, () => ({
      orgId: org, sessionId: new Types.ObjectId(), citations: [{ citationId: new Types.ObjectId() }],
    }));
    const wanted = new Types.ObjectId().toString();
    served(
      await ran(ChatSessionMessage.collection.name, (c) => c.includes(wanted), () =>
        new MongoConversationRepository().citationIdsInUse(org.toString(), [wanted]),
      ),
      'orgId: 1, citations.citationId: 1',
    );
  });

  it('what an installation installed is read by the installedVia index', async () => {
    await fill('cpInstallations', (i) => ({ _id: `${ORG}:i${i}`, orgId: ORG, id: `i${i}`, body: '{}' }));
    served(
      await ran('cpInstallations', (c) => c.includes('installedVia'), () =>
        new MongoInstallationStore().children(ORG, 'parent'),
      ),
      'orgId: 1, installedVia: 1',
    );
  });
});
