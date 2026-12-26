/**
 * An approval grants no access its person has since lost: the shared suite in memory, and what the check reads of
 * children, memories and a run whose host chose its earlier turns, on hand-made journals.
 */
import { expect } from 'chai';
import { InMemoryJournalRecordIndex } from '../../../src/modules/agent-harness/adapters/in-memory-journal-record-index';
import {
  type InMemoryJournalStore,
  InMemoryPayloadStore,
} from '../../../src/modules/agent-harness/adapters/in-memory-journal-store';
import { ApprovalSourceCheck } from '../../../src/modules/agent-harness/application/approval-source-check';
import { ConversationGrantReach } from '../../../src/modules/agent-harness/application/conversation-grant-reach';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import type { JournalEvent } from '../../../src/modules/agent-harness/domain/journal';
import { journalRecordIds } from '../../../src/modules/agent-harness/domain/journal-record-redaction';
import type { TurnLabel } from '../../../src/modules/agent-harness/domain/turn-labels';
import {
  sourceKey,
  type CheckedSource,
} from '../../../src/modules/agent-harness/projection/citation-source';
import {
  describeApprovalSourceCheckContract,
  read,
} from './support/approval-source-check-contract';
import { inMemoryBackend } from './support/in-memory-backend';

/** The in-memory journal, its appends indexed as the app's journal indexes them. */
const indexing = (
  journal: InMemoryJournalStore,
  payloads: InMemoryPayloadStore,
): InMemoryJournalRecordIndex => {
  const index = new InMemoryJournalRecordIndex(journal, payloads);
  const append = journal.appendNow.bind(journal);
  journal.appendNow = (batch) => {
    const appended = append(batch);
    batch.events.forEach((event, at) => {
      void index.record(
        batch.orgId,
        journalRecordIds(event.type, event.data).map((recordId) => ({
          recordId,
          sessionId: batch.sessionId,
          streamId: batch.streamId,
          runId: batch.runId ?? '',
          seq: appended.firstSeq + at,
        })),
      );
    });
    return appended;
  };
  return index;
};

describeApprovalSourceCheckContract<unknown>('in memory', (clock) => {
  const backend = inMemoryBackend(clock);
  const { journal, payloads } = backend;
  if (!(payloads instanceof InMemoryPayloadStore))
    throw new Error('the in-memory backend keeps its payloads elsewhere');
  return {
    ...backend,
    index: indexing(journal, payloads),
    transact: (work) => work(undefined),
  };
});

const PLAN: CheckedSource = { kind: 'indexed', recordId: 'rec-board-plan' };
const complete: TurnLabel = { complete: true, sources: [PLAN] };

const run = {
  orgId: 'org-1',
  sessionId: 'ses-1',
  runId: 'run-1',
  actorId: 'dana',
  harnessMajor: 2,
  status: 'waiting_approval',
} as unknown as HarnessRun;

const event = (
  runId: string,
  type: string,
  data: Record<string, unknown>,
): JournalEvent => ({ type, runId, data }) as unknown as JournalEvent;
const reads = (runId: string, ...ids: string[]) =>
  event(
    runId,
    'x.pipeshub.citations.recorded',
    read(ids).data as Record<string, unknown>,
  );

/** The check over hand-made journals by run id; every record is lost unless `open` names it. */
const checkOver = (
  journals: Record<string, JournalEvent[]>,
  given: {
    history?: Array<TurnLabel | null>;
    inherited?: unknown;
    open?: CheckedSource[];
    /** Access cannot be checked now. */
    outage?: true;
  } = {},
): ApprovalSourceCheck =>
  new ApprovalSourceCheck({
    executions: {
      runEvents: (_org, runId) => Promise.resolve(journals[runId] ?? []),
    },
    runs: {
      historyLabels: () => Promise.resolve(given.history ?? []),
      readClaimSubject: () =>
        Promise.resolve({
          pinned: {
            spec: {
              extensions: {
                'x.pipeshub': { inheritedLabel: given.inherited },
              },
            },
          },
        } as never),
      sessionRunParents: () =>
        Promise.resolve(
          Object.keys(journals).map((runId) => ({ runId, parentRunId: null })),
        ),
    },
    held: {
      find: (_org, ids) =>
        Promise.resolve(
          Object.entries(journals).flatMap(([runId, events]) =>
            events
              .flatMap((e) => journalRecordIds(e.type, e.data))
              .filter((recordId) => ids.includes(recordId))
              .map((recordId) => ({
                recordId,
                sessionId: run.sessionId,
                streamId: runId,
                runId,
                seq: 1,
              })),
          ),
        ),
    },
    access: new SharedCitationService({
      decide: ({ sources }) => {
        if (given.outage) return Promise.reject(new Error('the record service is down'));
        return Promise.resolve(
          new Map(
            sources.map((source) => [
              sourceKey(source),
              (given.open ?? []).some(
                (open) => sourceKey(open) === sourceKey(source),
              )
                ? ('readable' as const)
                : ('denied' as const),
            ]),
          ),
        );
      },
    }),
    actors: {
      authorize: () => Promise.resolve({ authorization: 'Bearer dana' }),
    },
  });

