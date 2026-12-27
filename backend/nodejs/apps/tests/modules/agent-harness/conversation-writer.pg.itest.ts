/**
 * The durable path's conversation stores on PostgreSQL (WP-114): the chat-session authority, the conversation writer
 * and the history source, through main's conversation repository, in the caller's unit of work (Alembic head,
 * row-level security, PgBouncer in transaction mode).
 *
 * PERFE2 on PostgreSQL: the lean writer stores what the legacy chat path stores (the session, its messages, their
 * citations and the history ledger) when the legacy path runs through the same repository. Then the invariants the
 * admission and commit path rely on: a bind refuses whoever holds no such place, the session row is locked so
 * concurrent writers of one session serialise and the ledger stays exact, an aborted unit leaves nothing, and another
 * organisation sees nothing.
 *
 *   PG_TEST_BINS=… PG_TEST_PGBOUNCER=… PG_TEST_MIGRATE_PYTHON=… mocha … tests/modules/agent-harness/conversation-writer.pg.itest.ts
 */
import 'reflect-metadata';
import { expect } from 'chai';
import mongoose from 'mongoose';
import { scheduledConversationOrigin } from '../../../src/modules/agent-harness/transport/scheduled-turn-mark';
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import {
  getConversationRepository,
  setConversationRepository,
  type ConversationRepository,
} from '../../../src/libs/repositories/conversation';
import { PgHarnessChatSessionRepository } from '../../../src/libs/repositories/agent-harness/chat-session-repository/pg';
import { PgHarnessConversationWriter } from '../../../src/libs/repositories/agent-harness/conversation-writer/pg';
import { PgHarnessHistorySource } from '../../../src/libs/repositories/agent-harness/history-source/pg';
import { runFailureFields } from '../../../src/libs/repositories/agent-harness/conversation-writer/mongo';
import { setHostAnswerFields } from '../../../src/modules/agent-harness/application/host-answer-fields';
import {
  appendMessages,
  buildUserQueryMessage,
  markConversationFailed,
  saveCompleteConversation,
  saveCompletedTurn,
} from '../../../src/modules/enterprise_search/utils/utils';
import { sealedHistoryTurns } from '../../../src/modules/enterprise_search/utils/utils';
import {
  EMPTY_LEDGER,
  extendLedger,
  HistoryLedger,
} from '../../../src/modules/agent-harness/domain/session-import';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import {
  RunTranscript,
  UserTurn,
} from '../../../src/modules/agent-harness/ports/conversation-writer';
import type {
  IAIModel,
  IAIResponse,
  IMessage,
  IMessagePart,
} from '../../../src/modules/enterprise_search/types/conversation.interfaces';
import type { NewMessage } from '../../../src/libs/repositories/conversation';
import type { Tx } from '../../../src/libs/repositories/uow';
import {
  PgStack,
  hexOrg,
  inOrg,
  pgBins,
  pgSuite,
  scopedStore,
  startHarnessPg,
  transactAs,
} from './support/harness-pg';
import { NO_RECORD_OPTIONS } from '../../../src/libs/utils/card-options-access';

const MODEL = {
  modelKey: 'm-1',
  modelName: 'gpt-x',
  modelProvider: 'openai',
  chatMode: 'quick',
};

const repo = (): ConversationRepository => getConversationRepository();

/** The legacy chat path's writes, through the conversation repository, with the ledger kept as the harness keeps it. */
class LegacyWriter {
  constructor(private readonly orgId: string) {}

  private async accounted<T>(
    sessionId: string,
    tx: Tx,
    write: () => Promise<T>,
  ): Promise<T> {
    const before = await repo().findHarnessSession(
      sessionId,
      this.orgId,
      { forUpdate: true },
      tx,
    );
    const result = await write();
    const ledger = before?.harnessLedger;
    if (!before || !ledger) return result;
    const lastSeq =
      (await repo().findHarnessSession(sessionId, this.orgId, {}, tx))
        ?.nextSeq ?? 0;
    if (lastSeq === ledger.seq) return result;
    let next: HistoryLedger;
    if (ledger.diverged === true || before.nextSeq !== ledger.seq) {
      next = { ...ledger, diverged: true };
    } else {
      const written = (
        await repo().listMessages(
          sessionId,
          { orgId: this.orgId, afterSeq: ledger.seq },
          tx,
        )
      ).map((row) => row.dto as unknown as IMessage & { seq: number });
      next = extendLedger(
        ledger,
        written.map((message) => ({
          seq: message.seq,
          turns: JSON.parse(JSON.stringify(sealedHistoryTurns(message, NO_RECORD_OPTIONS))) as Array<
            Record<string, unknown>
          >,
          provenance: null,
        })),
        lastSeq,
      );
    }
    await repo().setHarnessFields(
      sessionId,
      this.orgId,
      { harnessLedger: next },
      tx,
    );
    return result;
  }

  async appendUserTurn(
    sessionId: string,
    turn: UserTurn,
    tx: Tx,
  ): Promise<void> {
    const message = {
      ...buildUserQueryMessage(
        turn.query,
        undefined,
        turn.chatMode,
        turn.attachments as never,
      ),
      ...(turn.senderId !== undefined ? { senderId: turn.senderId } : {}),
    };
    await this.accounted(sessionId, tx, () =>
      appendMessages(sessionId, this.orgId, [message as NewMessage], tx),
    );
  }

