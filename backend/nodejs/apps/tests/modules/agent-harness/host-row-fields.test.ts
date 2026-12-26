/**
 * A turn whose host pinned its earlier turns stores the host's fields on the rows its run writes: the host's own
 * (`HarnessRun.turnRows.answer`), the question the row answers and the run that wrote it, and what a build's maker
 * (`setHostAnswerFields`) adds to an answer or the failure in its place. A run without a host's fields writes its rows
 * as before. Its label is its own work's and its children's only: the host labels what it pinned, so the session's
 * earlier runs are never joined in.
 *
 * The writer cases run the PostgreSQL writer over a repository that holds the rows in memory;
 * `conversation-writer.pg.itest.ts` and `pinned-history.mongo.itest.ts` run them on the stores.
 */
import { PgConversationRepository } from '../../../src/libs/repositories/conversation/pg';
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  HostAnswerFieldsMaker,
  hostRowFields,
  setHostAnswerFields,
} from '../../../src/modules/agent-harness/application/host-answer-fields';
import { ExecutionService } from '../../../src/modules/agent-harness/application/execution-service';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { pinsHistory } from '../../../src/modules/agent-harness/domain/admission';
import { workerRun } from '../../../src/modules/agent-harness/domain/steering';
import { PINNED_HISTORY_FEATURE } from '../../../src/modules/agent-harness/domain/run-spec';
import { parseTurnLabel, type TurnLabel } from '../../../src/modules/agent-harness/domain/turn-labels';
import { foreignAnswers, forkTranscript, type ForkSourceMessage } from '../../../src/modules/agent-harness/domain/session-forks';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import type { ExecutionStore } from '../../../src/modules/agent-harness/ports/execution-store';
import type { RunTranscript } from '../../../src/modules/agent-harness/ports/conversation-writer';
import { PgHarnessConversationWriter } from '../../../src/libs/repositories/agent-harness/conversation-writer/pg';
import { withHostFields } from '../../../src/libs/repositories/agent-harness/conversation-writer/mongo';
import {
  ConversationRepository,
  setConversationRepository,
} from '../../../src/libs/repositories/conversation';
import type { Tx } from '../../../src/libs/repositories/uow';

const ORG = 'a'.repeat(24);
const SESSION = 'b'.repeat(24);
const OWNER = 'c'.repeat(24);
const QUESTION_ID = 'd'.repeat(24);
const HOST_ID = 'e'.repeat(24);
const TX = {} as Tx;

const labelOf = (...ids: string[]): TurnLabel => ({
  complete: true,
  sources: ids.map((recordId) => ({ kind: 'indexed' as const, recordId })),
});

const HOST = { requestedBy: HOST_ID, origin: 'host' };
/** The harness label an answer of a pinned turn stores: unknown (the host labels what it pinned). */
const UNKNOWN = { complete: false, sources: [] };

const runOf = (extra: Partial<HarnessRun> = {}): HarnessRun =>
  ({
    runId: 'run-1',
    orgId: ORG,
    sessionId: SESSION,
    actorId: OWNER,
    userMessageKey: QUESTION_ID,
    input: { model: { chatMode: 'quick' } },
    ...extra,
  }) as unknown as HarnessRun;

const hosted = (extra: Partial<HarnessRun> = {}): HarnessRun =>
  runOf({ turnRows: { answer: { ...HOST }, basis: { kept: 'with the run' } }, ...extra });