describe('what an approval is checked against', () => {
  const spawned = (childRunId: string) =>
    event('run-1', 'child.spawned', { childRunId });

  it('what the children of the run read', async () => {
    const journals = {
      'run-1': [spawned('run-child')],
      'run-child': [reads('run-child', 'rec-board-plan')],
    };
    expect(await checkOver(journals).lost(run)).to.equal(true);
    expect(await checkOver(journals, { open: [PLAN] }).lost(run)).to.equal(
      false,
    );
  });

  it("a child's own held call: what its parent had read when it asked for it", async () => {
    const child = {
      ...run,
      runId: 'run-child',
      parent: { runId: 'run-1' },
    } as unknown as HarnessRun;
    const journals = {
      'run-1': [reads('run-1', 'rec-board-plan')],
      'run-child': [],
    };
    expect(
      await checkOver(journals, { inherited: complete }).lost(child),
    ).to.equal(true);
    expect(
      await checkOver(journals, { inherited: complete, open: [PLAN] }).lost(
        child,
      ),
    ).to.equal(false);
    // Its parent's label names what a journal of the conversation does not hold: a folder, a deleted record.
    expect(
      await checkOver({ 'run-child': [] }, { inherited: complete }).lost(child),
    ).to.equal(false);
  });

  it('the memories the run was given or found, each made from a record she could open then', async () => {
    const given = event('run-1', 'x.pipeshub.memory.recalled', {
      entries: [{ memoryId: 'm-1', label: complete }],
    });
    const found = (named: object) =>
      event('run-1', 'x.pipeshub.citations.recorded', {
        skillLabels: [{ ...named, label: complete }],
      });
    for (const memory of [
      given,
      found({ skill: 'memory:m-2' }),
      found({ memory: 'm-2' }),
    ]) {
      const journals = { 'run-1': [memory] };
      expect(await checkOver(journals).lost(run)).to.equal(true);
      expect(await checkOver(journals, { open: [PLAN] }).lost(run)).to.equal(
        false,
      );
    }
    // A skill names what the chat it was made in used, which nobody said they could open.
    const skill = { 'run-1': [found({ skill: 'weekly-report' })] };
    expect(await checkOver(skill).lost(run)).to.equal(false);
  });

  it('while access cannot be checked: a service agent\u2019s call goes on where only its chat\u2019s earlier reads were asked about', async () => {
    const asAgent = (runId: string) =>
      event(runId, 'x.pipeshub.citations.recorded', {
        ...(read(['rec-board-plan'], { asAgent: true }).data as object),
      });
    const given = { history: [complete], outage: true } as const;
    const agentRun = { ...run, agentKey: 'agent-1' } as HarnessRun;
    const lost = (journals: Record<string, JournalEvent[]>, of: HarnessRun) =>
      checkOver(journals, given)
        .lost(of)
        .catch((error: Error) => error.name);
    const down = 'HarnessUnavailableError';
    expect(await lost({ 'run-0': [asAgent('run-0')], 'run-1': [] }, agentRun)).to.equal(false);
    // Read by the person, before or in this run, it decides: nothing is approved on a guess.
    expect(await lost({ 'run-0': [reads('run-0', 'rec-board-plan')], 'run-1': [] }, agentRun)).to.equal(down);
    expect(await lost({ 'run-1': [reads('run-1', 'rec-board-plan')] }, run)).to.equal(down);
  });

  it('not the chat, for a run whose host chose the earlier turns its model was given', async () => {
    const journals = { 'run-0': [reads('run-0', 'rec-board-plan')] };
    const pinned = {
      ...run,
      requires: { features: ['pinned_history'] },
    } as unknown as HarnessRun;
    const check = checkOver(journals, { history: [complete] });
    expect(await check.lost(pinned)).to.equal(false);
    expect(await check.lost(run)).to.equal(true);
  });

  it('of the chat, only what the answers its model was given used, for a run that left some out', async () => {
    const journals = { 'run-0': [reads('run-0', 'rec-board-plan')] };
    const given = (sourcesGiven: object) =>
      ({
        ...run,
        requires: { features: ['pinned_history'] },
        historyWithheld: true,
        sourcesGiven: { complete: true, recordIds: [], ...sourcesGiven },
      }) as unknown as HarnessRun;
    const check = checkOver(journals, { history: [complete] });
    expect(await check.lost(given({}))).to.equal(false);
    expect(
      await check.lost(given({ recordIds: ['rec-board-plan'] })),
    ).to.equal(true);
    expect(await check.lost(given({ read: ['rec-board-plan'] }))).to.equal(
      true,
    );
  });
});