  async saveRunTranscript(
    run: HarnessRun,
    transcript: RunTranscript,
    tx: Tx,
  ): Promise<boolean> {
    return this.accounted(run.sessionId, tx, async () => {
      const conversation = (await repo().findHarnessSession(
        run.sessionId,
        run.orgId,
        {},
        tx,
      ))!.session;
      if (transcript.kind === 'failure') {
        await markConversationFailed(
          conversation,
          transcript.message,
          tx,
          transcript.code,
          undefined,
          undefined,
          transcript.parts as IMessagePart[] | undefined,
          runFailureFields(run.runId, transcript),
          { requestedBy: run.actorId } as never,
        );
        return true;
      }
      const questions = transcript.questions.map(
        (question) =>
          ({
            messageType: 'tool_call',
            content: '',
            tools: [
              { toolName: 'ask_user_question', toolResult: question.toolData },
            ],
            createdAt: new Date(),
            updatedAt: new Date(),
            ...(run.sessionRole === 'collaborator'
              ? { senderId: run.actorId }
              : { requestedBy: run.actorId }),
          }) as unknown as NewMessage,
      );
      if (questions.length > 0)
        await appendMessages(run.sessionId, run.orgId, questions, tx);
      await saveCompletedTurn(
        conversation,
        transcript.completion as unknown as IAIResponse,
        run.orgId,
        {
          session: tx,
          modelInfo: run.input?.model as IAIModel | undefined,
          assignModelInfo: true,
          // The legacy stream stamps the turn's card on its answer too.
          card: transcript.questions[transcript.questions.length - 1]?.toolData,
        },
      );
      // LC2FIX: the answer this transaction wrote, an error answer included, names its run, sender and label.
      const [newest] = (
        await repo().listMessages(
          run.sessionId,
          { orgId: run.orgId, order: 'desc', limit: 1, withLabels: true },
          tx,
        )
      ).map((row) => row.dto);
      await repo().replaceMessage(
        newest!._id,
        run.orgId,
        {
          ...(newest as unknown as NewMessage),
          runId: run.runId,
          ...(run.sessionRole === 'collaborator'
            ? { senderId: run.actorId }
            : {}),
          ...(transcript.label !== undefined
            ? { label: transcript.label }
            : {}),
        } as NewMessage,
        tx,
      );
      return true;
    });
  }
}

const UNAVAILABLE = {
  kind: 'mcp',
  instanceId: 'jira-1',
  displayName: 'Jira',
  problem: 'not_authenticated',
  sharedCredential: false,
  userCanConnect: true,
};

const answer = (
  text: string,
  extra: Record<string, unknown> = {},
): RunTranscript => ({
  kind: 'answer',
  completion: {
    answer: text,
    citations: [
      {
        content: `source of ${text}`,
        chunkIndex: 2,
        citationType: 'vectordb|document',
        metadata: {
          recordId: 'r-1',
          origin: 'UPLOAD',
          recordName: 'Handbook',
          mimeType: 'application/pdf',
        },
      },
    ],
    confidence: 'High',
    followUpQuestions: [
      { question: 'And then?', confidence: 'High', reasoning: 'more' },
    ],
    parts: [{ type: 'text', content: text }],
    referenceData: [
      { name: 'PROJ-1', id: '1', app: 'jira', metadata: { key: 'PROJ-1' } },
    ],
    unavailableTools: [UNAVAILABLE],
    ...extra,
  },
  questions: [],
  label: {
    complete: true,
    sources: [{ kind: 'attachment', recordId: 'r-9' }],
  } as never,
});

const HEX = /^[0-9a-f]{24}$/;
const VOLATILE = [
  '_id',
  'lastActivityAt',
  'timestamp',
  'createdAt',
  'updatedAt',
  'version',
  '__v',
];

/** What a stored row says less what two writes of it never share (ids, clocks). */
const comparable = (value: unknown): unknown => {
  if (typeof value === 'string' && HEX.test(value)) return 'id';
  if (value instanceof Date) return 'date';
  if (Array.isArray(value)) return value.map(comparable);
  if (value !== null && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value)
        .filter(([key]) => !VOLATILE.includes(key))
        .map(([key, inner]) => [key, comparable(inner)]),
    );
  }
  return value;
};