describe('the fields a host stores on the rows of a turn it pinned (hostRowFields)', () => {
  // A build may have set its maker at startup, as some test setups do; each case starts from none and gives it back.
  let built: HostAnswerFieldsMaker | undefined;
  beforeEach(() => {
    built = setHostAnswerFields(undefined);
  });
  afterEach(() => setHostAnswerFields(built));

  it('a run on its own gets the maker\'s fields on its answer and failure only, never in place of its label', () => {
    expect(hostRowFields(runOf(), { messageType: 'bot_response' })).to.deep.equal({});
    const maker = sinon.spy<HostAnswerFieldsMaker>(() => ({ made: true, label: labelOf() }));
    setHostAnswerFields(maker);
    const label = labelOf('r1');
    const row = { messageType: 'bot_response' };
    // A 1:1 chat's answer is labelled as a group turn's is, so a chat that later becomes a group chat shows it (NB-12).
    expect(hostRowFields(runOf(), row, label)).to.deep.equal({ made: true });
    expect(maker.firstCall.args[0]).to.deep.equal({ run: runOf(), label, row });
    expect(hostRowFields(runOf(), { messageType: 'error' })).to.deep.equal({ made: true });
    expect(hostRowFields(runOf(), { messageType: 'tool_call' })).to.deep.equal({});
    expect(maker.callCount).to.equal(2);
    setHostAnswerFields(() => {
      throw new Error('the maker failed');
    });
    expect(hostRowFields(runOf(), row, label)).to.deep.equal({});
  });

  it('a pinned run whose host gave no row fields still stores its answer and failure unknown, nothing else', () => {
    const maker = sinon.spy(() => ({ made: true }));
    setHostAnswerFields(maker);
    const pinned = runOf({ requires: { features: [PINNED_HISTORY_FEATURE] } } as Partial<HarnessRun>);
    expect(pinsHistory(pinned)).to.equal(true);
    // A tool-free answer has a complete, empty own-work label; stored as such, a private copy would pass it.
    expect(hostRowFields(pinned, { messageType: 'bot_response' }, labelOf())).to.deep.equal({ label: UNKNOWN });
    expect(hostRowFields(pinned, { messageType: 'error' })).to.deep.equal({ label: UNKNOWN });
    expect(hostRowFields(pinned, { messageType: 'tool_call' })).to.deep.equal({});
    expect(maker.called).to.equal(false);
  });

  it('a run with them: the host\'s own, the question it answers and the run that wrote it', () => {
    expect(hostRowFields(hosted(), { messageType: 'bot_response' })).to.deep.equal({
      ...HOST,
      inReplyTo: QUESTION_ID,
      runId: 'run-1',
      label: UNKNOWN,
    });
    // The host's own fields never name another question or run.
    const claiming = runOf({ turnRows: { answer: { inReplyTo: 'other', runId: 'other' } } });
    expect(hostRowFields(claiming, { messageType: 'bot_response' })).to.include({ inReplyTo: QUESTION_ID, runId: 'run-1' });
    // Host fields given for the basis only still put the run's own on the row.
    expect(hostRowFields(runOf({ turnRows: { basis: { b: 1 } } }), { messageType: 'error' })).to.deep.equal({
      inReplyTo: QUESTION_ID,
      runId: 'run-1',
      label: UNKNOWN,
    });
  });

  it('the maker is asked for an answer and a failure only, with the run, its label and the row; its fields win, but the stored harness label', () => {
    const maker = sinon.spy<HostAnswerFieldsMaker>(() => ({ origin: 'made', inReplyTo: 'made', extra: 1, label: labelOf() }));
    setHostAnswerFields(maker);
    const run = hosted();
    const label = labelOf('r1');
    const row = { messageType: 'bot_response', content: 'An answer.' };
    expect(hostRowFields(run, row, label)).to.deep.equal({
      requestedBy: HOST_ID,
      origin: 'made',
      inReplyTo: 'made',
      runId: 'run-1',
      extra: 1,
      // A maker never makes the stored harness label read complete.
      label: UNKNOWN,
    });
    expect(maker.calledOnce).to.equal(true);
    expect(maker.firstCall.args[0]).to.deep.equal({ run, label, row });

    expect(hostRowFields(run, { messageType: 'error' })).to.include({ extra: 1 });
    expect(maker.callCount).to.equal(2);
    expect(maker.secondCall.args[0].label).to.equal(undefined);

    // A question card, or any other row, carries the host's fields without the maker's.
    expect(hostRowFields(run, { messageType: 'tool_call' })).to.deep.equal({ ...HOST, inReplyTo: QUESTION_ID, runId: 'run-1' });
    expect(hostRowFields(run, {})).to.not.have.property('extra');
    expect(maker.callCount).to.equal(2);
  });

  it('a maker that throws adds nothing; the row keeps its run\'s other fields', () => {
    setHostAnswerFields(() => {
      throw new Error('the maker failed');
    });
    expect(hostRowFields(hosted(), { messageType: 'bot_response' })).to.deep.equal({
      ...HOST,
      inReplyTo: QUESTION_ID,
      runId: 'run-1',
      label: UNKNOWN,
    });
  });

  it('setHostAnswerFields(undefined) clears the maker', () => {
    const maker = sinon.spy(() => ({ extra: 1 }));
    setHostAnswerFields(maker);
    expect(hostRowFields(hosted(), { messageType: 'bot_response' })).to.include({ extra: 1 });
    setHostAnswerFields(undefined);
    expect(hostRowFields(hosted(), { messageType: 'bot_response' })).to.not.have.property('extra');
    expect(maker.calledOnce).to.equal(true);
  });

  it('withHostFields leaves a row of a run without them as it is, and adds them over a run with them', () => {
    const row = { messageType: 'tool_call', content: '' };
    expect(withHostFields(runOf(), row)).to.equal(row);
    expect(withHostFields(hosted(), row)).to.deep.equal({ ...row, ...HOST, inReplyTo: QUESTION_ID, runId: 'run-1' });
    // A pinned run whose host gave no row fields: its failure row is stored unknown too, any other row as it is.
    const pinned = runOf({ requires: { foldVersion: 1, features: [PINNED_HISTORY_FEATURE] } } as Partial<HarnessRun>);
    const failure = { messageType: 'error', content: 'It failed.' };
    expect(withHostFields(pinned, failure)).to.deep.equal({ ...failure, label: UNKNOWN });
    expect(withHostFields(pinned, row)).to.deep.equal(row);
  });
});