describe("a conversation grant reaches a person's other open runs", () => {
  const ASKED = {
    toolId: 'mail@gmail/send',
    key: `sha256:${'5'.repeat(64)}`,
    sensitivity: 'private' as const,
  };
  const BY = 'p_dana';

  /** Dana allows a call of `run-given` for the conversation; `run-other` is open too, with one covered ask. */
  const reached = async (
    lost: (run: HarnessRun) => Promise<boolean>,
    decision: 'approved' | 'denied' = 'approved',
  ) => {
    const copies: string[] = [];
    const answers: string[] = [];
    const here = <T>(runId: string, value: T): Map<string, T> =>
      new Map(runId === 'run-given' ? [['ix-given', value]] : []);
    const there = <T>(runId: string, value: T): Map<string, T> =>
      new Map(runId === 'run-other' ? [['ix-other', value]] : []);
    const reach = new ConversationGrantReach<undefined>(
      {
        grantState: (_org, runId) =>
          Promise.resolve({
            held: [],
            declined: [],
            given: here(runId, { ...ASKED, by: BY }),
            declinedHere: here(runId, { ...ASKED, by: BY }),
            openOffers: there(runId, ASKED),
            openAsks: there(runId, ASKED),
          }),
        openSessionRuns: () =>
          Promise.resolve(
            ['run-given', 'run-other'].map((runId) => ({ ...run, runId })),
          ),
      },
      {
        resolveAll: ({ interactionIds, decision: how }) => {
          answers.push(...interactionIds.map((id) => `${how} ${id}`));
          return Promise.resolve({} as never);
        },
      },
      {
        append: (batch) => {
          copies.push(batch.runId ?? '');
          return Promise.resolve({} as never);
        },
      },
      { prepare: (append) => Promise.resolve(append as never) },
      (work) => work(undefined),
      undefined,
      { lost },
    );
    await reach.reach({
      decision,
      orgId: 'org-1',
      sessionId: 'ses-1',
      runId: 'run-given',
      interactionIds: ['ix-given'],
      by: BY,
      channel: 'web',
      commandId: 'cmd-1',
    });
    return { copies, answers };
  };

  it('one built on what she lost gets no copy, which would let its later calls pass unasked, and keeps its ask', async () => {
    expect(
      await reached((other) => Promise.resolve(other.runId === 'run-other')),
    ).to.deep.equal({ copies: [], answers: [] });
  });

  it('nor does one whose access cannot be checked now', async () => {
    expect(
      await reached(() => Promise.reject(new Error('unavailable'))),
    ).to.deep.equal({ copies: [], answers: [] });
  });

  it('any other gets it as before, and a decline reaches every one', async () => {
    expect(await reached(() => Promise.resolve(false))).to.deep.equal({
      copies: ['run-other'],
      answers: ['approved ix-other'],
    });
    expect(await reached(() => Promise.resolve(true), 'denied')).to.deep.equal({
      copies: ['run-other'],
      answers: ['denied ix-other'],
    });
  });
});
