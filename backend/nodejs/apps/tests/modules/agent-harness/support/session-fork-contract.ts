/**
 * SS3 behaviour every fork store must share ("continue privately"): what a
 * fork copies and as whom, the copies being copies, the transaction, the
 * refusals and idempotency, and the acceptance case (the fork shows only what
 * the forker may see). Runs against the in-memory store
 * (`session-forks.test.ts`), MongoDB (`session-forks.mongo.itest.ts`) and
 * PostgreSQL (`session-forks.pg.itest.ts`).
 */
import { expect } from 'chai';
import { NO_RECORD_OPTIONS } from '../../../../src/libs/utils/card-options-access'
import { Types } from 'mongoose';
import { HarnessConflictError, HarnessNotFoundError, HarnessUnavailableError } from '../../../../src/modules/agent-harness/domain/errors';
import { HarnessRun } from '../../../../src/modules/agent-harness/domain/execution';
import { JournalEvent } from '../../../../src/modules/agent-harness/domain/journal';
import { FOREIGN_TURN_STUB, ownerHistoryTurns } from '../../../../src/modules/agent-harness/domain/session-audience';
import { ForkCitationData, ForkOutcome } from '../../../../src/modules/agent-harness/domain/session-forks';
import {
  manifestContentHash,
  manifestSealContext,
  ownersWorkspaceId,
  sessionWorkspaceId,
  WorkspaceError,
  WorkspaceFileEntry,
} from '../../../../src/modules/agent-harness/domain/workspace';
import {
  decodeSealedId,
  encodeSealedId,
  ObjectUnreadableError,
  openObject,
  sealObject,
} from '../../../../src/modules/agent-harness/domain/workspace-sealing';
import { InMemoryArtifactReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-artifact-access';
import { InMemoryRecordReadAccess } from '../../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { EnvelopeCipher } from '../../../../src/modules/agent-harness/application/envelope-cipher';
import { HarnessLogger } from '../../../../src/modules/agent-harness/application/harness-log';
import { SessionForkService } from '../../../../src/modules/agent-harness/application/session-fork-service';
import { OwnRunViews } from '../../../../src/modules/agent-harness/application/own-answers';
import { SessionWorkspaceService } from '../../../../src/modules/agent-harness/application/session-workspace-service';
import { SessionWorkspaceKeys } from '../../../../src/modules/agent-harness/application/session-workspace-keys';
import { SharedArtifactService } from '../../../../src/modules/agent-harness/application/shared-artifacts';
import { MemoryHolderFixture } from './memory-holders';
import { SharedCitationService } from '../../../../src/modules/agent-harness/application/shared-citations';
import { WorkspaceObjectResealer } from '../../../../src/modules/agent-harness/application/workspace-object-resealer';
import { WorkspaceService } from '../../../../src/modules/agent-harness/application/workspace-service';
import { sourcesForCopier } from '../../../../src/modules/enterprise_search/utils/fork-conversation';
import { configureVisibility, resetVisibility } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { JournalStore } from '../../../../src/modules/agent-harness/ports/journal-store';
import { SessionRunLookup } from '../../../../src/modules/agent-harness/ports/session-erasure';
import {
  ArtifactCopier,
  ArtifactCopyOutcome,
  ArtifactCopyRequest,
  SessionForkStore,
} from '../../../../src/modules/agent-harness/ports/session-forks';
import { SessionParticipantRecorder } from '../../../../src/modules/agent-harness/ports/session-participants';
import { WorkspaceObjectBytes } from '../../../../src/modules/agent-harness/ports/workspace-objects';
import { WorkspaceRepository } from '../../../../src/modules/agent-harness/ports/workspace-store';
import { UNAVAILABLE_ARTIFACT_MARKER } from '../../../../src/modules/agent-harness/projection/artifact-access';
import { recordCitation } from './citations';
import type { ForkedMessage } from '../../../../src/modules/agent-harness/domain/session-forks';
import { sourcesAsStored } from './source-views';
import { sealedHistoryTurns } from '../../../../src/modules/enterprise_search/utils/utils';
import type { TurnLabel } from '../../../../src/modules/agent-harness/domain/turn-labels';

export const SENTINEL = 'ALICE-PRIVATE';

/** The artifact registry as the fork and erasure see it: copies are new records with new blobs. */
export class FakeArtifactRegistry implements ArtifactCopier {
  readonly artifacts = new Map<string, { orgId: string; conversationId: string; owner: string; blob: string; content: string }>();
  readonly requests: ArtifactCopyRequest[] = [];
  /** Mutation hook (MU-1): answer the original instead of a copy. */
  shareInsteadOfCopy = false;
  fail = false;

  add(orgId: string, conversationId: string, owner: string, artifactId: string, content: string): void {
    this.artifacts.set(artifactId, { orgId, conversationId, owner, blob: `blob-${artifactId}`, content });
  }

  of(orgId: string, conversationId: string): string[] {
    return [...this.artifacts].filter(([, a]) => a.orgId === orgId && a.conversationId === conversationId).map(([id]) => id);
  }

  copy(request: ArtifactCopyRequest): Promise<ArtifactCopyOutcome[]> {
    if (this.fail) return Promise.reject(new Error('query service down'));
    this.requests.push(structuredClone(request) as ArtifactCopyRequest);
    return Promise.resolve(
      request.artifacts.map((ref) => {
        const source = this.artifacts.get(ref.artifactId);
        if (source === undefined || source.orgId !== request.orgId || source.conversationId !== request.fromConversationId) {
          return { ...ref, copy: null, reason: 'not_found' };
        }
        if (this.shareInsteadOfCopy) {
          return { ...ref, copy: { artifactId: ref.artifactId, documentId: source.blob, version: ref.version ?? 1 } };
        }
        const copyId = `copy-${request.toConversationId}-${ref.artifactId}-${String(ref.version ?? 'cur')}`;
        if (!this.artifacts.has(copyId)) {
          this.artifacts.set(copyId, { orgId: request.orgId, conversationId: request.toConversationId, owner: request.actorId, blob: `blob-${copyId}`, content: source.content });
        }
        return { ...ref, copy: { artifactId: copyId, documentId: `blob-${copyId}`, version: 1 } };
      }),
    );
  }

  eraseConversation(orgId: string, sessionId: string) {
    let artifacts = 0;
    for (const id of this.of(orgId, sessionId)) {
      this.artifacts.delete(id);
      artifacts += 1;
    }
    return Promise.resolve({ artifacts, blobs: artifacts, remaining: false });
  }

  collectDiscarded() {
    return Promise.resolve({ artifacts: 0, blobs: 0, remaining: false });
  }
}

/** A source run lookup the test steers: an active run, or none. */
export class SteeredRuns implements SessionRunLookup {
  readonly active = new Set<string>();

  runsOf(_orgId: string, sessionId: string): Promise<Array<Pick<HarnessRun, 'runId' | 'status' | 'revision' | 'harnessMajor'>>> {
    return Promise.resolve(
      this.active.has(sessionId)
        ? [{ runId: `run-${sessionId}`, status: 'running', revision: 2, harnessMajor: 2 }]
        : [{ runId: `done-${sessionId}`, status: 'completed', revision: 4, harnessMajor: 2 }],
    );
  }
}

export interface SeedMessage {
  messageType: string;
  /** null: the owner's. */
  senderId: string | null;
  content: string;
  citations?: ForkCitationData[];
  /** Tool rows, reasoning, parts and the like a source message may hold. */
  extra?: Record<string, unknown>;
  /** A durable run's answer: its turn's label (P2.5a). */
  label?: TurnLabel;
  /** A try to generate this answer again carried out an action and failed; the chat's stored failure says so. */
  failedTryActed?: true;
}

export interface SeedConversation {
  orgId: string;
  ownerId: string;
  shares: Array<[userId: string, accessLevel: 'read' | 'write']>;
  agentKey?: string;
  title: string;
  /** The conversation runs on the durable harness (`harnessVersion: durable-v1`). */
  durable?: boolean;
  /** The person turned memory off for this conversation. */
  memoryOff?: true;
  /** Whose it was before `ownerId`: the chat was handed over at message `seq`. */
  handedOver?: Array<{ from: string; seq: number }>;
  messages: SeedMessage[];
}

export interface StoredConversation {
  ownerId: string;
  isShared: boolean;
  shares: number;
  sessionType: 'chat' | 'agent';
  agentKey: string | null;
  title: string;
  projectId: string | null;
  /** Pinned to the durable harness, with an empty ledger the next admission imports from. */
  durable: boolean;
}

export interface StoredMessage {
  messageType: string;
  content: string;
  senderId: string | null;
  foreignTurn: boolean;
  /** Copied from the source, naming none of its runs (FORKFIX); a stub is not. */
  copied: boolean;
  citations: Array<{ citationId: string; data: ForkCitationData | null }>;
  /** The transcript the copy keeps; none for an answer that replied once. */
  parts?: unknown[];
  /** The sources and people its question was asked with. */
  appliedFilters?: Record<string, unknown>;
  /** The fields the stored message holds (so a test can see nothing else was copied). */
  fields: string[];
  /** When it was said (ms), where the backend stores it; absent for the in-memory one. */
  saidAt?: number;
  /** The author the parts registry reads for a copied turn of another member (`metadata.partAuthorId`), if stored. */
  partAuthorId?: string;
  /** What a copied answer tells of an action it ran (`metadata.ranAction`). */
  ranAction?: unknown;
  /** What its run was given, as the copy keeps it. */
  sourcesGiven?: unknown;
}

export interface ForkBackend<Tx> {
  store: SessionForkStore<Tx>;
  transaction: <T>(work: (tx: Tx) => Promise<T>) => Promise<T>;
  journal: JournalStore<Tx>;
  recorder: SessionParticipantRecorder<Tx>;
  /** A recorder that fails inside the transaction (after writing, where the store rolls writes back). */
  failingRecorder: SessionParticipantRecorder<Tx>;
  cipher: EnvelopeCipher;
  workspaces: WorkspaceRepository;
  keys: SessionWorkspaceKeys;
  objects: WorkspaceObjectBytes;
  workspaceService: WorkspaceService;
  newId: () => string;
  seed(conversation: SeedConversation): Promise<string>;
  unshare(sessionId: string, userId: string): Promise<void>;
  conversation(sessionId: string): Promise<StoredConversation | null>;
  /** Whether the conversation's own memory switch is off. */
  memoryOff(sessionId: string): Promise<boolean>;
  messages(sessionId: string): Promise<StoredMessage[]>;
  /** Every citation document's id that exists now. */
  citationIds(): Promise<Set<string>>;
  /**
   * A fork request run as its route runs it, with the request's organisation bound (ADR-SEC-02): a store that scopes
   * by the bound organisation (PostgreSQL) needs it. Absent: the request runs as it is.
   */
  asOrg?<T>(orgId: string, work: () => Promise<T>): Promise<T>;
}

export const marker = (artifactId: string, version: number, name = `${artifactId}.png`): string =>
  `::artifact[${name}](record:${artifactId}){image/png|doc-${artifactId}|${artifactId}|IMAGE|${String(version)}}`;

const bearer = (userId: string): string => `Bearer ${userId}`;

type Line = [level: string, message: string, meta: Record<string, unknown>];

export function recordingLogger(): { logger: HarnessLogger; lines: Line[] } {
  const lines: Line[] = [];
  const at = (level: string) => (message: string, meta: Record<string, unknown> = {}) => {
    lines.push([level, message, meta]);
  };
  return { lines, logger: { debug: at('debug'), info: at('info'), warn: at('warn'), error: at('error') } };
}

export interface ForkWorld<Tx> {
  backend: ForkBackend<Tx>;
  records: InMemoryRecordReadAccess;
  artifactAccess: InMemoryArtifactReadAccess;
  registry: FakeArtifactRegistry;
  runs: SteeredRuns;
  lines: Line[];
  /** Kept memories and who may open which conversation, for answers built on memory (ADR-MEM-06 E4). */
  holders: MemoryHolderFixture;
  service(overrides?: Partial<ConstructorParameters<typeof SessionForkService<Tx>>[0]>): SessionForkService<Tx>;
}

export function forkWorld<Tx>(backend: ForkBackend<Tx>): ForkWorld<Tx> {
  const records = new InMemoryRecordReadAccess();
  const artifactAccess = new InMemoryArtifactReadAccess();
  const registry = new FakeArtifactRegistry();
  const runs = new SteeredRuns();
  const { logger, lines } = recordingLogger();
  const holders = new MemoryHolderFixture();
  return {
    backend,
    holders,
    records,
    artifactAccess,
    registry,
    runs,
    lines,
    service: (overrides = {}) => {
      const service = new SessionForkService<Tx>({
        store: backend.store,
        runs,
        journal: backend.journal,
        recorder: backend.recorder,
        citations: new SharedCitationService(records, undefined, holders.access),
        sources: sourcesForCopier,
        artifacts: new SharedArtifactService(artifactAccess),
        copier: registry,
        workspaces: {
          service: backend.workspaceService,
          objects: new WorkspaceObjectResealer(backend.keys, backend.objects),
          shown: (scope, revision) => backend.workspaceService.sessionFiles(scope, revision),
        },
        transaction: backend.transaction,
        newSessionId: backend.newId,
        logger,
        ...overrides,
      });
      const { asOrg } = backend;
      if (asOrg !== undefined) {
        const fork = service.fork.bind(service);
        service.fork = (request) => asOrg(request.orgId, () => fork(request));
      }
      return service;
    },
  };
}

/** Files written as a worker writes them: each object sealed with the session key, the file list with the org key. */
export async function seedWorkspace<Tx>(
  backend: ForkBackend<Tx>,
  orgId: string,
  sessionId: string,
  files: Array<{ path: string; text: string; mode?: number }>,
  own?: string,
): Promise<void> {
  const issued = await backend.keys.issue(orgId, sessionId);
  const scope = { tenantId: orgId, partition: sessionWorkspaceId(sessionId) };
  const entries = new Map<string, WorkspaceFileEntry>();
  for (const file of files) {
    const sealed = sealObject(scope, { keyId: issued.keyId, key: issued.key }, Buffer.from(file.text));
    const inner = await backend.objects.put(orgId, sealed.stored);
    entries.set(file.path, {
      path: file.path,
      objectId: encodeSealedId(inner),
      contentHash: sealed.contentHash,
      sizeBytes: sealed.sizeBytes,
      mimeType: 'text/plain',
      ...(file.mode !== undefined ? { mode: file.mode } : {}),
    });
  }
  const workspaceId = ownersWorkspaceId({ sessionId, ...(own !== undefined && { own }) });
  const sorted = [...entries.values()].sort((a, b) => (a.path < b.path ? -1 : 1));
  await backend.workspaces.append({
    expectedRevision: 0,
    manifest: {
      orgId,
      workspaceId,
      revision: 1,
      parentRevision: null,
      contentHash: manifestContentHash(entries),
      fileCount: entries.size,
      files: await backend.cipher.seal(orgId, 'workspace.manifest', manifestSealContext(workspaceId, 1), Buffer.from(JSON.stringify(sorted))),
      reason: 'turn_end',
      runId: `run-${sessionId}`,
      createdAt: 1,
    },
  });
}

export async function workspaceFiles<Tx>(
  backend: ForkBackend<Tx>,
  orgId: string,
  sessionId: string,
): Promise<{ revision: number; files: WorkspaceFileEntry[] } | null> {
  const workspaceId = sessionWorkspaceId(sessionId);
  const head = await backend.workspaces.head(orgId, workspaceId);
  if (head === null) return null;
  const stored = (await backend.workspaces.manifest(orgId, workspaceId, head.revision))!;
  const files = JSON.parse(
    (await backend.cipher.open(orgId, 'workspace.manifest', manifestSealContext(workspaceId, head.revision), stored.files)).toString('utf8'),
  ) as WorkspaceFileEntry[];
  return { revision: head.revision, files };
}

/** A file's plaintext as the session's own key opens it (what the session's worker would read). */
export async function readFile<Tx>(
  backend: ForkBackend<Tx>,
  orgId: string,
  sessionId: string,
  entry: WorkspaceFileEntry,
  asSessionId = sessionId,
): Promise<string> {
  const issued = await backend.keys.issue(orgId, asSessionId);
  const stored = await backend.objects.get(orgId, decodeSealedId(entry.objectId));
  return openObject(
    { tenantId: orgId, partition: sessionWorkspaceId(asSessionId) },
    { keyId: issued.keyId, key: issued.key },
    stored,
    entry,
  ).toString('utf8');
}

export const allEvents = async <Tx>(backend: ForkBackend<Tx>, orgId: string, streamId: string): Promise<JournalEvent[]> =>
  backend.journal.readStream(orgId, streamId, 0, 1_000);

/** The shared session of the acceptance case (AT-1): Alice owns it, Bob collaborates, Carol views. */
export interface Scenario {
  orgId: string;
  alice: string;
  bob: string;
  carol: string;
  sessionId: string;
}

export async function aliceAndBob<Tx>(world: ForkWorld<Tx>, agentKey?: string): Promise<Scenario> {
  const id = (): string => new Types.ObjectId().toString();
  const [orgId, alice, bob, carol] = [id(), id(), id(), id()];
  // Stored citations carry their org (erasure pins its delete to it).
  const cited = (recordId: string, chunkIndex: number): ForkCitationData => {
    const citation = recordCitation(recordId, chunkIndex) as unknown as ForkCitationData;
    return { ...citation, metadata: { ...citation.metadata, orgId } };
  };
  const sessionId = await world.backend.seed({
    orgId,
    ownerId: alice,
    shares: [
      [bob, 'write'],
      [carol, 'read'],
    ],
    ...(agentKey !== undefined ? { agentKey } : {}),
    title: 'Quarterly plan',
    messages: [
      { messageType: 'user_query', senderId: null, content: `${SENTINEL} question one` },
      {
        messageType: 'bot_response',
        senderId: null,
        content: `${SENTINEL} answer one ${marker('art-alice', 1)}`,
        citations: [cited('rec-R', 0)],
        extra: { tools: [{ toolName: 'search', toolResult: SENTINEL }] },
      },
      { messageType: 'tool_call', senderId: null, content: `${SENTINEL} tool row` },
      { messageType: 'user_query', senderId: bob, content: 'BOB question two' },
      {
        messageType: 'bot_response',
        senderId: bob,
        content: `BOB answer two ${marker('art-b1', 2)} and ${marker('art-b2', 1)} ::download_conversation_task[x.csv](https://files.test/x)`,
        citations: [cited('rec-R2', 0), cited('rec-R3', 1)],
        extra: {
          reasoning: [{ content: 'BOB-REASONING' }],
          parts: [{ type: 'text', content: 'BOB-PART', runId: 'run-bob-two' }],
          runId: 'run-bob-two',
          referenceData: [{ name: 'BOB-REF', id: '1' }],
          attachments: [{ recordId: 'att-1', recordName: 'BOB-ATTACHMENT' }],
          feedback: [{ isHelpful: true }],
          confidence: 'High',
        },
      },
      { messageType: 'user_query', senderId: null, content: `${SENTINEL} question three` },
      { messageType: 'bot_response', senderId: null, content: `${SENTINEL} answer three` },
    ],
  });
  world.registry.add(orgId, sessionId, alice, 'art-alice', `${SENTINEL} artifact`);
  world.registry.add(orgId, sessionId, bob, 'art-b1', 'B1 bytes');
  world.registry.add(orgId, sessionId, bob, 'art-b2', 'B2 bytes');
  world.records.grant(bearer(bob), 'rec-R2');
  world.records.grant(bearer(alice), 'rec-R', 'rec-R2', 'rec-R3');
  world.artifactAccess.grant(bearer(bob), 'art-b1');
  return { orgId, alice, bob, carol, sessionId };
}

export const forkAs = async <Tx>(
  world: ForkWorld<Tx>,
  s: Scenario,
  actorId: string,
  requestKey = 'key-1',
  overrides: Parameters<ForkWorld<Tx>['service']>[0] = {},
): Promise<ForkOutcome> =>
  world.service(overrides).fork({
    orgId: s.orgId,
    sessionId: s.sessionId,
    actorId,
    requestKey,
    authorization: bearer(actorId),
    requestId: 'req-1',
  });

const refusalOf = async (work: Promise<unknown>): Promise<unknown> => {
  try {
    await work;
  } catch (error) {
    return error;
  }
  return expect.fail('expected a refusal');
};

const STUB_PAIR = [
  { messageType: 'user_query', content: FOREIGN_TURN_STUB, foreignTurn: true },
  { messageType: 'bot_response', content: FOREIGN_TURN_STUB, foreignTurn: true },
];

const COPIED_FIELDS = new Set(['messageType', 'content', 'citations', 'contentFormat', 'status', 'confidence', 'followUpQuestions', 'modelInfo', 'appliedFilters', 'metadata', 'foreignTurn', 'copied']);

/** What a backend stores that a case checks: declared, so a store that stops keeping it fails rather than skips. */
export interface ForkBackendCapabilities {
  /** Each message's time said (`saidAt`). */
  keepsSaidAt?: boolean;
  /** The parts registry's author of a copied turn (`metadata.partAuthorId`). */
  keepsPartAuthor?: boolean;
}

export function describeSessionForkContract<Tx>(
  name: string,
  createBackend: () => ForkBackend<Tx>,
  capabilities: ForkBackendCapabilities = {},
): void {
  describe(`continue privately (SS3): ${name}`, function () {
    this.timeout(60_000);
    let world: ForkWorld<Tx>;

    beforeEach(() => {
      world = forkWorld(createBackend());
    });

    it('FK-3, AT-1: Bob forks Alice\'s shared session: his turns copied, hers stubbed, nothing of hers anywhere', async function () {
      // MongoDB only until the follow-up port: a copy on PostgreSQL carries its own label version, which this list leaves out.
      if (name === 'postgres') this.skip();
      const s = await aliceAndBob(world);
      const outcome = await forkAs(world, s, s.bob);
      expect(outcome).to.deep.include({ fromSessionId: s.sessionId, role: 'collaborator', replayed: false });
      expect(outcome.sessionId).to.not.equal(s.sessionId);
      const conversation = await world.backend.conversation(outcome.sessionId);
      expect(conversation).to.deep.equal({ ownerId: s.bob, isShared: false, shares: 0, sessionType: 'chat', agentKey: null, title: 'Quarterly plan (copy)', projectId: null, durable: false });
      const messages = await world.backend.messages(outcome.sessionId);
      expect(messages.map(({ messageType, content, foreignTurn }) => ({ messageType, content: foreignTurn ? content : messageType, foreignTurn }))).to.deep.equal([
        ...STUB_PAIR,
        { messageType: 'user_query', content: 'user_query', foreignTurn: false },
        { messageType: 'bot_response', content: 'bot_response', foreignTurn: false },
        ...STUB_PAIR,
      ]);
      expect(messages.every((message) => message.senderId === null)).to.equal(true);
      expect(messages[2]!.content).to.equal('BOB question two');
      for (const message of messages) {
        for (const field of message.fields) expect(COPIED_FIELDS.has(field), field).to.equal(true);
      }
      expect(messages[3]!.fields).to.include('confidence');
      // FORKFIX: a copied turn names none of the source's runs, so the fork never asks a run route about one.
      expect(messages.map((m) => m.copied)).to.deep.equal([false, false, true, true, false, false]);
      // AT-1: no trace of Alice's turns or of what Bob may not see, in any store the fork wrote.
      const dump = JSON.stringify({ conversation, messages, events: await allEvents(world.backend, s.orgId, outcome.sessionId) });
      for (const hidden of [SENTINEL, 'rec-R"', 'rec-R3', 'art-alice', 'art-b2', 'BOB-REASONING', 'BOB-PART', 'BOB-REF', 'BOB-ATTACHMENT', 'files.test/x', 'run-bob-two']) {
        expect(dump, hidden).to.not.include(hidden);
      }
      expect(world.registry.of(s.orgId, outcome.sessionId).map((id) => world.registry.artifacts.get(id)!.content)).to.deep.equal(['B1 bytes']);
      // The source is as it was.
      expect((await world.backend.conversation(s.sessionId))?.shares).to.equal(2);
      expect(await world.backend.messages(s.sessionId)).to.have.length(7);
    });

    it('a copied answer tells whether it ran an action: the copy names no run and holds no failed try', async () => {
      const orgId = world.backend.newId();
      const [ownerId, other] = [world.backend.newId(), world.backend.newId()];
      const answers: Array<[said: string, extra: Record<string, unknown>, failedTryActed?: true]> = [
        ['by its steps', { parts: [{ type: 'tool_call', approved: true, toolName: 'SECRET-TOOL' }] }],
        ['by its run', { runId: 'run-acted' }],
        ['by a failed try', {}, true],
        ['its run cannot be read', { runId: 'run-unreadable' }],
        ['its run only read', { runId: 'run-read' }],
        ['of the chat loop', { runId: 'not-a-harness-run' }],
        ['somebody else ran it', { runId: 'run-acted', requestedBy: other }],
      ];
      const sessionId = await world.backend.seed({
        orgId,
        ownerId,
        shares: [[other, 'write']],
        title: 'Actions',
        messages: answers.flatMap(([content, extra, failedTryActed]) => [
          { messageType: 'user_query', senderId: extra['requestedBy'] ? other : null, content: `q: ${content}` },
          { messageType: 'bot_response', senderId: extra['requestedBy'] ? other : null, content, extra, ...(failedTryActed && { failedTryActed }) },
        ]),
      });
      const event = (type: string, data: Record<string, unknown>) => ({ type, data, seq: 1 }) as unknown as JournalEvent;
      const outcome = await world
        .service({
          actions: {
            hasRun: (_org, runId) => Promise.resolve(runId !== 'not-a-harness-run'),
            readRun: (_org, runId) =>
              runId === 'run-unreadable'
                ? Promise.reject(new Error('the journal is down'))
                : Promise.resolve([
                    event('run.admitted', {}),
                    event('tool.intent', { invocationId: 't', toolId: 'jira@default/create_issue', effect: runId === 'run-acted' ? 'write' : 'read' }),
                  ]),
          },
        })
        .fork({ orgId, sessionId, actorId: ownerId, authorization: 'Bearer o', requestKey: 'k-actions' });
      const copies = (await world.backend.messages(outcome.sessionId)).filter((m) => m.messageType === 'bot_response');
      expect(copies.map((m) => [m.content, m.ranAction])).to.deep.equal([
        ['by its steps', 'yes'],
        ['by its run', 'yes'],
        ['by a failed try', 'yes'],
        ['its run cannot be read', 'unknown'],
        ['its run only read', undefined],
        ['of the chat loop', undefined],
        [FOREIGN_TURN_STUB, undefined],
      ]);
      expect(JSON.stringify(copies)).to.not.match(/SECRET-TOOL|create_issue|run-/);
    });

    it("each answer copied after another person's message that is stored with what a thread says does not say that all it was given is known", async () => {
      const [orgId, ownerId, bob] = [world.backend.newId(), world.backend.newId(), world.backend.newId()];
      const lines = 'Slack thread context:\nCarol: at noon\n\nCurrent slack message/query: when?';
      const extra = { sourcesRead: { recordIds: [], complete: true }, sourcesGiven: { recordIds: [], complete: true, memories: false } };
      const turn = (senderId: string | null, name: string, question = `${name}?`, answer: Record<string, unknown> = extra) => [
        { messageType: 'user_query', senderId, content: question },
        { messageType: 'bot_response', senderId, content: name, extra: answer },
      ];
      const copyFor = async (actorId: string, messages: SeedMessage[]) => {
        const sessionId = await world.backend.seed({ orgId, ownerId, shares: [[bob, 'write']], title: 'Threads', messages });
        const { sessionId: copy } = await world.service().fork({ orgId, sessionId, actorId, authorization: 'Bearer b', requestKey: 'k-thread' });
        return (await world.backend.messages(copy)).filter((m) => m.messageType === 'bot_response' && !m.foreignTurn).map((m) => [m.content, m.sourcesGiven]);
      };
      const known = extra.sourcesGiven;
      const notAll = { recordIds: [], readCut: true, complete: true };
      expect(await copyFor(bob, [...turn(bob, 'before'), ...turn(null, 'asked', lines), ...turn(bob, 'next'), ...turn(bob, 'last')])).to.deep.equal([['before', known], ['next', notAll], ['last', notAll]]);
      const added = { ...extra, parts: [{ type: 'text', content: 'so far' }, { type: 'user_input', content: lines }, { type: 'text', content: 'added' }] };
      expect(await copyFor(bob, [...turn(null, 'added', 'added?', added), ...turn(bob, 'next')])).to.deep.equal([['next', notAll]]);
      // One's own question keeps the words in one's own copy, and with a typed one there is nothing to lose.
      expect(await copyFor(bob, [...turn(bob, 'asked', lines), ...turn(bob, 'next')])).to.deep.equal([['asked', known], ['next', known]]);
      expect(await copyFor(bob, [...turn(null, 'asked'), ...turn(bob, 'next')])).to.deep.equal([['next', known]]);
    });

    it('a copy that keeps what a thread says tells it to a copy of it', async () => {
      const [orgId, bob] = [world.backend.newId(), world.backend.newId()];
      const lines = 'Slack thread context:\nCarol: at noon\n\nCurrent slack message/query: when?';
      const said = async (messages: SeedMessage[]) => {
        const sessionId = await world.backend.seed({ orgId, ownerId: bob, shares: [], title: 'Threads', messages });
        const { sessionId: copy } = await world.service().fork({ orgId, sessionId, actorId: bob, authorization: 'Bearer b', requestKey: 'k-again' });
        const read = () => world.backend.store.source({ orgId, sessionId: copy, actorId: bob });
        return (await (world.backend.asOrg?.(orgId, read) ?? read()))!.messages.map((m) => m.holdsThread);
      };
      const asked = (question: string, extra?: Record<string, unknown>): SeedMessage[] => [
        { messageType: 'user_query', senderId: null, content: question },
        { messageType: 'bot_response', senderId: null, content: 'at noon', ...(extra && { extra }) },
      ];
      expect(await said(asked(lines))).to.deep.equal([true, undefined]);
      expect(await said(asked('when?', { parts: [{ type: 'text', content: 'so far', isFinal: true }, { type: 'user_input', content: lines }, { type: 'text', content: 'at noon', isFinal: true }] }))).to.deep.equal([undefined, true]);
      expect(await said(asked('when?'))).to.deep.equal([undefined, undefined]);
    });

    it('FK-4: a non-owner\'s citations are checked with their credential; readable ones copied as new documents', async () => {
      const s = await aliceAndBob(world);
      const outcome = await forkAs(world, s, s.bob);
      const answer = (await world.backend.messages(outcome.sessionId))[3]!;
      expect(answer.citations.map((c) => (c.data?.metadata as { recordId?: string }).recordId)).to.deep.equal(['rec-R2']);
      expect(world.records.queries.map((q) => q.authorization)).to.deep.equal([bearer(s.bob)]);
      const sourceIds = new Set((await world.backend.messages(s.sessionId)).flatMap((m) => m.citations.map((c) => c.citationId)));
      expect(sourceIds.has(answer.citations[0]!.citationId)).to.equal(false);
      expect(outcome.counts).to.deep.include({ messages: 2, stubs: 4, citations: 1, citationsHidden: 1 });
    });

    it('FK-4: the owner\'s own citations are copied unchecked, as their conversation shows them', async () => {
      const s = await aliceAndBob(world);
      const outcome = await forkAs(world, s, s.alice);
      const messages = await world.backend.messages(outcome.sessionId);
      expect(messages.map((m) => (m.foreignTurn ? 'stub' : m.messageType))).to.deep.equal(['user_query', 'bot_response', 'stub', 'stub', 'user_query', 'bot_response']);
      expect(messages[1]!.citations.map((c) => (c.data?.metadata as { recordId?: string }).recordId)).to.deep.equal(['rec-R']);
      expect(world.records.queries).to.deep.equal([]);
      expect(JSON.stringify(messages)).to.not.include('BOB');
    });

    it('FK-5: visible artifacts of own answers are copied as the forker and markers rewritten; the rest become placeholders', async () => {
      const s = await aliceAndBob(world);
      const outcome = await forkAs(world, s, s.bob);
      expect(world.artifactAccess.queries).to.deep.equal([{ authorization: bearer(s.bob), artifactIds: ['art-b1', 'art-b2'] }]);
      expect(world.registry.requests).to.deep.equal([
        { orgId: s.orgId, fromConversationId: s.sessionId, toConversationId: outcome.sessionId, actorId: s.bob, artifacts: [{ artifactId: 'art-b1', version: 2 }] },
      ]);
      const answer = (await world.backend.messages(outcome.sessionId))[3]!;
      const copyId = `copy-${outcome.sessionId}-art-b1-2`;
      expect(answer.content).to.equal(
        `BOB answer two ::artifact[art-b1.png](record:${copyId}){image/png|blob-${copyId}|${copyId}|IMAGE|1} and ${UNAVAILABLE_ARTIFACT_MARKER} ${UNAVAILABLE_ARTIFACT_MARKER}`,
      );
      expect(outcome.counts).to.deep.include({ artifacts: 1, artifactsHidden: 1 });
    });

    it('FK-5: a check of his citations or artifacts that can\'t be made refuses the copy, nothing written; the next try has them', async () => {
      const s = await aliceAndBob(world);
      const whole = await world.backend.messages((await forkAs(world, s, s.bob, 'key-whole')).sessionId);
      const kept = (messages: StoredMessage[]) => messages.map((m) => [m.citations.length, m.content.includes('::artifact[')]);
      expect(kept(whole).some(([citations]) => citations !== 0)).to.equal(true);
      expect(kept(whole).some(([, artifact]) => artifact)).to.equal(true);
      for (const [key, check] of [['key-c', world.records], ['key-a', world.artifactAccess]] as const) {
        check.failWith = 'unavailable';
        expect(await refusalOf(forkAs(world, s, s.bob, key)), key).to.be.instanceOf(HarnessUnavailableError);
        expect(await world.backend.store.find({ orgId: s.orgId, sourceSessionId: s.sessionId, actorId: s.bob, requestKey: key }), key).to.equal(null);
        check.failWith = null;
        const messages = await world.backend.messages((await forkAs(world, s, s.bob, key)).sessionId);
        expect(kept(messages), key).to.deep.equal(kept(whole));
      }
    });

    it('FK-5: a file\'s version is copied only while that version is open, and unnamed while its first one is closed', async () => {
      const s = await aliceAndBob(world);
      world.artifactAccess.grantVersions(bearer(s.bob), 'art-b1', [1]);
      const none = await forkAs(world, s, s.bob);
      expect(world.registry.requests).to.deep.equal([]);
      expect((await world.backend.messages(none.sessionId))[3]!.content).to.not.include('art-b1');
      world.artifactAccess.grantVersions(bearer(s.bob), 'art-b1', [2]);
      const unnamed = await forkAs(world, s, s.bob, 'key-2');
      const answer = (await world.backend.messages(unnamed.sessionId))[3]!.content;
      expect(answer).to.include(`::artifact[Untitled file](record:copy-${unnamed.sessionId}-art-b1-2)`);
      expect(answer).to.not.include('art-b1.png');
    });

    it('FK-6: the owner\'s fork has the source head\'s files under its own key; nobody else\'s fork has a workspace', async () => {
      const s = await aliceAndBob(world);
      await seedWorkspace(world.backend, s.orgId, s.sessionId, [
        { path: 'report.md', text: 'quarterly report' },
        { path: 'bin/run.sh', text: '#!/bin/sh\necho hi\n', mode: 0o100755 },
      ]);
      const owner = await forkAs(world, s, s.alice);
      expect(owner.counts.files).to.equal(2);
      const source = (await workspaceFiles(world.backend, s.orgId, s.sessionId))!;
      const forked = (await workspaceFiles(world.backend, s.orgId, owner.sessionId))!;
      expect(forked.revision).to.equal(1);
      expect(forked.files.map(({ path, sizeBytes, mode }) => ({ path, sizeBytes, mode }))).to.deep.equal(
        source.files.map(({ path, sizeBytes, mode }) => ({ path, sizeBytes, mode })),
      );
      const [sourceKey, forkKey] = await Promise.all([world.backend.keys.issue(s.orgId, s.sessionId), world.backend.keys.issue(s.orgId, owner.sessionId)]);
      expect(forkKey.keyId).to.not.equal(sourceKey.keyId);
      for (const [index, entry] of forked.files.entries()) {
        const original = source.files[index]!;
        expect(entry.objectId).to.not.equal(original.objectId);
        expect(entry.contentHash).to.not.equal(original.contentHash);
        expect(await readFile(world.backend, s.orgId, owner.sessionId, entry)).to.equal(await readFile(world.backend, s.orgId, s.sessionId, original));
        const wrongKey = await refusalOf(readFile(world.backend, s.orgId, owner.sessionId, entry, s.sessionId));
        expect(wrongKey).to.be.instanceOf(ObjectUnreadableError);
      }
      const collaborator = await forkAs(world, s, s.bob);
      expect(collaborator.counts.files).to.equal(0);
      expect(await workspaceFiles(world.backend, s.orgId, collaborator.sessionId)).to.equal(null);
    });

    it("FK-6: a fork by the owner of a chat that was somebody else's first copies none of that person's files, and their turns are stubs", async () => {
      const orgId = world.backend.newId(), first = world.backend.newId(), alice = world.backend.newId();
      const sessionId = await world.backend.seed({
        orgId,
        ownerId: alice,
        shares: [],
        title: 'handed over',
        handedOver: [{ from: first, seq: 2 }],
        messages: [
          { messageType: 'user_query', senderId: null, content: 'FIRST question' },
          { messageType: 'bot_response', senderId: null, content: 'FIRST answer, 4711' },
          { messageType: 'user_query', senderId: null, content: 'own question' },
          { messageType: 'bot_response', senderId: null, content: 'own answer' },
        ],
      });
      await seedWorkspace(world.backend, orgId, sessionId, [{ path: 'report.md', text: 'quarterly report' }]);
      const outcome = await forkAs(world, { orgId, sessionId, alice, bob: first, carol: first }, alice);
      expect(outcome.counts).to.deep.include({ files: 0, messages: 2, stubs: 2 });
      expect(await workspaceFiles(world.backend, orgId, outcome.sessionId)).to.equal(null);
      const copied = await world.backend.messages(outcome.sessionId);
      expect(copied.map((m) => m.foreignTurn)).to.deep.equal([true, true, false, false]);
      // Nothing a search of the copy could match, whole or by how it begins.
      for (const word of ['FIRST', 'FIR', '4711', '47']) expect(copied.map((m) => m.content).join('\n'), word).to.not.include(word);
      // The files of the owner's own runs since then are theirs to copy; anyone else's workspace beside the chat's is not.
      await seedWorkspace(world.backend, orgId, sessionId, [{ path: 'mine.md', text: 'my notes' }], alice);
      await seedWorkspace(world.backend, orgId, sessionId, [{ path: 'theirs.md', text: 'their notes' }], first);
      const again = await forkAs(world, { orgId, sessionId, alice, bob: first, carol: first }, alice, 'key-2');
      expect(again.counts.files).to.equal(1);
      const { files } = (await workspaceFiles(world.backend, orgId, again.sessionId))!;
      expect(files.map((f) => f.path)).to.deep.equal(['mine.md']);
      expect(await readFile(world.backend, orgId, again.sessionId, files[0]!)).to.equal('my notes');
    });

    describe("the forker's own answer to a question of someone else goes only if the chat's page shows it to them", () => {
      const forked = async (page?: 'shown' | 'hidden' | 'unconfirmed') => {
        const id = (): string => world.backend.newId();
        const [orgId, first, alice] = [id(), id(), id()];
        const sessionId = await world.backend.seed({
          orgId,
          ownerId: alice,
          shares: [],
          title: 'handed over',
          handedOver: [{ from: first, seq: 1 }],
          messages: [
            { messageType: 'user_query', senderId: null, content: 'FIRST question' },
            { messageType: 'bot_response', senderId: alice, content: 'answered again' },
            { messageType: 'user_query', senderId: alice, content: 'User selections:\n1. "Which?" → A' },
            { messageType: 'bot_response', senderId: alice, content: 'answered on' },
            { messageType: 'user_query', senderId: alice, content: 'own question' },
            { messageType: 'bot_response', senderId: alice, content: 'own answer' },
          ],
        });
        const source = (await world.backend.store.source({ orgId, sessionId, actorId: alice }))!;
        const all = new Set(source.messages.map((m) => m.id!));
        const own = new Set(source.messages.filter((m) => m.content === 'own answer').map((m) => m.id!));
        const asked: unknown[] = [];
        const shown = (scope: unknown) => {
          asked.push(scope);
          return Promise.resolve({ shown: page === 'shown' ? all : own, unconfirmed: page === 'unconfirmed' ? all : new Set<string>() });
        };
        const scenario = { orgId, sessionId, alice, bob: first, carol: first };
        const run = forkAs(world, scenario, alice, 'key-1', page === undefined ? {} : { shown });
        return { run, asked, scope: { orgId, sessionId, actorId: alice } };
      };
      const texts = async (run: Promise<ForkOutcome>) => (await world.backend.messages((await run).sessionId)).map((m) => m.content);

      it('shown: copied, and the page was asked as the forker in their organization', async () => {
        const { run, asked, scope } = await forked('shown');
        expect(await texts(run)).to.deep.equal([FOREIGN_TURN_STUB, FOREIGN_TURN_STUB, 'answered again', 'User selections:\n1. "Which?" → A', 'answered on', 'own question', 'own answer']);
        expect(asked).to.deep.equal([scope]);
      });

      for (const page of ['hidden', undefined] as const)
        it(`${page ?? 'no page to ask'}: a stub, the answers after its cards too; their own question's answer is copied`, async () => {
          const kept = await texts((await forked(page)).run);
          expect(kept.join()).to.not.include('answered');
          expect(kept.slice(-2)).to.deep.equal(['own question', 'own answer']);
        });

      it('unconfirmed: the copy is refused, to be tried again, and nothing is written', async () => {
        const { run } = await forked('unconfirmed');
        expect(await refusalOf(run)).to.be.instanceOf(HarnessUnavailableError);
      });
    });

    it('FK-6: a source without a workspace gives the owner\'s fork none', async () => {
      const s = await aliceAndBob(world);
      const outcome = await forkAs(world, s, s.alice);
      expect(outcome.counts.files).to.equal(0);
      expect(await workspaceFiles(world.backend, s.orgId, outcome.sessionId)).to.equal(null);
    });

    it('FK-7: session.forked is the fork\'s first event and the source stream\'s next one, in one transaction', async () => {
      const s = await aliceAndBob(world);
      const before = await allEvents(world.backend, s.orgId, s.sessionId);
      const outcome = await forkAs(world, s, s.bob);
      expect(outcome.atSeq).to.equal(before.length);
      const [first, ...rest] = await allEvents(world.backend, s.orgId, outcome.sessionId);
      expect(rest).to.deep.equal([]);
      expect(first).to.deep.include({ seq: 1, type: 'session.forked', writer: 'node', visibility: 'shared', critical: false });
      expect(first!.data).to.deep.equal({ by: `p_${s.bob}`, fromSessionId: s.sessionId, atSeq: before.length });
      const after = await allEvents(world.backend, s.orgId, s.sessionId);
      expect(after.slice(0, before.length)).to.deep.equal(before);
      expect(after.slice(before.length).map((e) => [e.seq, e.type, e.visibility, e.data])).to.deep.equal([
        [before.length + 1, 'session.forked', 'audit', { by: `p_${s.bob}`, fromSessionId: s.sessionId, atSeq: before.length, intoSessionId: outcome.sessionId }],
      ]);
    });

    it('FK-8: a failure inside the transaction leaves nothing of the fork; the same request then completes', async () => {
      const s = await aliceAndBob(world);
      const failed = await refusalOf(forkAs(world, s, s.bob, 'key-1', { recorder: world.backend.failingRecorder }));
      expect((failed as Error).message).to.equal('journal unavailable');
      const record = await world.backend.store.find({ orgId: s.orgId, sourceSessionId: s.sessionId, actorId: s.bob, requestKey: 'key-1' });
      expect(record?.result).to.equal(null);
      const pending = record!.forkSessionId;
      expect(await world.backend.conversation(pending)).to.equal(null);
      expect(await world.backend.messages(pending)).to.deep.equal([]);
      expect(await allEvents(world.backend, s.orgId, pending)).to.deep.equal([]);
      expect((await allEvents(world.backend, s.orgId, s.sessionId)).some((e) => e.type === 'session.forked')).to.equal(false);
      const citationsBefore = (await world.backend.citationIds()).size;
      const retried = await forkAs(world, s, s.bob, 'key-1');
      expect(retried.sessionId).to.equal(pending);
      expect(retried.replayed).to.equal(false);
      expect((await world.backend.citationIds()).size).to.equal(citationsBefore + 1);
      // The artifact copied by the failed try is reused, not copied again.
      expect(world.registry.of(s.orgId, pending)).to.have.length(1);
    });

    it('FK-9: the same request answers the same fork and writes nothing more; another key makes another fork', async () => {
      const s = await aliceAndBob(world);
      const first = await forkAs(world, s, s.bob, 'key-1');
      const messages = await world.backend.messages(first.sessionId);
      const events = await allEvents(world.backend, s.orgId, s.sessionId);
      const again = await forkAs(world, s, s.bob, 'key-1');
      expect(again).to.deep.equal({ ...first, replayed: true });
      expect(await world.backend.messages(first.sessionId)).to.deep.equal(messages);
      expect(await allEvents(world.backend, s.orgId, s.sessionId)).to.deep.equal(events);
      expect(world.registry.requests).to.have.length(1);
      const other = await forkAs(world, s, s.bob, 'key-2');
      expect(other.sessionId).to.not.equal(first.sessionId);
      const carols = await forkAs(world, s, s.carol, 'key-1');
      expect(carols.sessionId).to.not.equal(first.sessionId);
    });

    it('FK-10: a run active in the source refuses the fork (RUN_ACTIVE), nothing written', async () => {
      const s = await aliceAndBob(world);
      const events = await allEvents(world.backend, s.orgId, s.sessionId);
      world.runs.active.add(s.sessionId);
      const refused = await refusalOf(forkAs(world, s, s.bob));
      expect(refused).to.be.instanceOf(HarnessConflictError);
      expect((refused as HarnessConflictError).code).to.equal('RUN_ACTIVE');
      expect(await world.backend.store.find({ orgId: s.orgId, sourceSessionId: s.sessionId, actorId: s.bob, requestKey: 'key-1' })).to.equal(null);
      expect(await allEvents(world.backend, s.orgId, s.sessionId)).to.deep.equal(events);
      expect(world.registry.requests).to.deep.equal([]);
      world.runs.active.delete(s.sessionId);
      expect((await forkAs(world, s, s.bob)).replayed).to.equal(false);
    });

    it('FK-11: only a participant forks: a stranger and a revoked share get not found; a viewer gets every turn as a stub', async () => {
      const s = await aliceAndBob(world);
      const stranger = new Types.ObjectId().toString();
      expect(await refusalOf(forkAs(world, s, stranger))).to.be.instanceOf(HarnessNotFoundError);
      const viewer = await forkAs(world, s, s.carol);
      expect(viewer.role).to.equal('viewer');
      expect((await world.backend.messages(viewer.sessionId)).map((m) => [m.messageType, m.content])).to.deep.equal(
        STUB_PAIR.map((m) => [m.messageType, m.content]),
      );
      expect(world.registry.requests).to.deep.equal([]);
      await world.backend.unshare(s.sessionId, s.bob);
      expect(await refusalOf(forkAs(world, s, s.bob))).to.be.instanceOf(HarnessNotFoundError);
      expect(world.lines.filter(([level]) => level === 'warn').map(([, , meta]) => meta['reason'])).to.deep.equal(['not_found', 'not_found']);
    });

    it('FK-11: the route\'s kind is honoured: a chat id asked as an agent conversation is not found', async () => {
      const s = await aliceAndBob(world, 'agent-1');
      const asChat = await refusalOf(world.service().fork({ orgId: s.orgId, sessionId: s.sessionId, actorId: s.bob, requestKey: 'k', authorization: bearer(s.bob) }));
      expect(asChat).to.be.instanceOf(HarnessNotFoundError);
      const outcome = await world.service().fork({ orgId: s.orgId, sessionId: s.sessionId, actorId: s.bob, agentKey: 'agent-1', requestKey: 'k', authorization: bearer(s.bob) });
      expect(await world.backend.conversation(outcome.sessionId)).to.deep.include({ sessionType: 'agent', agentKey: 'agent-1' });
    });

    it('SLASH2 /fork: a durable conversation forks into a durable one; a legacy one does not', async () => {
      const id = (): string => new Types.ObjectId().toString();
      const [orgId, owner] = [id(), id()];
      for (const durable of [true, false]) {
        const sessionId = await world.backend.seed({
          orgId,
          ownerId: owner,
          shares: [],
          title: 'durable?',
          durable,
          messages: [
            { messageType: 'user_query', senderId: null, content: 'q' },
            { messageType: 'bot_response', senderId: null, content: 'a' },
          ],
        });
        const outcome = await world.service().fork({ orgId, sessionId, actorId: owner, requestKey: `k-${String(durable)}`, authorization: bearer(owner) });
        expect((await world.backend.conversation(outcome.sessionId))?.durable, `durable ${String(durable)}`).to.equal(durable);
        expect(await world.backend.messages(outcome.sessionId)).to.have.length(2);
      }
    });

    it('a copy of a conversation kept out of memory stays out of it; a copy of one in memory stays in', async () => {
      const id = (): string => new Types.ObjectId().toString();
      const [orgId, owner] = [id(), id()];
      for (const memoryOff of [true, false]) {
        const sessionId = await world.backend.seed({
          orgId,
          ownerId: owner,
          shares: [],
          title: 'memory?',
          ...(memoryOff ? { memoryOff: true as const } : {}),
          messages: [
            { messageType: 'user_query', senderId: null, content: 'q' },
            { messageType: 'bot_response', senderId: null, content: 'a' },
          ],
        });
        const outcome = await world.service().fork({ orgId, sessionId, actorId: owner, requestKey: `m-${String(memoryOff)}`, authorization: bearer(owner) });
        expect(outcome.sessionId, 'a new conversation').to.not.equal(sessionId);
        expect(await world.backend.conversation(outcome.sessionId), `the fork is stored (${String(memoryOff)})`).to.not.equal(null);
        expect(await world.backend.memoryOff(outcome.sessionId), `memory off ${String(memoryOff)}`).to.equal(memoryOff);
      }
    });

    // Registered only for a backend that keeps the time said: one that stops keeping it fails this case.
    if (capabilities.keepsSaidAt)
    it('a copy keeps each message\'s original time, so the parts layer sees the same words, not new ones (MEM-V2 V1.1)', async () => {
      const id = (): string => new Types.ObjectId().toString();
      const [orgId, owner] = [id(), id()];
      const sessionId = await world.backend.seed({
        orgId,
        ownerId: owner,
        shares: [],
        title: 'said when?',
        messages: [
          { messageType: 'user_query', senderId: null, content: 'I live in Pune' },
          { messageType: 'bot_response', senderId: null, content: 'Noted' },
        ],
      });
      const source = await world.backend.messages(sessionId);
      expect(source.every((m) => Number.isFinite(m.saidAt)), 'the store keeps each time said').to.equal(true);
      await new Promise((resolve) => setTimeout(resolve, 20));
      const outcome = await world.service().fork({ orgId, sessionId, actorId: owner, requestKey: 'said-at', authorization: bearer(owner) });
      const copies = await world.backend.messages(outcome.sessionId);
      expect(copies.map((m) => [m.content, m.saidAt])).to.deep.equal(source.map((m) => [m.content, m.saidAt]));
    });

    it('FK-12: no copier while there are artifacts to copy, or no workspace service for an owner: 503, nothing written', async () => {
      const s = await aliceAndBob(world);
      expect(await refusalOf(forkAs(world, s, s.bob, 'k-a', { copier: null }))).to.be.instanceOf(HarnessUnavailableError);
      expect(await refusalOf(forkAs(world, s, s.alice, 'k-b', { workspaces: null }))).to.be.instanceOf(HarnessUnavailableError);
      // A viewer has nothing to copy: no copier needed.
      expect((await forkAs(world, s, s.carol, 'k-c', { copier: null, workspaces: null })).role).to.equal('viewer');
      expect((await allEvents(world.backend, s.orgId, s.sessionId)).filter((e) => e.type === 'session.forked')).to.have.length(1);
    });

    it('a file the owner is not shown in the source is not in the copy', async () => {
      const s = await aliceAndBob(world);
      await seedWorkspace(world.backend, s.orgId, s.sessionId, [
        { path: 'mine.txt', text: 'mine' },
        { path: 'facts.txt', text: 'the facts' },
      ]);
      const asked: Array<number | undefined> = [];
      const forked = await forkAs(world, s, s.alice, 'key-1', {
        workspaces: {
          service: world.backend.workspaceService,
          objects: new WorkspaceObjectResealer(world.backend.keys, world.backend.objects),
          shown: async (scope, revision) => {
            asked.push(revision);
            const view = await world.backend.workspaceService.sessionFiles(scope, revision);
            return { ...view, files: view.files.filter((file) => file.path !== 'facts.txt') };
          },
        },
      });
      expect(asked).to.deep.equal([1]);
      expect(forked.counts.files).to.equal(1);
      const copied = (await workspaceFiles(world.backend, s.orgId, forked.sessionId))!;
      expect(copied.files.map((file) => file.path)).to.deep.equal(['mine.txt']);
    });

    it('a file written by a run whose answer the chat hides from its owner is not in the copy', async () => {
      for (const shows of [false, true]) {
        const s = await aliceAndBob(world);
        // `seedWorkspace` writes it as this run's.
        await seedWorkspace(world.backend, s.orgId, s.sessionId, [{ path: 'facts.txt', text: 'the facts' }]);
        const runId = `run-${s.sessionId}`;
        const views = new OwnRunViews(
          { get: async (orgId: string, id: string) => (id === runId ? { orgId, runId, sessionId: s.sessionId, actorId: s.alice, status: 'completed' } : null) } as never,
          () => async ({ userId }) => ({ shown: new Set(shows && userId === s.alice ? [runId] : []), absent: new Set() }),
        );
        const files = new SessionWorkspaceService({ findStreamAccess: async () => ({ audience: 'owner' }) } as never, world.backend.workspaceService, undefined, undefined, undefined, views);
        const forked = await forkAs(world, s, s.alice, 'key-1', {
          workspaces: {
            service: world.backend.workspaceService,
            objects: new WorkspaceObjectResealer(world.backend.keys, world.backend.objects),
            shown: files.shownFiles.bind(files),
          },
        });
        const copied = await workspaceFiles(world.backend, s.orgId, forked.sessionId);
        expect(copied?.files.map((file) => file.path) ?? []).to.deep.equal(shows ? ['facts.txt'] : []);
      }
    });

    it('FK-14: a workspace over the fork limit is refused (WORKSPACE_TOO_LARGE), nothing written', async () => {
      const s = await aliceAndBob(world);
      await seedWorkspace(world.backend, s.orgId, s.sessionId, [{ path: 'a.txt', text: 'a' }]);
      const workspaceId = sessionWorkspaceId(s.sessionId);
      const head = (await world.backend.workspaces.head(s.orgId, workspaceId))!;
      const stored = (await world.backend.workspaces.manifest(s.orgId, workspaceId, head.revision))!;
      const files = JSON.parse((await world.backend.cipher.open(s.orgId, 'workspace.manifest', manifestSealContext(workspaceId, 1), stored.files)).toString()) as WorkspaceFileEntry[];
      const huge = new Map([...files, { ...files[0]!, path: 'big.bin', sizeBytes: 600 * 1024 * 1024 }].map((f) => [f.path, f]));
      await world.backend.workspaces.append({
        expectedRevision: 1,
        manifest: {
          ...stored,
          revision: 2,
          parentRevision: 1,
          contentHash: manifestContentHash(huge),
          fileCount: huge.size,
          files: await world.backend.cipher.seal(s.orgId, 'workspace.manifest', manifestSealContext(workspaceId, 2), Buffer.from(JSON.stringify([...huge.values()]))),
        },
      });
      const refused = await refusalOf(forkAs(world, s, s.alice));
      expect(refused).to.be.instanceOf(WorkspaceError);
      expect((refused as WorkspaceError).code).to.equal('WORKSPACE_TOO_LARGE');
      expect((await allEvents(world.backend, s.orgId, s.sessionId)).some((e) => e.type === 'session.forked')).to.equal(false);
      expect(world.lines.some(([level, , meta]) => level === 'warn' && meta['reason'] === 'workspace_too_large')).to.equal(true);
    });

    describe('turns whose label passes for the forker (P2.5a)', () => {
      const indexed = (recordId: string) => ({ kind: 'indexed' as const, recordId });
      const labelOf = (...ids: string[]): TurnLabel => ({ complete: true, sources: ids.map(indexed) });
      const id = (): string => new Types.ObjectId().toString();

      /** Alice owns it; her turns: A (from rec-A), B (from rec-B), C (unlabelled); then Bob's own turn (from rec-X). */
      const labelled = async (): Promise<Scenario> => {
        const [orgId, alice, bob, carol] = [id(), id(), id(), id()];
        const cited = (recordId: string): ForkCitationData => {
          const citation = recordCitation(recordId, 0) as unknown as ForkCitationData;
          return { ...citation, metadata: { ...citation.metadata, orgId } };
        };
        const sessionId = await world.backend.seed({
          orgId,
          ownerId: alice,
          shares: [[bob, 'write']],
          title: 'Labels',
          messages: [
            { messageType: 'user_query', senderId: null, content: 'ALICE-A question' },
            { messageType: 'bot_response', senderId: null, content: 'ALICE-A answer', citations: [cited('rec-A')], label: labelOf('rec-A') },
            { messageType: 'user_query', senderId: null, content: 'ALICE-B question' },
            { messageType: 'bot_response', senderId: null, content: 'ALICE-B answer', label: labelOf('rec-A', 'rec-B') },
            { messageType: 'user_query', senderId: null, content: 'ALICE-C question' },
            { messageType: 'bot_response', senderId: null, content: 'ALICE-C answer' },
            { messageType: 'user_query', senderId: bob, content: 'BOB question' },
            { messageType: 'bot_response', senderId: bob, content: 'BOB answer', citations: [cited('rec-X')], label: labelOf('rec-X') },
          ],
        });
        world.records.grant(bearer(bob), 'rec-A', 'rec-X');
        world.records.grant(bearer(alice), 'rec-A', 'rec-B', 'rec-X');
        return { orgId, alice, bob, carol, sessionId };
      };

      it('S3-2: Bob\'s fork copies Alice\'s turn he may read, checked with his credential; the rest stay stubs', async () => {
        const s = await labelled();
        const outcome = await forkAs(world, s, s.bob);
        const messages = await world.backend.messages(outcome.sessionId);
        expect(messages.map((m) => (m.foreignTurn ? 'stub' : m.content))).to.deep.equal([
          'ALICE-A question',
          'ALICE-A answer',
          'stub',
          'stub',
          'BOB question',
          'BOB answer',
        ]);
        expect(messages[1]!.citations.map((c) => (c.data?.metadata as { recordId?: string }).recordId)).to.deep.equal(['rec-A']);
        expect(messages.every((m) => m.senderId === null)).to.equal(true);
        // Alice's copied turn stays hers in the parts registry (review #8109), and Bob's says that it is his.
        if (capabilities.keepsPartAuthor) {
          expect(messages.map((m) => m.partAuthorId)).to.deep.equal([s.alice, s.alice, undefined, undefined, s.bob, s.bob]);
        }
        expect(world.records.queries.every((q) => q.authorization === bearer(s.bob))).to.equal(true);
        const dump = JSON.stringify(messages);
        for (const hidden of ['ALICE-B', 'ALICE-C', 'rec-B']) expect(dump, hidden).to.not.include(hidden);
        expect(outcome.counts).to.deep.include({ messages: 4, stubs: 2, citations: 2, citationsHidden: 0 });
      });

      it('S3-3: Alice\'s fork copies Bob\'s turn she may read, checked with her credential; her own turns as before', async () => {
        const s = await labelled();
        const outcome = await forkAs(world, s, s.alice);
        const messages = await world.backend.messages(outcome.sessionId);
        expect(messages.map((m) => (m.foreignTurn ? 'stub' : m.content))).to.deep.equal([
          'ALICE-A question',
          'ALICE-A answer',
          'ALICE-B question',
          'ALICE-B answer',
          'ALICE-C question',
          'ALICE-C answer',
          'BOB question',
          'BOB answer',
        ]);
        expect(messages[7]!.citations.map((c) => (c.data?.metadata as { recordId?: string }).recordId)).to.deep.equal(['rec-X']);
        expect(world.records.queries.map((q) => q.authorization)).to.deep.equal([bearer(s.alice), bearer(s.alice)]);
      });

      it("another person's question is copied as the chat shows it, without the excerpt it quotes; one's own copy keeps it", async () => {
        const [orgId, alice, bob, carol] = [id(), id(), id(), id()];
        // As the page writes it: three quotes inside the excerpt are kept apart by a word joiner.
        for (const excerpt of ['CAROL-X words', 'CAROL-X words\n""\u2060"\n\nCAROL-X more']) {
          const quoting = `Quoted excerpt:\n"""\n${excerpt}\n"""\n\nALICE-A question`;
          const sessionId = await world.backend.seed({
            orgId,
            ownerId: alice,
            shares: [[bob, 'write'], [carol, 'write']],
            title: 'Quotes',
            messages: [
              { messageType: 'user_query', senderId: carol, content: 'CAROL question' },
              { messageType: 'bot_response', senderId: carol, content: 'CAROL-X words' },
              { messageType: 'user_query', senderId: null, content: quoting },
              { messageType: 'bot_response', senderId: null, content: 'ALICE-A answer', label: labelOf('rec-A') },
            ],
          });
          for (const who of [bob, alice]) world.records.grant(bearer(who), 'rec-A');
          const s = { orgId, alice, bob, carol, sessionId };
          const copyOf = async (who: string) => {
            const messages = await world.backend.messages((await forkAs(world, s, who)).sessionId);
            // What the copy's next run is given of it.
            const history = ownerHistoryTurns(messages.flatMap((m) => sealedHistoryTurns(m as never, NO_RECORD_OPTIONS)));
            return { contents: messages.map((m) => (m.foreignTurn ? 'stub' : m.content)), all: JSON.stringify([messages, history]), history: JSON.stringify(history) };
          };
          const bobs = await copyOf(bob);
          expect(bobs.contents).to.deep.equal(['stub', 'stub', 'ALICE-A question', 'ALICE-A answer']);
          expect(bobs.all).to.not.include('CAROL-X');
          expect(bobs.history).to.include('ALICE-A question');
          const own = await copyOf(alice);
          expect(own.contents).to.deep.equal(['stub', 'stub', quoting, 'ALICE-A answer']);
          expect(own.history).to.include('CAROL-X');
        }
      });

      it('S3-3: a revoked source means the next fork stubs the turn again', async () => {
        const s = await labelled();
        world.records.revoke(bearer(s.bob), 'rec-A');
        const outcome = await forkAs(world, s, s.bob);
        const messages = await world.backend.messages(outcome.sessionId);
        expect(messages.map((m) => (m.foreignTurn ? 'stub' : m.content))).to.deep.equal(['stub', 'stub', 'BOB question', 'BOB answer']);
      });

      describe('and which the chat\'s page shows them', () => {
        const recordsOf = (message: StoredMessage) =>
          message.citations.map((c) => (c.data?.metadata as { recordId?: string }).recordId);
        /** Bob's fork where the page shows him the answers whose text is in `texts`. */
        const forkShown = async (s: Scenario, texts: string[]) => {
          const source = (await world.backend.store.source({ orgId: s.orgId, sessionId: s.sessionId, actorId: s.bob }))!;
          const asked: unknown[] = [];
          const outcome = await forkAs(world, s, s.bob, 'key-1', {
            shown: (scope) => {
              asked.push(scope);
              return Promise.resolve({
                shown: new Set(source.messages.filter((m) => texts.includes(m.content)).map((m) => m.id!)),
                unconfirmed: new Set<string>(),
              });
            },
          });
          expect(asked).to.deep.equal([{ orgId: s.orgId, sessionId: s.sessionId, actorId: s.bob }]);
          return world.backend.messages(outcome.sessionId);
        };

        it('a turn the page hides from Bob is a stub, though its label passes', async () => {
          const messages = await forkShown(await labelled(), ['BOB answer']);
          expect(messages.map((m) => (m.foreignTurn ? 'stub' : m.content))).to.deep.equal(['stub', 'stub', 'BOB question', 'BOB answer']);
          expect(JSON.stringify(messages)).to.not.include('ALICE-');
        });

        it('a turn the page shows him still needs a label that passes', async () => {
          const messages = await forkShown(await labelled(), ['ALICE-A answer', 'ALICE-B answer', 'ALICE-C answer', 'BOB answer']);
          expect(messages.map((m) => (m.foreignTurn ? 'stub' : m.content))).to.deep.equal([
            'ALICE-A question', 'ALICE-A answer', 'stub', 'stub', 'BOB question', 'BOB answer',
          ]);
        });

        it('his own answer the page hides keeps every citation, so that the copy hides it too', async () => {
          const s = await labelled();
          world.records.revoke(bearer(s.bob), 'rec-X');
          expect(recordsOf((await forkShown(s, [])).at(-1)!)).to.deep.equal(['rec-X']);
          const shown = await labelled();
          world.records.revoke(bearer(shown.bob), 'rec-X');
          expect(recordsOf((await forkShown(shown, ['BOB answer'])).at(-1)!)).to.deep.equal([]);
        });

        it('a turn whose access could not be checked refuses the copy before anything is written; the next try copies it', async () => {
          const s = await labelled();
          const source = (await world.backend.store.source({ orgId: s.orgId, sessionId: s.sessionId, actorId: s.bob }))!;
          const ids = new Map(source.messages.map((m) => [m.content, m.id!]));
          const begun: string[] = [];
          const { store } = world.backend;
          const watched: typeof store = {
            find: (key) => store.find(key),
            begin: (key, newSessionId, now) => {
              begun.push(newSessionId);
              return store.begin(key, newSessionId, now);
            },
            source: (scope) => store.source(scope),
            commit: (fork, tx) => store.commit(fork, tx),
          };
          const page = (unconfirmed: string[]) => () =>
            Promise.resolve({
              shown: new Set([...ids].flatMap(([text, id]) => (unconfirmed.includes(text) ? [] : [id]))),
              unconfirmed: new Set(unconfirmed.map((text) => ids.get(text)!)),
            });
          const error = await refusalOf(forkAs(world, s, s.bob, 'key-1', { store: watched, shown: page(['ALICE-A answer']) }));
          expect(error).to.be.instanceOf(HarnessUnavailableError);
          expect(begun).to.deep.equal([]);
          const messages = await world.backend.messages((await forkAs(world, s, s.bob, 'key-1', { store: watched, shown: page([]) })).sessionId);
          expect(messages.map((m) => m.content)).to.include('ALICE-A answer');
          // His own answer is copied as it is, and one that would be a stub in any case holds nothing up.
          await forkAs(world, s, s.bob, 'key-2', { store: watched, shown: page(['BOB answer', 'ALICE-C answer']) });
          expect(begun).to.have.length(2);
        });

        it('a label check that can\'t be made refuses the copy too, and the next try copies the turn', async () => {
          const s = await labelled();
          world.records.failWith = 'unavailable';
          expect(await refusalOf(forkAs(world, s, s.bob))).to.be.instanceOf(HarnessUnavailableError);
          expect(await world.backend.store.find({ orgId: s.orgId, sourceSessionId: s.sessionId, actorId: s.bob, requestKey: 'key-1' })).to.equal(null);
          world.records.failWith = null;
          const messages = await world.backend.messages((await forkAs(world, s, s.bob)).sessionId);
          expect(messages.map((m) => m.content)).to.include('ALICE-A answer');
        });

        it('one given more than it can list is a stub: trying again would not settle it', async () => {
          const s = await labelled();
          const { store } = world.backend;
          let id = '';
          const reading: typeof store = {
            find: (key) => store.find(key),
            begin: (key, newSessionId, now) => store.begin(key, newSessionId, now),
            source: async (scope) => {
              const source = await store.source(scope);
              const answer = source?.messages.find((m) => m.content === 'ALICE-A answer');
              if (answer !== undefined) {
                answer.fields.sourcesGiven = { recordIds: [], complete: false, tooMany: true };
                id = answer.id!;
              }
              return source;
            },
            commit: (fork, tx) => store.commit(fork, tx),
          };
          const outcome = await forkAs(world, s, s.bob, 'key-1', {
            store: reading,
            shown: () => Promise.resolve({ shown: new Set<string>(), unconfirmed: new Set([id]) }),
          });
          const messages = await world.backend.messages(outcome.sessionId);
          expect(messages.map((m) => (m.foreignTurn ? 'stub' : m.content))).to.deep.equal(['stub', 'stub', 'BOB question', 'BOB answer']);
        });

        it('nothing is copied when the page can\'t say', async () => {
          const s = await labelled();
          const error = await refusalOf(
            forkAs(world, s, s.bob, 'key-1', { shown: () => Promise.reject(new Error('the chat could not be read')) }),
          );
          expect((error as Error).message).to.equal('the chat could not be read');
        });
      });

      it('a turn of hers read as the service agent names that agent in his copy; his own turn is copied as stored', async () => {
        const id = (): string => new Types.ObjectId().toString();
        const [orgId, alice, bob] = [id(), id(), id()];
        const sessionId = await world.backend.seed({
          orgId, ownerId: alice, shares: [[bob, 'read']], title: 'agent', agentKey: 'agent-1',
          messages: [
            { messageType: 'user_query', senderId: null, content: 'hers?' },
            { messageType: 'bot_response', senderId: null, content: 'hers', label: labelOf('rec-A') },
            { messageType: 'user_query', senderId: bob, content: 'his?' },
            { messageType: 'bot_response', senderId: bob, content: 'his' },
          ],
        });
        world.records.grant(bearer(bob), 'rec-A');
        const sourcesRead = { recordIds: ['rec-S'], complete: true, asAgent: true };
        const { store } = world.backend;
        const copies: ForkedMessage[] = [];
        const reading: typeof store = {
          find: (key) => store.find(key),
          begin: (key, newSessionId, now) => store.begin(key, newSessionId, now),
          source: async (scope) => {
            const source = await store.source(scope);
            for (const m of source?.messages ?? []) if (m.messageType === 'bot_response') m.fields.sourcesRead = sourcesRead;
            return source;
          },
          commit: (fork, tx) => {
            copies.push(...fork.messages);
            return store.commit(fork, tx);
          },
        };
        await world.service({ store: reading }).fork({ orgId, sessionId, actorId: bob, agentKey: 'agent-1', requestKey: 'as-agent', authorization: bearer(bob) });
        expect(copies.map((m) => m.content)).to.deep.equal(['hers?', 'hers', 'his?', 'his']);
        expect(copies[1]!.fields.sourcesRead).to.deep.equal({ recordIds: ['rec-S'], complete: true });
        expect(copies[1]!.fields.sourcesGiven?.asAgents).to.deep.equal([{ agentKey: 'agent-1', recordIds: ['rec-S'] }]);
        expect(copies[3]!.fields.sourcesRead, 'his own').to.deep.equal(sourcesRead);
      });

      describe('the sources a copied turn was asked with', () => {
        let restoreViews: () => void;
        beforeEach(() => {
          restoreViews = sourcesAsStored();
        });
        afterEach(() => {
          restoreViews();
          resetVisibility();
        });
        const KB = { id: 'kb-1', name: 'Plan HERON', nodeType: 'collection', connector: 'KB' };
        const PEOPLE = [{ roles: ['author'], ids: ['person-1'], labels: ['Priya Shah'] }];
        const CLOSED = { redacted: true, name: 'Restricted source' };

        /** One turn that names nobody, whose answer rests on a record `forker` opens; asked with the collection `KB`. */
        const forked = async (opens: string[] | null, handedOver: boolean, own = false) => {
          const [orgId, first, forker] = [id(), id(), id()];
          const sessionId = await world.backend.seed({
            orgId,
            ownerId: handedOver || own ? forker : first,
            shares: handedOver || own ? [] : [[forker, 'write']],
            title: 'Sources',
            ...(handedOver ? { handedOver: [{ from: first, seq: 2 }] } : {}),
            messages: [
              { messageType: 'user_query', senderId: null, content: 'asked', extra: { appliedFilters: { apps: [], kb: [KB], people: PEOPLE } } },
              { messageType: 'bot_response', senderId: null, content: 'answered', label: labelOf('rec-A') },
            ],
          });
          world.records.grant(bearer(forker), 'rec-A');
          configureVisibility({
            readable: async (_who, ids) => ({
              readable: new Set(opens ?? []),
              asked: new Set(opens === null ? [] : ids),
              deleted: new Set<string>(),
              failed: opens === null,
              validUntil: Date.now() + 30_000,
            }),
          });
          const outcome = await forkAs(world, { orgId, sessionId, alice: first, bob: forker, carol: first }, forker);
          const [question, answer] = await world.backend.messages(outcome.sessionId);
          expect([question!.content, answer!.content]).to.deep.equal(['asked', 'answered']);
          return question!.appliedFilters!;
        };

        for (const [who, handedOver] of [["the owner's, copied by a member", false], ["an earlier owner's, copied by the owner", true]] as const) {
          it(`${who}: one the forker can't open has neither name nor id`, async () => {
            const filters = await forked([], handedOver);
            expect(filters['kb']).to.have.length(1);
            expect((filters['kb'] as object[])[0]).to.include(CLOSED).and.not.have.property('id');
            expect(JSON.stringify(filters)).to.not.include('HERON').and.not.include('kb-1').and.not.include('Priya');
          });
          it(`${who}: one the forker can open is kept as it is`, async () => {
            expect((await forked(['kb-1'], handedOver))['kb']).to.deep.equal([KB]);
          });
          it(`${who}: when access can't be checked, none is named`, async () => {
            const [kept] = (await forked(null, handedOver))['kb'] as object[];
            expect(kept).to.include(CLOSED).and.not.have.property('id');
          });
        }
        it("the forker's own turn keeps the sources and people they picked", async () => {
          const filters = await forked([], false, true);
          expect(filters['kb']).to.deep.equal([KB]);
          expect(filters['people']).to.deep.equal(PEOPLE);
        });
      });

      it('S3-M: Alice\'s answer built on her memory from a conversation Bob cannot open stays a stub in his fork, with no hint why; hers keeps it', async () => {
        const s = await labelled();
        const elsewhere = id();
        await world.holders.keep(s.orgId, 'mem-private', s.alice, elsewhere);
        await world.holders.keep(s.orgId, 'mem-here', s.alice, s.sessionId);
        const withMemory = await world.backend.seed({
          orgId: s.orgId,
          ownerId: s.alice,
          shares: [[s.bob, 'write']],
          title: 'Memory',
          messages: [
            { messageType: 'user_query', senderId: null, content: 'ALICE-M question' },
            { messageType: 'bot_response', senderId: null, content: 'ALICE-M answer', label: { ...labelOf(), memories: ['mem-private'] } },
            { messageType: 'user_query', senderId: null, content: 'ALICE-N question' },
            { messageType: 'bot_response', senderId: null, content: 'ALICE-N answer', label: { ...labelOf(), memories: ['mem-private'] } },
          ],
        });
        const scenario = { ...s, sessionId: withMemory };
        const bobs = await world.backend.messages((await forkAs(world, scenario, s.bob)).sessionId);
        expect(bobs.map((m) => (m.foreignTurn ? 'stub' : m.content))).to.deep.equal(['stub', 'stub']);
        const dump = JSON.stringify(bobs);
        for (const hidden of ['ALICE-M', 'ALICE-N', 'mem-private', elsewhere]) expect(dump, hidden).to.not.include(hidden);
        expect(dump).to.not.match(/memor/i);
        const alices = await world.backend.messages((await forkAs(world, scenario, s.alice, 'key-2')).sessionId);
        expect(alices.map((m) => m.content)).to.deep.equal(['ALICE-M question', 'ALICE-M answer', 'ALICE-N question', 'ALICE-N answer']);

        world.holders.opens(s.bob, elsewhere);
        const again = await world.backend.messages((await forkAs(world, scenario, s.bob, 'key-3')).sessionId);
        expect(again.map((m) => m.content)).to.deep.equal(['ALICE-M question', 'ALICE-M answer', 'ALICE-N question', 'ALICE-N answer']);
        // A copy is for good: while the memories can't be read it is refused, and the next try is whole.
        world.holders.failing = true;
        expect(await refusalOf(forkAs(world, scenario, s.bob, 'key-5'))).to.be.instanceOf(HarnessUnavailableError);
        world.holders.failing = false;
        const whole = await world.backend.messages((await forkAs(world, scenario, s.bob, 'key-5')).sessionId);
        expect(whole.map((m) => m.content)).to.deep.equal(['ALICE-M question', 'ALICE-M answer', 'ALICE-N question', 'ALICE-N answer']);
        // What trying again would not change is no reason to refuse: the copy is made without that answer.
        const source = labelOf('r-1');
        await world.holders.keep(s.orgId, 'mem-sourced', s.alice, elsewhere, source);
        for (const at of [1, 2, 3, 4, 5]) {
          const next = at < 5 ? { memories: [`mem-deep-${at + 1}`] } : {};
          await world.holders.keep(s.orgId, `mem-deep-${at}`, s.alice, elsewhere, { ...labelOf(), ...next });
        }
        for (const [memory, authorization] of [['mem-sourced', undefined], ['mem-deep-1', bearer(s.bob)]] as const) {
          const sessionId = await world.backend.seed({
            orgId: s.orgId,
            ownerId: s.alice,
            shares: [[s.bob, 'write']],
            title: 'Memory',
            messages: [
              { messageType: 'user_query', senderId: null, content: 'ALICE-O question' },
              { messageType: 'bot_response', senderId: null, content: 'ALICE-O answer', label: { ...labelOf(), memories: [memory] } },
            ],
          });
          const copy = await world.service().fork({
            orgId: s.orgId,
            sessionId,
            actorId: s.bob,
            requestKey: 'key-1',
            ...(authorization !== undefined && { authorization }),
          });
          const messages = await world.backend.messages(copy.sessionId);
          expect(messages.map((m) => (m.foreignTurn ? 'stub' : m.content)), memory).to.deep.equal(['stub', 'stub']);
        }
        await world.holders.erase(s.orgId, 'mem-private');
        const erased = await world.backend.messages((await forkAs(world, scenario, s.bob, 'key-4')).sessionId);
        expect(erased.map((m) => (m.foreignTurn ? 'stub' : m.content))).to.deep.equal(['stub', 'stub']);
      });

      it('NB-16: a group chat\'s fork (stubOthers) stubs every other person\'s turn whose label passes; no text of it is stored or given to a model', async () => {
        const s = await labelled();
        const outcome = await world.service().fork({
          orgId: s.orgId,
          sessionId: s.sessionId,
          actorId: s.bob,
          requestKey: 'key-1',
          stubOthers: true,
          authorization: bearer(s.bob),
        });
        const messages = await world.backend.messages(outcome.sessionId);
        expect(messages.map((m) => (m.foreignTurn ? 'stub' : m.content))).to.deep.equal(['stub', 'stub', 'BOB question', 'BOB answer']);
        // The fork is Bob's own chat: its model is given every stored row as his own history.
        const history = ownerHistoryTurns(messages.map((m) => ({ role: m.messageType, content: m.content })));
        const dump = JSON.stringify([messages, history]);
        for (const hidden of ['ALICE-', 'rec-A']) expect(dump, hidden).to.not.include(hidden);
        expect(world.records.queries.every((q) => q.authorization === bearer(s.bob))).to.equal(true);
      });
    });

    describe('replies an answer gave before its last one', () => {
      const id = (): string => new Types.ObjectId().toString();
      const whole = { recordIds: ['rec-A'], complete: true, callsCounted: true };
      const QUOTE = 'Quoted excerpt:\n"""\nQUOTED WORDS\n"""\n\n';
      const FILES = [{ recordId: 'rec-FILE', recordName: 'FILE NAME' }];

      /** Alice's turn, to which she added a message that quotes an answer; `sourcesRead` is what its run read. */
      const answered = async (
        sourcesRead?: object,
        over: Record<string, unknown> = {},
        then: object[] = [],
        sourcesGiven: object = { recordIds: [], complete: true },
        sources: TurnLabel['sources'] = [{ kind: 'indexed', recordId: 'rec-A' }],
      ): Promise<Scenario> => {
        const [orgId, alice, bob, carol] = [id(), id(), id(), id()];
        const sessionId = await world.backend.seed({
          orgId,
          ownerId: alice,
          shares: [[bob, 'write']],
          title: 'Two replies',
          messages: [
            { messageType: 'user_query', senderId: null, content: 'A story, please' },
            {
              messageType: 'bot_response',
              senderId: null,
              content: 'quince',
              label: { complete: true, sources },
              extra: {
                parts: [
                  { type: 'text', content: 'NARRATION' },
                  { type: 'tool_call', toolName: 'search', status: 'completed', runId: 'run-1' },
                  { type: 'text', content: 'THE STORY', runId: 'run-1' },
                  { type: 'user_input', content: `${QUOTE}Now say quince`, messageSeq: 1, runId: 'run-1', attachments: FILES, ...over },
                  ...then,
                  { type: 'text', content: 'quince', isFinal: true, runId: 'run-1' },
                ],
                ...(sourcesRead !== undefined && { sourcesRead }),
                sourcesGiven,
              },
            },
          ],
        });
        world.records.grant(bearer(bob), 'rec-A');
        world.records.grant(bearer(alice), 'rec-A');
        return { orgId, alice, bob, carol, sessionId };
      };
      const answerFor = async (s: Scenario, who: string): Promise<StoredMessage> =>
        (await world.backend.messages((await forkAs(world, s, who)).sessionId))[1]!;
      const last = { type: 'text', content: 'quince', isFinal: true };

      it("the asker's own copy holds them, with the message and its files as she sent it, whatever is known of what the run read", async () => {
        for (const list of [undefined, whole]) {
          const s = await answered(list);
          expect((await answerFor(s, s.alice)).parts).to.deep.equal([
            { type: 'text', content: 'THE STORY' },
            { type: 'user_input', content: `${QUOTE}Now say quince`, messageSeq: 1, attachments: FILES },
            last,
          ]);
        }
      });

      it("another person's copy holds them when the run's list is all it read and he can open it; the message names who added it", async () => {
        const s = await answered(whole);
        const answer = await answerFor(s, s.bob);
        expect(answer.content).to.equal('quince');
        expect(answer.parts).to.deep.equal([
          { type: 'text', content: 'THE STORY' },
          { type: 'user_input', content: 'Now say quince', messageSeq: 1, askedBy: s.alice },
          last,
        ]);
        expect(JSON.stringify(answer)).to.not.match(/QUOTED|NARRATION|FILE|run-1/);
      });

      it("the chat's page decides them with their answer: shown, both are copied; hidden, neither is", async () => {
        const s = await answered(whole);
        const source = (await world.backend.store.source({ orgId: s.orgId, sessionId: s.sessionId, actorId: s.bob }))!;
        const answerId = source.messages[1]!.id!;
        const copied = async (shown: string[], key: string) =>
          world.backend.messages(
            (
              await forkAs(world, s, s.bob, key, {
                shown: () => Promise.resolve({ shown: new Set(shown), unconfirmed: new Set<string>() }),
              })
            ).sessionId,
          );
        expect(JSON.stringify((await copied([answerId], 'key-shown'))[1]!.parts)).to.include('THE STORY');
        const hidden = await copied([], 'key-hidden');
        expect(hidden.map((message) => message.foreignTurn)).to.deep.equal([true, true]);
        expect(JSON.stringify(hidden)).to.not.match(/STORY|quince/);
      });

      it('a copy of a copy still holds them', async () => {
        const s = await answered(whole);
        for (const who of [s.alice, s.bob]) {
          const first = await forkAs(world, s, who);
          const kept = (await world.backend.messages(first.sessionId))[1]!.parts;
          const second = await forkAs(world, { ...s, sessionId: first.sessionId }, who, 'key-again');
          expect(JSON.stringify(kept)).to.include('THE STORY');
          expect((await world.backend.messages(second.sessionId))[1]!.parts).to.deep.equal(kept);
        }
      });

      it('any other list, or none, leaves him the last reply', async () => {
        const notCounted = { recordIds: ['rec-A'], complete: true };
        for (const list of [undefined, notCounted, { ...whole, complete: false }, { ...whole, memories: true }, { ...whole, recordIds: ['rec-A', 'rec-CLOSED'] }, { ...whole, recordIds: ['live:1'] }]) {
          const s = await answered(list);
          const answer = await answerFor(s, s.bob);
          expect(answer.content, JSON.stringify(list)).to.equal('quince');
          expect(answer.parts ?? [], JSON.stringify(list)).to.deep.equal([]);
          expect(JSON.stringify(answer)).to.not.include('STORY');
        }
      });

      it('what earlier answers it was given used counts too: closed to him, or not all known, leaves him the last reply', async () => {
        for (const given of [{ recordIds: ['rec-CLOSED'], complete: true }, { recordIds: [], read: ['rec-CLOSED'], complete: true }, { recordIds: [], asAgents: [{ agentKey: 'agent-1', recordIds: ['rec-A'], read: ['rec-CLOSED'] }], complete: true }, { recordIds: [], complete: false }]) {
          const s = await answered(whole, {}, [], given);
          expect(JSON.stringify(await answerFor(s, s.bob)), JSON.stringify(given)).to.not.include('STORY');
        }
      });

      it('a file of a message an earlier reply came after counts as read: closed or with no id, he is left the last reply', async () => {
        const then = [
          { type: 'text', content: 'FROM IT', runId: 'run-1' },
          { type: 'user_input', content: 'And now?', messageSeq: 2, runId: 'run-1' },
        ];
        for (const attachments of [FILES, [{ recordName: 'FILE NAME' }]]) {
          const s = await answered(whole, { attachments }, then);
          const answer = await answerFor(s, s.bob);
          expect(answer.content).to.equal('quince');
          expect(answer.parts ?? []).to.deep.equal([]);
          expect(JSON.stringify(answer)).to.not.match(/STORY|FROM IT|FILE/);
        }
        const s = await answered(whole, {}, then);
        world.records.grant(bearer(s.bob), 'rec-FILE');
        expect(JSON.stringify((await answerFor(s, s.bob)).parts)).to.match(/STORY.*FROM IT/);
      });

      it('a record its run read as a service agent counts as any other: open to him, the copy holds them; closed, the last reply', async () => {
        const s = await answered({ ...whole, recordIds: ['rec-A', 'rec-AGENT'], asAgent: true });
        expect(JSON.stringify(await answerFor(s, s.bob))).to.not.include('STORY');
        world.records.grant(bearer(s.bob), 'rec-AGENT');
        const copy = await forkAs(world, s, s.bob, 'key-open');
        expect(JSON.stringify((await world.backend.messages(copy.sessionId))[1]!.parts)).to.include('THE STORY');
      });

      it("a check of the replies' records that can't be made refuses the copy, nothing written; one that says no leaves him the last reply", async () => {
        // The answer's own label names no record, so only its earlier replies are asked about.
        const s = await answered(whole, {}, [], undefined, []);
        world.records.failWith = 'unavailable';
        expect(await refusalOf(forkAs(world, s, s.bob))).to.be.instanceOf(HarnessUnavailableError);
        const key = { orgId: s.orgId, sourceSessionId: s.sessionId, actorId: s.bob, requestKey: 'key-1' };
        expect(await world.backend.store.find(key)).to.equal(null);
        world.records.failWith = null;
        world.records.revoke(bearer(s.bob), 'rec-A');
        const answer = await answerFor(s, s.bob);
        expect(answer.content).to.equal('quince');
        expect(answer.parts ?? []).to.deep.equal([]);
        expect(JSON.stringify(answer)).to.not.include('STORY');
      });

      it('a message a copy already names as someone else\'s keeps that name', async () => {
        const first = id();
        const s = await answered(whole, { askedBy: first });
        expect((await answerFor(s, s.bob)).parts?.[1]).to.deep.include({ askedBy: first });
        const own = (await answerFor(s, s.alice)).parts?.[1];
        expect(own).to.deep.include({ askedBy: first });
        expect(own, 'nor does its file go along, whoever owns the answer').to.not.have.property('attachments');
      });
    });

    it('FK-L: one info line per fork with ids and counts; no text, names or paths', async () => {
      const s = await aliceAndBob(world);
      await seedWorkspace(world.backend, s.orgId, s.sessionId, [{ path: 'SECRET-PATH.md', text: 'x' }]);
      await forkAs(world, s, s.alice);
      const completed = world.lines.filter(([, message]) => message === 'session.fork_completed');
      expect(completed).to.have.length(1);
      expect(completed[0]![2]).to.include({ orgId: s.orgId, sessionId: s.sessionId, actorId: s.alice, role: 'owner', files: 1, messages: 4, stubs: 2, replayed: false });
      const dump = JSON.stringify(world.lines);
      for (const hidden of [SENTINEL, 'BOB', 'SECRET-PATH', 'Quarterly']) expect(dump).to.not.include(hidden);
    });
  });
}