describe('the label of a run whose host pinned its earlier turns', () => {
  const finalized = (runId: string, label: TurnLabel) => ({
    type: 'x.pipeshub.answer.finalized',
    runId,
    data: { label },
  });

  const service = (historyLabels: sinon.SinonStub) =>
    new ExecutionService({
      store: { historyLabels } as unknown as ExecutionStore,
      journal: {} as never,
      journals: {} as never,
    }) as unknown as { turnLabel(run: HarnessRun, events: readonly unknown[]): Promise<TurnLabel> };

  const pinned = runOf({ requires: { foldVersion: 1, features: [PINNED_HISTORY_FEATURE] } } as Partial<HarnessRun>);
  const unpinned = runOf({ requires: { foldVersion: 1, features: [] } } as Partial<HarnessRun>);

  it('pinsHistory says which run is pinned', () => {
    expect(pinsHistory(pinned)).to.equal(true);
    expect(pinsHistory(unpinned)).to.equal(false);
    expect(pinsHistory(runOf())).to.equal(false);
  });

  it('is its own work\'s only: the session\'s earlier runs are never read or joined', async () => {
    const historyLabels = sinon.stub().resolves([labelOf('r9')]);
    expect(await service(historyLabels).turnLabel(pinned, [finalized('run-1', labelOf('r1'))])).to.deep.equal(labelOf('r1'));
    expect(historyLabels.called).to.equal(false);
  });

  it('a store that cannot give the earlier labels never makes a pinned run\'s label unknown', async () => {
    const historyLabels = sinon.stub().rejects(new Error('store down'));
    expect(await service(historyLabels).turnLabel(pinned, [finalized('run-1', labelOf('r1'))])).to.deep.equal(labelOf('r1'));
  });

  it('an unpinned run still joins the labels of the runs it saw', async () => {
    const historyLabels = sinon.stub().resolves([labelOf('r9')]);
    expect(await service(historyLabels).turnLabel(unpinned, [finalized('run-1', labelOf('r1'))])).to.deep.equal(
      labelOf('r1', 'r9'),
    );
    expect(historyLabels.calledOnceWithExactly(unpinned)).to.equal(true);
  });
});