for (const bin of pgBins()) {
  pgSuite(
    `agent harness conversation writer on PostgreSQL (${bin}) behind PgBouncer`,
    function () {
      this.timeout(120_000);
      let stack: PgStack;
      before(async () => {
        stack = await startHarnessPg(bin, 'harness_conversations');
        setConversationRepository(new PgConversationRepository());
      });
      after(async () => {
        setConversationRepository();
        await stack?.stop();
      });

      const sessions = scopedStore(new PgHarnessChatSessionRepository());
      const lean = new PgHarnessConversationWriter();
      const leanReads = scopedStore(new PgHarnessConversationWriter());
      const history = new PgHarnessHistorySource();
      const conversations = scopedStore(new PgConversationRepository(), {
        findHarnessSession: 1,
      });

      let runs = 0;
      const runOf = (
        org: string,
        sessionId: string,
        actorId: string,
        collaborator = false,
      ): HarnessRun =>
        ({
          runId: `run-${(runs += 1)}`,
          orgId: org,
          sessionId,
          actorId,
          ...(collaborator ? { sessionRole: 'collaborator' } : {}),
          input: { model: MODEL },
        }) as unknown as HarnessRun;

      const newSession = async (
        org: string,
        owner: string,
        agentKey?: string,
      ): Promise<string> => {
        const sessionId = hexOrg();
        await transactAs(
          (tx) =>
            sessions.createDurableSession(
              {
                orgId: org,
                actorId: owner,
                sessionId,
                title: 'A question',
                model: MODEL as never,
                now: 1,
                ...(agentKey ? { agentKey } : {}),
              },
              tx,
            ),
          org,
        );
        return sessionId;
      };

      const storedState = async (org: string, sessionId: string) => {
        const row = await conversations.findHarnessSession(sessionId, org);
        const messages = (
          await conversations.listMessages(sessionId, {
            orgId: org,
            withLabels: true,
          })
        ).map((r) => r.dto);
        const citationIds = messages.flatMap((m) =>
          (m.citations ?? []).map((c) => String(c.citationId)),
        );
        const citations = (
          await transactAs(() => repo().getCitations(citationIds, org), org)
        ).sort((a, b) => a.content.localeCompare(b.content));
        // The history a model is sent seals each row with its id and version, so two writes of one conversation never
        // share a ledger digest: each must be the one its own stored rows give.
        const ledger = row?.harnessLedger;
        expect(ledger, 'the session keeps its ledger').to.not.equal(undefined);
        expect(ledger, 'the ledger accounts for the stored rows').to.deep.equal(
          extendLedger(
            { ...EMPTY_LEDGER },
            messages.map((m) => ({
              seq: m.seq,
              turns: JSON.parse(
                JSON.stringify(sealedHistoryTurns(m as unknown as IMessage, NO_RECORD_OPTIONS)),
              ) as Array<Record<string, unknown>>,
            })),
            ledger!.seq,
          ),
        );
        // Every row carries a change stamp taken from its session's counter, in write order and never past it (a stamp past
        // the counter would be handed out again). The two paths take different numbers of stamps, so the values are not
        // compared between them, nor the counters they end at.
        const sessionRev = (await transactAs(() => repo().findById(sessionId), org))!.rev as number;
        const stamps = messages.map((m) => m.changeRev as number);
        expect(stamps.every((r) => Number.isInteger(r) && r > 0 && r <= sessionRev), `stamps ${String(stamps)} within rev ${sessionRev}`).to.equal(true);
        expect([...stamps].sort((a, b) => a - b), 'stamps follow the write order').to.deep.equal(stamps);
        const session: Record<string, unknown> = { ...row?.session };
        delete session.rev;
        return comparable({
          row: { ...row, session, harnessLedger: { ...ledger, digest: 'digest' } },
          messages: messages.map((m) => {
            const copy: Record<string, unknown> = { ...m };
            delete copy.changeRev;
            return copy;
          }),
          citations,
        });
      };

      /** Each step in a unit of its own, as admission and the ending commit run them. */
      const conversation = async (
        org: string,
        owner: string,
        collaborator: string,
        write: {
          turn: (sessionId: string, turn: UserTurn, tx: Tx) => Promise<unknown>;
          transcript: (
            run: HarnessRun,
            transcript: RunTranscript,
            tx: Tx,
          ) => Promise<boolean>;
        },
      ): Promise<string> => {
        const sessionId = await newSession(org, owner);
        runs = 0;
        const step = (work: (tx: Tx) => Promise<unknown>) =>
          transactAs(work, org);
        await step((tx) =>
          write.turn(
            sessionId,
            { query: 'What is PTO?', chatMode: 'quick', attachments: [] },
            tx,
          ),
        );
        await step((tx) =>
          write.transcript(
            runOf(org, sessionId, owner),
            answer('Twenty days.'),
            tx,
          ),
        );
        await step((tx) =>
          write.turn(
            sessionId,
            {
              query: 'And sick days?',
              chatMode: 'quick',
              attachments: [],
              senderId: collaborator,
            },
            tx,
          ),
        );
        await step((tx) =>
          write.transcript(
            runOf(org, sessionId, collaborator, true),
            {
              ...answer('Ten.'),
              questions: [
                { toolData: { questions: [{ question: 'Which country?' }] } },
              ],
            } as RunTranscript,
            tx,
          ),
        );
        await step((tx) =>
          write.turn(
            sessionId,
            { query: 'Again', chatMode: 'quick', attachments: [] },
            tx,
          ),
        );
        await step((tx) =>
          write.transcript(
            runOf(org, sessionId, owner),
            {
              kind: 'failure',
              code: 'quarantined',
              message: 'It kept failing.',
              parts: [
                {
                  type: 'user_input',
                  content: 'keep me',
                  messageSeq: 1,
                  consumed: false,
                },
              ],
            } as RunTranscript,
            tx,
          ),
        );
        return sessionId;
      };

      const leanWrite = (org: string) => ({
        turn: (sessionId: string, turn: UserTurn, tx: Tx) =>
          lean.appendUserTurn({ orgId: org, sessionId }, turn, tx),
        transcript: (run: HarnessRun, transcript: RunTranscript, tx: Tx) =>
          lean.saveRunTranscript(run, transcript, tx),
      });

      it('PERFE2-6 on PostgreSQL: the same session, messages, citations and ledger as the legacy path', async () => {
        const org = hexOrg(),
          owner = hexOrg(),
          collaborator = hexOrg();
        const legacy = new LegacyWriter(org);
        const legacyWrite = {
          turn: (sessionId: string, turn: UserTurn, tx: Tx) =>
            legacy.appendUserTurn(sessionId, turn, tx),
          transcript: (run: HarnessRun, transcript: RunTranscript, tx: Tx) =>
            legacy.saveRunTranscript(run, transcript, tx),
        };
        const before = await storedState(
          org,
          await conversation(org, owner, collaborator, legacyWrite),
        );
        const after = await storedState(
          org,
          await conversation(org, owner, collaborator, leanWrite(org)),
        );
        expect(after).to.deep.equal(before);
        const ledger = (before as { row: { harnessLedger: HistoryLedger } }).row
          .harnessLedger;
        expect(
          ledger.diverged,
          'the harness wrote every message: nothing to re-import',
        ).to.equal(undefined);
        const messages = (after as { messages: Array<Record<string, unknown>> })
          .messages;
        expect(
          messages.map((m) => [
            m.messageType,
            m.runId ?? null,
            m.senderId ?? null,
          ]),
        ).to.deep.equal([
          ['user_query', null, null],
          ['bot_response', 'run-1', null],
          ['user_query', null, 'id'],
          ['tool_call', null, 'id'],
          ['bot_response', 'run-2', 'id'],
          ['user_query', null, null],
          ['error', 'run-3', null],
        ]);
        expect(messages[6]).to.include({ errorCode: 'quarantined' });
        expect(messages[1]!.label).to.deep.equal({
          complete: true,
          sources: [{ kind: 'attachment', recordId: 'r-9' }],
        });
      });

      it('a terminal save with neither a unit nor a lease keeps no answer or citation when its session write fails', async () => {
        const org = hexOrg(), owner = hexOrg();
        const sessionId = await newSession(org, owner);
        const chat = (await conversations.findHarnessSession(sessionId, org))!.session;
        // The session write matches nothing (as after a concurrent delete) once the answer and its citations are written.
        const real = getConversationRepository();
        setConversationRepository(
          Object.assign(Object.create(real) as object, { patchTurnSession: () => Promise.resolve(false) }) as ConversationRepository,
        );
        const before = await transactAs(() => repo().countMessages(sessionId, org), org);
        const cited = {
          answer: 'Ship it.',
          citations: [{ content: 'plan', chunkIndex: 0, citationType: 'vectordb|document', metadata: { recordId: 'r1' } }],
        } as unknown as IAIResponse;
        let failed: unknown;
        // The install runs on this store, so a unit the save opens is a PostgreSQL one.
        const docStore = process.env.DOC_STORE;
        process.env.DOC_STORE = 'postgres';
        try {
          await inOrg(org, () => saveCompleteConversation(chat, cited, org, null)).catch((e: unknown) => (failed = e));
        } finally {
          setConversationRepository(real);
          if (docStore === undefined) delete process.env.DOC_STORE;
          else process.env.DOC_STORE = docStore;
        }
        expect((failed as Error | undefined)?.message).to.equal('Failed to update conversation');
        expect(await transactAs(() => repo().countMessages(sessionId, org), org)).to.equal(before);
        const citations = await stack.admin((c) =>
          c.query<{ n: number }>('SELECT count(*)::int AS n FROM conversation.citations WHERE org_id = $1', [org]),
        );
        expect(citations.rows[0]!.n).to.equal(0);
      });

      it('stores and reads the tools an answer ran without on PostgreSQL alone, with no Mongoose call', async () => {
        const org = hexOrg();
        // Without a connection, any Mongoose query now throws instead of waiting.
        const buffering: unknown = mongoose.get('bufferCommands');
        mongoose.set('bufferCommands', false);
        try {
          const sessionId = await conversation(org, hexOrg(), hexOrg(), leanWrite(org));
          const rows = await transactAs(
            (tx) => repo().listMessages(sessionId, { orgId: org }, tx),
            org,
          );
          expect(rows[1]!.dto.unavailableTools).to.deep.equal([UNAVAILABLE]);
          expect(rows[0]!.dto).to.not.have.property('unavailableTools');
        } finally {
          mongoose.set('bufferCommands', buffering as boolean);
        }
      });

      it('PERFE2-7 on PostgreSQL: the next import reads the history the ledger accounts for', async () => {
        const org = hexOrg(),
          owner = hexOrg();
        const sessionId = await conversation(
          org,
          owner,
          hexOrg(),
          leanWrite(org),
        );
        const read = await transactAs(
          (tx) => history.read({ orgId: org, sessionId }, tx),
          org,
        );
        expect(read.lastSeq).to.equal(7);
        expect(read.ledger).to.deep.equal(
          extendLedger({ ...EMPTY_LEDGER }, read.messages, read.lastSeq),
        );
      });

      it("says whose turn it is when the chat loop stored it for someone but the owner, and nothing for the owner", async () => {
        const org = hexOrg(),
          owner = hexOrg(),
          other = hexOrg();
        const sessionId = await newSession(org, owner);
        await transactAs(
          (tx) =>
            repo().appendMessages(
              sessionId,
              org,
              [
                { messageType: 'user_query', content: 'a', authorUserId: owner },
                { messageType: 'bot_response', content: 'b', requestedBy: owner },
                { messageType: 'user_query', content: 'c', authorUserId: other },
                { messageType: 'bot_response', content: 'd', requestedBy: other },
              ] as never,
              tx,
            ),
          org,
        );
        const read = await transactAs(
          (tx) => history.read({ orgId: org, sessionId }, tx),
          org,
        );
        expect(
          read.messages.map((m) => m.turns[0]!['sender'] ?? null),
        ).to.deep.equal([null, null, `p_${other}`, `p_${other}`]);
      });

      it('the session authority: binding, stream access and placement follow the owner, the shares and the pin', async () => {
        const org = hexOrg(),
          owner = hexOrg(),
          reader = hexOrg(),
          writer = hexOrg(),
          stranger = hexOrg();
        const sessionId = await newSession(org, owner);
        const scope = (
          actorId: string,
          over: Record<string, unknown> = {},
        ) => ({ orgId: org, sessionId, actorId, ...over });
        await conversations.setSharing({ kind: 'chat' }, sessionId, {
          isShared: true,
          sharedWith: [
            { userId: reader, accessLevel: 'read' },
            { userId: writer, accessLevel: 'write' },
          ],
        });
        expect(
          await sessions.findExecutionBinding(scope(owner)),
        ).to.deep.include({ harnessVersion: 'durable-v1' });
        expect(await sessions.findExecutionBinding(scope(reader))).to.equal(
          null,
        );
        expect(
          await sessions.findExecutionBinding(scope(owner, { agentKey: 'ag' })),
        ).to.equal(null);
        expect(await sessions.findStreamAccess(scope(owner))).to.deep.equal({
          audience: 'owner',
          title: 'A question',
        });
        // The stream gives the chat's title to its owner alone (a reader may not see the question it was made from).
        expect(await sessions.findStreamAccess(scope(reader))).to.deep.equal({
          audience: 'shared',
        });
        expect(await sessions.findStreamAccess(scope(stranger))).to.equal(null);
        expect(await sessions.placement(scope(writer))).to.deep.equal({
          inProject: false,
          durable: true,
        });
        expect(await sessions.placement(scope(stranger))).to.equal(null);

        const bind = (actorId: string, as: 'owner' | 'collaborator') =>
          transactAs(
            (tx) => sessions.bindDurableSession(scope(actorId), 5, tx, as),
            org,
          );
        expect(
          await bind(reader, 'collaborator'),
          'a read share cannot write',
        ).to.equal(null);
        expect(await bind(stranger, 'collaborator')).to.equal(null);
        expect(
          await bind(writer, 'owner'),
          'a writer is not the owner',
        ).to.equal(null);
        const bound = await bind(writer, 'collaborator');
        expect(bound).to.deep.equal({
          ownerId: owner,
          readByOthers: true,
          shared: true,
          accounted: { lastSeq: 0, ledger: EMPTY_LEDGER },
        });
        expect(await bind(owner, 'owner')).to.deep.include({ ownerId: owner });

        // Handed over: its owner was not its first, so its workspace and earlier turns are told apart from theirs.
        expect(
          await conversations.transferOwners(org, [sessionId], owner, stranger),
        ).to.deep.equal([sessionId]);
        expect(await bind(stranger, 'owner')).to.deep.include({
          ownerId: stranger,
          shared: true,
          takenOver: true,
        });
        expect(
          await sessions.findStreamAccess(scope(stranger)),
        ).to.deep.include({ audience: 'owner', takenOver: true });
        await conversations.transferOwners(org, [sessionId], stranger, owner);
        expect(await bind(owner, 'owner')).to.not.have.property('takenOver');
        expect(await sessions.findStreamAccess(scope(owner))).to.deep.equal({
          audience: 'owner',
          title: 'A question',
        });

        // Bound, the chat is this turn's: a run that took it before is not its last any more, so it ends nothing.
        const chat = { kind: 'chat' } as const;
        const earlier = (await conversations.reserveRun(chat, sessionId, { orgId: org, userId: owner }, 0))!;
        await bind(owner, 'owner');
        await conversations.releaseRun(earlier);
        expect((await conversations.findOwned(chat, sessionId, { orgId: org, userId: owner }))!.status).to.equal('Inprogress');

        // A legacy pin is never taken over; a deleted session binds nothing.
        const legacy = await newSession(org, owner);
        await transactAs(
          (tx) =>
            repo().setHarnessFields(
              legacy,
              org,
              { harnessVersion: 'legacy' },
              tx,
            ),
          org,
        );
        expect(
          await transactAs(
            (tx) =>
              sessions.bindDurableSession(
                { orgId: org, sessionId: legacy, actorId: owner },
                5,
                tx,
              ),
            org,
          ),
        ).to.equal(null);
        expect(
          await sessions.findStreamAccess({
            orgId: org,
            sessionId: legacy,
            actorId: owner,
          }),
        ).to.equal(null);
        expect(
          await sessions.placement({
            orgId: org,
            sessionId: legacy,
            actorId: owner,
          }),
        ).to.deep.equal({ inProject: false, durable: false });
        await transactAs(
          (tx) => repo().softDelete(legacy, { orgId: org, userId: owner }, tx),
          org,
        );
        expect(
          await sessions.placement({
            orgId: org,
            sessionId: legacy,
            actorId: owner,
          }),
        ).to.equal(null);
      });

      it('ADR-SCH-02 D3 on PostgreSQL: a scheduled run\'s conversation records its schedule as its origin', async () => {
        const org = hexOrg();
        const owner = hexOrg();
        const sessionId = hexOrg();
        const origin = { kind: 'schedule' as const, scheduleId: 'sch-1', firingId: 'fir-1', scheduleName: 'Morning joke' };
        await transactAs(
          (tx) =>
            sessions.createDurableSession(
              { orgId: org, actorId: owner, sessionId, title: 'Morning joke', model: MODEL as never, now: 1, origin },
              tx,
            ),
          org,
        );
        const stored = await transactAs(() => repo().findById(sessionId), org);
        expect(scheduledConversationOrigin(stored?.metadata as never)).to.deep.equal(origin);
      });

      it('an agent session is found only under its agent', async () => {
        const org = hexOrg(),
          owner = hexOrg();
        const sessionId = await newSession(org, owner, 'ag-1');
        const row = await conversations.findHarnessSession(sessionId, org);
        expect(row).to.deep.include({
          sessionType: 'agent',
          harnessVersion: 'durable-v1',
        });
        expect(row!.session).to.include({
          agentKey: 'ag-1',
          conversationSource: 'agent_chat',
        });
        expect(
          await sessions.findExecutionBinding({
            orgId: org,
            sessionId,
            actorId: owner,
            agentKey: 'ag-1',
          }),
        ).to.not.equal(null);
        expect(
          await sessions.findExecutionBinding({
            orgId: org,
            sessionId,
            actorId: owner,
            agentKey: 'ag-2',
          }),
        ).to.equal(null);
        expect(
          await sessions.findExecutionBinding({
            orgId: org,
            sessionId,
            actorId: owner,
          }),
        ).to.equal(null);
      });

      it('another organisation sees nothing and writes nothing', async () => {
        const org = hexOrg(),
          other = hexOrg(),
          owner = hexOrg();
        const sessionId = await newSession(org, owner);
        const elsewhere = { orgId: other, sessionId, actorId: owner };
        expect(await sessions.findExecutionBinding(elsewhere)).to.equal(null);
        expect(await sessions.findStreamAccess(elsewhere)).to.equal(null);
        expect(
          await transactAs(
            (tx) => sessions.bindDurableSession(elsewhere, 5, tx),
            other,
          ),
        ).to.equal(null);
        expect(
          await transactAs(
            (tx) =>
              lean.saveRunTranscript(
                runOf(other, sessionId, owner),
                answer('x'),
                tx,
              ),
            other,
          ),
        ).to.equal(false);
        expect(
          await leanReads.runSessionExists(runOf(other, sessionId, owner)),
        ).to.equal(false);
        const read = await transactAs(
          (tx) => history.read({ orgId: other, sessionId }, tx),
          other,
        );
        expect(read).to.deep.equal({ messages: [], lastSeq: 0, ledger: null });
        // A unit bound to one organisation refuses a call that names another (a wiring fault, never another org's rows).
        let refused = false;
        await transactAs(
          (tx) =>
            lean.appendUserTurn(
              { orgId: org, sessionId },
              { query: 'q', chatMode: 'quick', attachments: [] },
              tx,
            ),
          other,
        ).catch(() => {
          refused = true;
        });
        expect(refused).to.equal(true);
        expect(
          ((await storedState(org, sessionId)) as { messages: unknown[] })
            .messages,
        ).to.deep.equal([]);
      });

      it('concurrent writers of one session serialise on its row: gap-free seq and an exact ledger', async () => {
        const org = hexOrg(),
          owner = hexOrg();
        const sessionId = await newSession(org, owner);
        const turns = Array.from({ length: 6 }, (_, i) => `turn ${i}`);
        await Promise.all(
          turns.map((query) =>
            transactAs(
              (tx) =>
                lean.appendUserTurn(
                  { orgId: org, sessionId },
                  { query, chatMode: 'quick', attachments: [] },
                  tx,
                ),
              org,
            ),
          ),
        );
        const read = await transactAs(
          (tx) => history.read({ orgId: org, sessionId }, tx),
          org,
        );
        expect(read.messages.map((m) => m.seq)).to.deep.equal([
          1, 2, 3, 4, 5, 6,
        ]);
        expect(read.lastSeq).to.equal(6);
        expect(read.ledger!.diverged).to.equal(undefined);
        expect(read.ledger).to.deep.equal(
          extendLedger({ ...EMPTY_LEDGER }, read.messages, 6),
        );
      });

      it('a write by someone else between harness writes marks the ledger diverged', async () => {
        const org = hexOrg(),
          owner = hexOrg();
        const sessionId = await newSession(org, owner);
        await transactAs(
          (tx) =>
            lean.appendUserTurn(
              { orgId: org, sessionId },
              { query: 'one', chatMode: 'quick', attachments: [] },
              tx,
            ),
          org,
        );
        await transactAs(
          (tx) =>
            appendMessages(
              sessionId,
              org,
              [{ messageType: 'user_query', content: 'legacy' } as NewMessage],
              tx,
            ),
          org,
        );
        await transactAs(
          (tx) =>
            lean.saveRunTranscript(
              runOf(org, sessionId, owner),
              answer('A.'),
              tx,
            ),
          org,
        );
        const row = await conversations.findHarnessSession(sessionId, org);
        expect(row!.harnessLedger).to.deep.include({ seq: 1, diverged: true });
        expect(row!.nextSeq).to.equal(3);
      });

      it('an aborted unit leaves nothing: no message, no citation, no ledger move, no status', async () => {
        const org = hexOrg(),
          owner = hexOrg();
        const sessionId = await newSession(org, owner);
        const before = await storedState(org, sessionId);
        for (const work of [
          (tx: Tx) =>
            lean.appendUserTurn(
              { orgId: org, sessionId },
              { query: 'q', chatMode: 'quick', attachments: [] },
              tx,
            ),
          (tx: Tx) =>
            lean.saveRunTranscript(
              runOf(org, sessionId, owner),
              answer('A.'),
              tx,
            ),
          (tx: Tx) =>
            lean.setConversationStatus(
              runOf(org, sessionId, owner),
              'Failed',
              9,
              tx,
            ),
          (tx: Tx) =>
            sessions.bindDurableSession(
              { orgId: org, sessionId, actorId: owner },
              9,
              tx,
            ),
        ]) {
          await transactAs(async (tx) => {
            await work(tx);
            throw new Error('abort');
          }, org).catch((error: Error) =>
            expect(error.message).to.equal('abort'),
          );
        }
        expect(await storedState(org, sessionId)).to.deep.equal(before);
      });

      it('a run writes only the durable session its actor may write', async () => {
        const org = hexOrg(),
          owner = hexOrg(),
          other = hexOrg();
        const sessionId = await newSession(org, owner);
        const save = (run: HarnessRun) =>
          transactAs(
            (tx) => lean.saveRunTranscript(run, answer('A.'), tx),
            org,
          );
        expect(
          await save(runOf(org, sessionId, other)),
          'not the owner',
        ).to.equal(false);
        expect(
          await save(runOf(org, sessionId, other, true)),
          "a collaborator's run writes the session it was bound to",
        ).to.equal(true);
        expect(
          await leanReads.runSessionExists(runOf(org, sessionId, owner)),
        ).to.equal(true);
        const agentRun = {
          ...runOf(org, sessionId, owner),
          agentKey: 'ag',
        } as HarnessRun;
        expect(await save(agentRun), 'not under another kind').to.equal(false);
        await transactAs(
          (tx) =>
            repo().softDelete(sessionId, { orgId: org, userId: owner }, tx),
          org,
        );
        expect(await save(runOf(org, sessionId, owner))).to.equal(false);
        expect(
          await leanReads.runSessionExists(runOf(org, sessionId, owner)),
        ).to.equal(false);
      });

      it('status: the owner, or a collaborator run, sets it; anyone else changes nothing', async () => {
        const org = hexOrg(),
          owner = hexOrg(),
          other = hexOrg();
        const sessionId = await newSession(org, owner);
        await transactAs(
          (tx) =>
            lean.setConversationStatus(
              runOf(org, sessionId, other),
              'Failed',
              50,
              tx,
            ),
          org,
        );
        expect(
          (await conversations.findHarnessSession(sessionId, org))!.session
            .status,
        ).to.equal('Inprogress');
        await transactAs(
          (tx) =>
            lean.setConversationStatus(
              runOf(org, sessionId, other, true),
              'Complete',
              60,
              tx,
            ),
          org,
        );
        const row = await conversations.findHarnessSession(sessionId, org);
        expect(row!.session).to.include({
          status: 'Complete',
          lastActivityAt: 60,
        });
      });

      it('regenerate: findAnswer, and retracting the last answer removes its turn and returns the question', async () => {
        const org = hexOrg(),
          owner = hexOrg();
        const sessionId = await newSession(org, owner);
        const ref = { orgId: org, sessionId };
        const command = {
          name: 'review',
          version: '1',
          contentDigest: 'c',
          args: {},
          typed: '/review',
          owner: 'builtin',
        };
        await transactAs(
          (tx) =>
            lean.appendUserTurn(
              ref,
              { query: 'first', chatMode: 'quick', attachments: [] },
              tx,
            ),
          org,
        );
        await transactAs(
          (tx) =>
            lean.saveRunTranscript(
              runOf(org, sessionId, owner),
              answer('One.'),
              tx,
            ),
          org,
        );
        await transactAs(
          (tx) =>
            lean.appendUserTurn(
              ref,
              {
                query: 'second',
                chatMode: 'quick',
                attachments: [],
                command: command as never,
              },
              tx,
            ),
          org,
        );
        await transactAs(
          (tx) =>
            lean.saveRunTranscript(
              runOf(org, sessionId, owner),
              answer('Two.'),
              tx,
            ),
          org,
        );
        const ids = (
          await conversations.listMessages(sessionId, { orgId: org })
        ).map((r) => [r.dto._id, r.dto.messageType]);
        const [firstAnswer, lastAnswer] = ids
          .filter(([, type]) => type === 'bot_response')
          .map(([id]) => String(id));
        expect(
          await transactAs((tx) => lean.findAnswer(ref, lastAnswer!, tx), org),
        ).to.not.equal(null);
        expect(
          await transactAs(
            (tx) => lean.findAnswer(ref, String(ids[0]![0]), tx),
            org,
          ),
          'a question is no answer',
        ).to.equal(null);
        expect(
          await transactAs(
            (tx) =>
              lean.findAnswer(
                { orgId: org, sessionId: hexOrg() },
                lastAnswer!,
                tx,
              ),
            org,
          ),
        ).to.equal(null);
        expect(
          await transactAs(
            (tx) => lean.retractLastAnswer(ref, firstAnswer!, tx),
            org,
          ),
          'not the last answer',
        ).to.equal(null);
        const question = await transactAs(
          (tx) => lean.retractLastAnswer(ref, lastAnswer!, tx),
          org,
        );
        expect(question).to.deep.include({
          query: 'second',
          chatMode: 'quick',
        });
        expect(question!.command).to.deep.include({
          name: 'review',
          typed: '/review',
        });
        const left = (
          await conversations.listMessages(sessionId, { orgId: org })
        ).map((r) => r.dto.content);
        expect(left).to.deep.equal(['first', 'One.']);
      });

      it("regenerate: a failed run's error row is its answer, and Try again takes its turn back", async () => {
        const org = hexOrg(),
          owner = hexOrg();
        const sessionId = await newSession(org, owner);
        const ref = { orgId: org, sessionId };
        await transactAs(
          (tx) =>
            lean.appendUserTurn(
              ref,
              { query: 'first', chatMode: 'quick', attachments: [] },
              tx,
            ),
          org,
        );
        await transactAs(
          (tx) =>
            lean.saveRunTranscript(
              runOf(org, sessionId, owner),
              answer('One.'),
              tx,
            ),
          org,
        );
        await transactAs(
          (tx) =>
            lean.appendUserTurn(
              ref,
              { query: 'second', chatMode: 'quick', attachments: [] },
              tx,
            ),
          org,
        );
        await transactAs(
          (tx) =>
            lean.saveRunTranscript(
              runOf(org, sessionId, owner),
              {
                kind: 'failure',
                code: 'model_failed',
                message: 'The model did not answer.',
              } as RunTranscript,
              tx,
            ),
          org,
        );
        const rows = (
          await conversations.listMessages(sessionId, { orgId: org })
        ).map((r) => [r.dto._id, r.dto.messageType]);
        expect(rows.map(([, type]) => type)).to.deep.equal([
          'user_query',
          'bot_response',
          'user_query',
          'error',
        ]);
        const failed = rows[3]![0]!;
        const earlier = rows[1]![0]!;
        expect(
          await transactAs((tx) => lean.findAnswer(ref, failed, tx), org),
        ).to.not.equal(null);
        expect(
          await transactAs(
            (tx) => lean.retractLastAnswer(ref, earlier, tx),
            org,
          ),
          'not the last answer',
        ).to.equal(null);
        const question = await transactAs(
          (tx) => lean.retractLastAnswer(ref, failed, tx),
          org,
        );
        expect(question).to.deep.include({
          query: 'second',
          chatMode: 'quick',
        });
        const left = (
          await conversations.listMessages(sessionId, { orgId: org })
        ).map((r) => r.dto.content);
        expect(left).to.deep.equal(['first', 'One.']);
      });

      describe('a failed run', () => {
        const failure = (message: string): RunTranscript => ({ kind: 'failure', code: 'quarantined', message }) as RunTranscript;
        const classified = (message: string): RunTranscript =>
          ({ ...answer(message, { answerMatchType: 'Error', errorCode: 'model_failed' }), label: undefined }) as RunTranscript;
        const save = (org: string, run: HarnessRun, transcript: RunTranscript) =>
          transactAs((tx) => lean.saveRunTranscript(run, transcript, tx), org);
        const chatOf = async (org: string, sessionId: string) =>
          (await transactAs(() => repo().findById(sessionId), org))! as unknown as {
            status?: string;
            failReason?: string;
            conversationErrors?: Array<{ message?: string; requestedBy?: unknown }>;
          };
        /** Only the detail read carries it. */
        const failedRunBy = async (org: string, sessionId: string) =>
          (await transactAs(() => repo().findDetail({ kind: 'chat' }, sessionId, org), org))?.failedRunBy;

        for (const [name, made] of [['a failure', failure], ['an answer classified as one', classified]] as const) {
          it(`${name}: a collaborator's names them and leaves its reason on its message`, async () => {
            const org = hexOrg(), owner = hexOrg(), collaborator = hexOrg();
            const sessionId = await newSession(org, owner);
            await save(org, runOf(org, sessionId, collaborator, true), made('It kept failing.'));
            const chat = await chatOf(org, sessionId);
            expect(chat.status).to.equal('Failed');
            expect(await failedRunBy(org, sessionId)).to.equal(collaborator);
            expect(chat.failReason ?? null).to.equal(null);
            expect(chat.conversationErrors ?? []).to.deep.equal([]);
            const [row] = await conversations.listMessages(sessionId, { orgId: org, withSenders: true });
            expect(row!.dto).to.include({ messageType: 'error', content: 'It kept failing.', senderId: collaborator });
          });

          it(`${name}: the owner's gives the chat its reason, naming them`, async () => {
            const org = hexOrg(), owner = hexOrg();
            const sessionId = await newSession(org, owner);
            await save(org, runOf(org, sessionId, owner), made('It kept failing.'));
            const chat = await chatOf(org, sessionId);
            expect(chat).to.include({ status: 'Failed', failReason: 'It kept failing.' });
            expect(await failedRunBy(org, sessionId)).to.equal(owner);
            expect(chat.conversationErrors).to.have.length(1);
            expect(chat.conversationErrors![0]).to.include({ message: 'It kept failing.', requestedBy: owner });
            const [row] = await conversations.listMessages(sessionId, { orgId: org });
            expect(row!.dto).to.include({ messageType: 'error', requestedBy: owner });
          });
        }

        it('the chat keeps its newest 50 reasons', async () => {
          const org = hexOrg(), owner = hexOrg();
          const sessionId = await newSession(org, owner);
          for (let i = 1; i <= 52; i += 1) await save(org, runOf(org, sessionId, owner), failure(`reason ${i}`));
          const errors = (await chatOf(org, sessionId)).conversationErrors!;
          expect(errors).to.have.length(50);
          expect([errors[0]!.message, errors.at(-1)!.message]).to.deep.equal(['reason 3', 'reason 52']);
        });
      });

      describe("a run whose host pinned its earlier turns: the host's fields on its rows", () => {
        let built: ReturnType<typeof setHostAnswerFields>;
        beforeEach(() => {
          built = setHostAnswerFields(undefined);
        });
        afterEach(() => setHostAnswerFields(built));

        const hosted = (org: string, sessionId: string, owner: string, host: string, question: string): HarnessRun =>
          ({
            ...runOf(org, sessionId, owner),
            userMessageKey: question,
            turnRows: { answer: { requestedBy: host }, basis: { kept: 'with the run' } },
          }) as HarnessRun;
        const rowsOf = async (org: string, sessionId: string) =>
          (await conversations.listMessages(sessionId, { orgId: org })).map(
            (r) => r.dto as unknown as Record<string, unknown>,
          );
        const hostFieldsOf = (row: Record<string, unknown> | undefined) => ({
          requestedBy: row?.['requestedBy'],
          inReplyTo: row?.['inReplyTo'],
          runId: row?.['runId'],
        });

        it('the answer, each question card before it, and the failure in its place carry them', async () => {
          const org = hexOrg();
          const owner = hexOrg();
          const host = hexOrg();
          const answered = hexOrg();
          setHostAnswerFields(() => ({ authorUserId: answered }));
          const sessionId = await newSession(org, owner);
          const question = await transactAs(
            (tx) =>
              lean.appendUserTurn(
                { orgId: org, sessionId },
                {
                  query: 'What is PTO?',
                  chatMode: 'quick',
                  attachments: [],
                  hostFields: { authorUserId: host, messageType: 'bot_response', content: 'not the question' },
                },
                tx,
              ),
            org,
          );
          runs = 0;
          const run = hosted(org, sessionId, owner, host, question);
          await transactAs(
            (tx) =>
              lean.saveRunTranscript(
                run,
                { ...answer('Ten.'), questions: [{ toolData: { questions: [{ question: 'Which country?' }] } }] } as RunTranscript,
                tx,
              ),
            org,
          );
          const failing = hosted(org, sessionId, owner, host, question);
          await transactAs(
            (tx) => lean.saveRunTranscript(failing, { kind: 'failure', code: 'quarantined', message: 'It kept failing.' }, tx),
            org,
          );
          const [asked, card, reply, failure] = await rowsOf(org, sessionId);
          expect(asked).to.include({ messageType: 'user_query', content: 'What is PTO?', authorUserId: host });
          expect(card?.['messageType']).to.equal('tool_call');
          expect(hostFieldsOf(card)).to.deep.equal({ requestedBy: host, inReplyTo: question, runId: run.runId });
          expect(card?.['authorUserId'] ?? null, "the maker's fields go on an answer only").to.equal(null);
          expect(reply).to.include({ messageType: 'bot_response', content: 'Ten.', authorUserId: answered });
          expect(hostFieldsOf(reply)).to.deep.equal({ requestedBy: host, inReplyTo: question, runId: run.runId });
          expect(failure).to.include({ messageType: 'error', errorCode: 'quarantined', authorUserId: answered });
          expect(hostFieldsOf(failure)).to.deep.equal({ requestedBy: host, inReplyTo: question, runId: failing.runId });
        });

        it("the chat says whose run failed; why, only for its owner's own, which names them", async () => {
          const [org, owner, collaborator] = [hexOrg(), hexOrg(), hexOrg()];
          const failures: RunTranscript[] = [
            { kind: 'failure', code: 'quarantined', message: 'It kept failing.' },
            {
              kind: 'answer',
              completion: { answer: 'It kept failing.', answerMatchType: 'Error', errorCode: 'model_failed', citations: [] },
              questions: [],
            } as unknown as RunTranscript,
          ];
          for (const failure of failures) {
            for (const actor of [owner, collaborator]) {
              const sessionId = await newSession(org, owner);
              const run = runOf(org, sessionId, actor, actor === collaborator);
              await transactAs((tx) => lean.saveRunTranscript(run, failure, tx), org);
              const { rows } = await stack!.admin((c) =>
                c.query('SELECT status, failed_run_by, fail_reason, conversation_errors FROM conversation.chat_sessions WHERE id = $1', [sessionId]),
              );
              const [chat] = rows;
              expect([chat.status, chat.failed_run_by]).to.deep.equal(['Failed', actor]);
              expect(chat.fail_reason).to.equal(actor === owner ? 'It kept failing.' : null);
              expect(chat.conversation_errors.map((e: { requestedBy?: string }) => e.requestedBy)).to.deep.equal(actor === owner ? [owner] : []);
            }
          }
        });

        it("a run without them writes no host's fields; only its answer gets the maker's", async () => {
          const org = hexOrg();
          const owner = hexOrg();
          const answered = hexOrg();
          setHostAnswerFields(() => ({ authorUserId: answered }));
          const sessionId = await newSession(org, owner);
          runs = 0;
          await transactAs(
            (tx) =>
              lean.saveRunTranscript(
                runOf(org, sessionId, owner),
                { ...answer('Ten.'), questions: [{ toolData: { q: 1 } }] } as RunTranscript,
                tx,
              ),
            org,
          );
          await transactAs(
            (tx) =>
              lean.saveRunTranscript(
                runOf(org, sessionId, owner),
                { kind: 'failure', code: 'quarantined', message: 'It kept failing.' },
                tx,
              ),
            org,
          );
          const rows = await rowsOf(org, sessionId);
          expect(rows.map((row) => row['messageType'])).to.deep.equal(['tool_call', 'bot_response', 'error']);
          // The card and the failure say who asked their run, as the harness's own.
          expect(rows.map((row) => row['requestedBy'] ?? null)).to.deep.equal([owner, null, owner]);
          for (const row of rows) expect(row['inReplyTo'] ?? null).to.equal(null);
          expect(rows.map((row) => row['authorUserId'] ?? null)).to.deep.equal([null, answered, null]);
        });
      });
    },
  );
}