describe('the PostgreSQL conversation writer, for a run with its host\'s fields', () => {
  let stored: Array<Record<string, unknown>>;

  beforeEach(() => {
    stored = [];
    const repository = {
      findHarnessSession: async () => ({
        session: { userId: OWNER, isDeleted: false },
        sessionType: 'chat',
        nextSeq: 0,
        harnessVersion: 'durable-v1',
      }),
      appendMessages: async (_sessionId: string, _orgId: string, messages: Array<Record<string, unknown>>) => {
        stored.push(...messages);
        return messages.map((message, i) => ({ ...message, _id: String(i + 1).padStart(24, '0'), seq: i + 1 }));
      },
      recordRunState: async () => ({}),
      writeRunState: async () => ({}),
      setHarnessFields: async () => undefined,
      createCitations: async () => [],
    };
    // The repository's own durable append, over these rows: the writer reaches the store only through it.
    setConversationRepository(
      Object.assign(Object.create(PgConversationRepository.prototype) as object, repository) as unknown as ConversationRepository,
    );
  });
  let built: HostAnswerFieldsMaker | undefined;
  beforeEach(() => {
    built = setHostAnswerFields(undefined);
  });
  afterEach(() => {
    setConversationRepository();
    setHostAnswerFields(built);
  });

  const writer = new PgHarnessConversationWriter();
  const answer = (questions: Array<{ toolData: unknown }> = []): RunTranscript => ({
    kind: 'answer',
    completion: { answer: 'Twenty days.', citations: [], confidence: 'High' },
    questions,
    label: labelOf('r1'),
  });
  const failure: RunTranscript = { kind: 'failure', code: 'quarantined', message: 'It kept failing.' };
  const byType = (type: string) => stored.filter((row) => row['messageType'] === type);

  it('the answer carries the host\'s fields and the maker\'s, after the run\'s own; its harness label is stored unknown', async () => {
    const seen: Array<TurnLabel | undefined> = [];
    setHostAnswerFields(({ label }) => {
      seen.push(label);
      return { labelled: label !== undefined };
    });
    expect(await writer.saveRunTranscript(hosted(), answer(), TX)).to.equal(true);
    const [row] = byType('bot_response');
    expect(row).to.include({ ...HOST, inReplyTo: QUESTION_ID, runId: 'run-1', labelled: true, content: 'Twenty days.' });
    // The host's maker labels the answer from the run's own work and what it pinned ...
    expect(seen).to.deep.equal([labelOf('r1')]);
    // ... while the stored harness label, which counts no pinned history, never reads as complete.
    expect((row?.['label'] as TurnLabel | undefined)?.complete).to.equal(false);
    expect(row).to.not.have.property('basis');
  });

  it('"Continue privately": another member\'s pinned answer built on an earlier one, with no tools, is a stub in their copy', async () => {
    // Alice (the owner) asks about a record only she reads; then "say that in one line", which runs no tool: its own
    // label is complete and names nothing, and only the host's label says it was built on the first answer.
    const ALICE = OWNER;
    const CAROL = 'f'.repeat(24);
    await writer.saveRunTranscript(hosted({ runId: 'run-1' }), { ...answer(), label: labelOf('hr-comp') }, TX);
    await writer.saveRunTranscript(
      hosted({ runId: 'run-2' }),
      { kind: 'answer', completion: { answer: 'Salaries: 210k, 180k.', citations: [], confidence: 'High' }, questions: [], label: { complete: true, sources: [] } },
      TX,
    );
    const answers = byType('bot_response');
    const messages: ForkSourceMessage[] = answers.flatMap((row, i) => [
      { messageType: 'user_query', content: `Q${i + 1}`, senderId: null, label: null, citations: [], fields: {} },
      { messageType: 'bot_response', content: String(row['content']), senderId: null, label: parseTurnLabel(row['label']), citations: [], fields: {} },
    ] as unknown as ForkSourceMessage[]);
    const records = new InMemoryRecordReadAccess().grant('Bearer carol', 'hr-comp-public');
    const passing = await new SharedCitationService(records).passingTurns(
      { authorization: 'Bearer carol', orgId: ORG, sessionId: SESSION, surface: 'conversation' },
      foreignAnswers(messages, CAROL, ALICE),
    );
    const copy = forkTranscript(messages, CAROL, ALICE, passing);
    expect(copy.map((m) => m.content)).to.not.include('Salaries: 210k, 180k.');
    expect(copy.every((m) => m.foreignTurn)).to.equal(true);
  });

  it('the failure in the answer\'s place carries them too', async () => {
    setHostAnswerFields(() => ({ made: true }));
    expect(await writer.saveRunTranscript(hosted(), failure, TX)).to.equal(true);
    const [row] = byType('error');
    expect(row).to.include({ ...HOST, inReplyTo: QUESTION_ID, runId: 'run-1', made: true, errorCode: 'quarantined' });
  });

  it('each question card carries the host\'s fields, without the maker\'s', async () => {
    setHostAnswerFields(() => ({ made: true }));
    await writer.saveRunTranscript(hosted(), answer([{ toolData: { q: 1 } }, { toolData: { q: 2 } }]), TX);
    const cards = byType('tool_call');
    expect(cards).to.have.length(2);
    for (const card of cards) {
      expect(card).to.include({ ...HOST, inReplyTo: QUESTION_ID, runId: 'run-1' });
      expect(card).to.not.have.property('made');
    }
  });

  it('a run without them writes no host\'s fields; only its answer gets the maker\'s, beside its own label', async () => {
    const maker = sinon.spy(() => ({ made: true }));
    setHostAnswerFields(maker);
    await writer.saveRunTranscript(runOf(), answer([{ toolData: { q: 1 } }]), TX);
    await writer.saveRunTranscript(runOf(), failure, TX);
    expect(stored).to.have.length(3);
    for (const row of stored) {
      expect(row).to.not.have.any.keys('origin', 'inReplyTo');
    }
    // The failure and the question card name who asked the run; an answer's own turn says it.
    expect(byType('bot_response')[0]).to.not.have.property('requestedBy');
    expect(byType('tool_call')[0]).to.include({ requestedBy: OWNER });
    expect(byType('error')[0]).to.include({ requestedBy: OWNER });
    expect(byType('bot_response')[0]).to.deep.include({ runId: 'run-1', made: true, label: labelOf('r1') });
    expect(byType('tool_call')[0]).to.not.have.property('made');
    expect(byType('error')[0]).to.not.have.property('made');
    expect(maker.calledOnce).to.equal(true);
  });

  it('a question keeps the host\'s fields, under the harness\'s own', async () => {
    await writer.appendUserTurn(
      { orgId: ORG, sessionId: SESSION },
      {
        query: 'What is PTO?',
        chatMode: 'quick',
        attachments: [],
        hostFields: { authorUserId: HOST_ID, messageType: 'bot_response', content: 'not the question' },
      },
      TX,
    );
    await writer.appendUserTurn({ orgId: ORG, sessionId: SESSION }, { query: 'Plain', chatMode: 'quick', attachments: [] }, TX);
    expect(stored[0]).to.include({ authorUserId: HOST_ID, messageType: 'user_query', content: 'What is PTO?' });
    expect(stored[1]).to.include({ messageType: 'user_query', content: 'Plain' });
    expect(stored[1]).to.not.have.property('authorUserId');
  });
});

describe("a pinned turn's host fields stay with Node", () => {
  it('the worker is never given turnRows (its run model is strict, so an unknown field fails every claim of the run)', () => {
    const run = {
      runId: 'r',
      actorId: 'bob',
      turnRows: { answer: { requestedBy: 'bob' } },
    } as unknown as HarnessRun;
    expect(workerRun(run)).to.deep.equal({ runId: 'r', actorId: 'bob' });
  });
});
