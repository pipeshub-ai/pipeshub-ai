/**
 * W-04: "Allow" runs nothing once the source is taken away. A held call is built on what its run's model was given:
 * the records its tools read and the earlier answers it saw. When it is approved, each of those is read again with the
 * run actor's access now, as the conversation's own view judges its asker's earlier answers: one they can no longer
 * open, one that no longer exists, or a check that cannot be made means the call never runs, whether the person
 * approves it on its card or a conversation grant of theirs would answer it. A live item read with their own sign-in,
 * and an earlier run with no label, are not held against them. A denial is never held back.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { ApprovalSourceCheck } from '../../../src/modules/agent-harness/application/approval-source-check';
import { ConversationGrantReach } from '../../../src/modules/agent-harness/application/conversation-grant-reach';
import { ExecutionService } from '../../../src/modules/agent-harness/application/execution-service';
import { InteractionService } from '../../../src/modules/agent-harness/application/interaction-service';
import {
  DecideInteraction,
  SessionInteractionService,
} from '../../../src/modules/agent-harness/application/session-interactions';
import { InMemoryApproverDirectory } from '../../../src/modules/agent-harness/adapters/in-memory-interactions';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { HarnessDecisionRefusedError } from '../../../src/modules/agent-harness/domain/errors';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { MAX_SOURCES_READ } from '../../../src/modules/agent-harness/domain/sources-read';
import {
  CheckedSource,
  sourceKey,
} from '../../../src/modules/agent-harness/projection/citation-source';

const DANA = 'Bearer dana';
const RECORD: CheckedSource = {
  kind: 'indexed',
  recordId: 'rec-board-minutes',
};
const EARLIER: CheckedSource = {
  kind: 'indexed',
  recordId: 'rec-earlier-answer-source',
};

/** A citations event of `runId` carrying the labels of an agent-written skill or a recalled memory it loaded. */
const skillLoaded = (runId: string, label: unknown) => ({
  type: 'x.pipeshub.citations.recorded',
  runId,
  data: { skillLabels: [{ skill: 'quarterly-notes', label }] },
});
/** The memories `runId` was given before its model ran (pinned at the pre-run), each with its label. */
const memoriesGiven = (runId: string, ...labels: unknown[]) => ({
  type: 'x.pipeshub.memory.recalled',
  runId,
  data: {
    entries: labels.map((label, i) => ({
      memoryId: `mem-${i}`,
      scope: 'user',
      kind: 'fact',
      label,
    })),
    chars: 120,
    truncated: false,
  },
});
/** The claim subject of a child whose parent pinned `inheritedLabel` on it. */
const inheriting = (inheritedLabel: unknown) => ({
  pinned: { spec: { extensions: { 'x.pipeshub': { inheritedLabel } } } },
});

type Used = {
  sources: CheckedSource[];
  complete: boolean;
  truncated?: boolean;
};
const named = (...sources: CheckedSource[]): Used => ({
  sources,
  complete: true,
});

const run = {
  orgId: 'org-1',
  sessionId: 'ses-1',
  runId: 'run-1',
  actorId: 'dana',
  harnessMajor: 2,
  status: 'waiting',
} as unknown as HarnessRun;

const approve: DecideInteraction = {
  orgId: 'org-1',
  actorId: 'dana',
  sessionId: 'ses-1',
  runId: 'run-1',
  interactionId: 'ix.approve.send_email.0',
  decision: 'approved',
  idempotencyKey: 'k-1',
  channel: 'web',
  authorization: DANA,
};

function serviceWith(
  used: Used | Error | (() => Promise<Used>),
  access: InMemoryRecordReadAccess,
  /** The receipt a decision already committed left; absent, none. */
  prior: unknown = null,
) {
  const control = sinon.stub().callsFake(async () => ({
    commandId: 'c',
    run,
    firstEventSeq: 1,
    lastEventSeq: 1,
  }));
  const executions = {
    get: sinon.stub().resolves(run),
    controlReceipt: sinon.stub().resolves(prior),
    control,
    notApprovableAsks: sinon.stub().resolves(new Map()),
    sourcesUsed:
      typeof used === 'function'
        ? sinon.stub().callsFake(used)
        : used instanceof Error
          ? sinon.stub().rejects(used)
          : sinon.stub().resolves(used),
  };
  const service = new SessionInteractionService({
    executions: executions as never,
    interactions: new InteractionService(executions as never),
    sessions: {
      findStreamAccess: sinon.stub().resolves({ audience: 'owner' }),
    } as never,
    roles: { roleOf: sinon.stub().resolves('owner') },
    approvers: new InMemoryApproverDirectory(new Map(), new Map()),
    sources: new ApprovalSourceCheck(executions as never, access),
  });
  return { service, control };
}

const refusal = async (pending: Promise<unknown>): Promise<string | null> => {
  try {
    await pending;
    return null;
  } catch (error) {
    expect(error).to.be.instanceOf(HarnessDecisionRefusedError);
    return (error as HarnessDecisionRefusedError).code;
  }
};

/** Answers every source as `status`, as the authority would for records it does not find. */
const answering = (status: 'unresolved' | 'readable') => ({
  decide: async (query: { sources: readonly CheckedSource[] }) =>
    new Map(query.sources.map((source) => [sourceKey(source), status])),
});

describe('W-04: an approval runs nothing once a source its run used is taken away', () => {
  it('Dana approves a call whose run read a record she has since lost: refused, and the call never runs', async () => {
    const access = new InMemoryRecordReadAccess().grant(DANA, RECORD.recordId);
    access.revoke(DANA, RECORD.recordId);
    const { service, control } = serviceWith(named(RECORD), access);
    expect(await refusal(service.decide(approve))).to.equal('ACCESS_LOST');
    expect(control.called).to.equal(false);
    expect(access.queries).to.deep.equal([
      { authorization: DANA, sources: [RECORD] },
    ]);
  });

  it('a call built on an earlier answer whose source she has lost is refused the same way', async () => {
    const access = new InMemoryRecordReadAccess().grant(DANA, RECORD.recordId);
    const { service, control } = serviceWith(named(RECORD, EARLIER), access);
    expect(await refusal(service.decide(approve))).to.equal('ACCESS_LOST');
    expect(control.called).to.equal(false);
  });

  it('"Allow all" is refused as a whole, so none of the batch runs', async () => {
    const { service, control } = serviceWith(
      named(RECORD),
      new InMemoryRecordReadAccess(),
    );
    // `decideAll` takes the ids as a list: the single id of `approve` is replaced, not kept.
    const rest: Omit<typeof approve, 'interactionId'> & {
      interactionId?: string;
    } = { ...approve };
    delete rest.interactionId;
    expect(
      await refusal(
        service.decideAll({
          ...rest,
          interactionIds: ['ix.approve.a', 'ix.approve.b'],
          idempotencyKey: 'k-all',
        }),
      ),
    ).to.equal('ACCESS_LOST');
    expect(control.called).to.equal(false);
  });

  it('a retry of an approval that already committed gets its receipt back, not a refusal; nothing runs again', async () => {
    const committed = {
      commandId: 'c',
      run,
      firstEventSeq: 1,
      lastEventSeq: 1,
    };
    const access = new InMemoryRecordReadAccess().grant(DANA, RECORD.recordId);
    access.revoke(DANA, RECORD.recordId);
    const { service, control } = serviceWith(named(RECORD), access, committed);
    const decided = await service.decide(approve);
    expect(decided.receipt).to.deep.equal(committed);
    expect(control.called).to.equal(false);
    // A decision that never committed is still checked.
    const fresh = serviceWith(named(RECORD), access);
    expect(await refusal(fresh.service.decide(approve))).to.equal(
      'ACCESS_LOST',
    );
  });

  it('fails closed: the authority down or silent, or the run unreadable', async () => {
    const down = new InMemoryRecordReadAccess().grant(DANA, RECORD.recordId);
    down.failWith = 'unavailable';
    const silent = new InMemoryRecordReadAccess().grant(DANA, RECORD.recordId);
    silent.dropAnswers = true;
    const fine = () =>
      new InMemoryRecordReadAccess().grant(DANA, RECORD.recordId);
    for (const [used, access] of [
      [named(RECORD), down],
      [named(RECORD), silent],
      [new Error('journal unavailable'), fine()],
    ] as const) {
      const { service, control } = serviceWith(used as Used | Error, access);
      expect(await refusal(service.decide(approve))).to.equal('ACCESS_LOST');
      expect(control.called).to.equal(false);
    }
  });

  it('controls: a source she can still open, or a run that used none, runs on her approval; a denial is never checked', async () => {
    const readable = serviceWith(
      named(RECORD),
      new InMemoryRecordReadAccess().grant(DANA, RECORD.recordId),
    );
    await readable.service.decide(approve);
    expect(readable.control.calledOnce).to.equal(true);
    const none = new InMemoryRecordReadAccess();
    const nothingUsed = serviceWith(named(), none);
    await nothingUsed.service.decide(approve);
    expect(nothingUsed.control.calledOnce).to.equal(true);
    expect(none.queries).to.deep.equal([]);
    const lost = new InMemoryRecordReadAccess();
    const declining = serviceWith(named(RECORD), lost);
    await declining.service.decide({
      ...approve,
      decision: 'denied',
      idempotencyKey: 'k-deny',
    });
    expect(declining.control.calledOnce).to.equal(true);
    expect(lost.queries).to.deep.equal([]);
  });
});

describe('W-04: the check itself (ApprovalSourceCheck)', () => {
  const used = (value: Used) => ({
    sourcesUsed: async () => ({ truncated: false, ...value }),
  });

  it('checks as the run actor: their own credential when they decide, else one minted for them, never a third party', async () => {
    const access = new InMemoryRecordReadAccess().grant(
      'Bearer minted-dana',
      RECORD.recordId,
    );
    const authorize = sinon
      .stub()
      .resolves({ authorization: 'Bearer minted-dana' });
    const check = new ApprovalSourceCheck(used(named(RECORD)), access, {
      authorize,
    });
    expect(await check.lost(run)).to.equal(null);
    expect(authorize.firstCall.args.slice(0, 2)).to.deep.equal([
      'org-1',
      'dana',
    ]);
    access.revoke('Bearer minted-dana', RECORD.recordId);
    expect(await check.lost(run)).to.equal('denied');
    expect(await check.lost(run, DANA)).to.equal('denied');
    expect(access.queries.map((query) => query.authorization)).to.deep.equal([
      'Bearer minted-dana',
      'Bearer minted-dana',
      DANA,
    ]);
  });

  it('with no credential to check with (none minted, or the actor refused one), the source is unconfirmed', async () => {
    const access = new InMemoryRecordReadAccess().grant(DANA, RECORD.recordId);
    expect(
      await new ApprovalSourceCheck(used(named(RECORD)), access).lost(run),
    ).to.equal('unchecked');
    const refused = {
      authorize: sinon.stub().resolves({ refused: 'actor_inactive' }),
    };
    expect(
      await new ApprovalSourceCheck(
        used(named(RECORD)),
        access,
        refused as never,
      ).lost(run),
    ).to.equal('unchecked');
  });

  it('a record that no longer exists stops the call; a live item no check can place does not', async () => {
    const deleted: CheckedSource = { kind: 'indexed', recordId: 'rec-gone' };
    const gone = new InMemoryRecordReadAccess().missing(deleted.recordId);
    expect(
      await new ApprovalSourceCheck(used(named(deleted)), gone).lost(run, DANA),
    ).to.equal('denied');
    expect(
      await new ApprovalSourceCheck(
        used(named(deleted)),
        answering('unresolved'),
      ).lost(run, DANA),
    ).to.equal('gone');
    const live: CheckedSource = {
      kind: 'live',
      connector: 'JIRA',
      externalRecordId: 'PROJ-7',
    };
    expect(
      await new ApprovalSourceCheck(
        used(named(live)),
        answering('unresolved'),
      ).lost(run, DANA),
    ).to.equal(null);
    const copied = new InMemoryRecordReadAccess()
      .indexCopy('JIRA', 'PROJ-7', 'rec-proj-7')
      .grant(DANA, 'rec-proj-7');
    expect(
      await new ApprovalSourceCheck(used(named(live)), copied).lost(run, DANA),
    ).to.equal(null);
    copied.revoke(DANA, 'rec-proj-7');
    expect(
      await new ApprovalSourceCheck(used(named(live)), copied).lost(run, DANA),
    ).to.equal('denied');
  });

  it('a run whose tools read more records than are kept is unconfirmed, though every one named is readable', async () => {
    const check = new ApprovalSourceCheck(
      {
        sourcesUsed: async () => ({
          sources: [RECORD],
          complete: false,
          truncated: true,
        }),
      },
      answering('readable') as never,
    );
    expect(await check.lost(run, DANA)).to.equal('unchecked');
  });

  it('a label that names nothing (complete or not) needs no credential and refuses nothing', async () => {
    const access = new InMemoryRecordReadAccess();
    expect(
      await new ApprovalSourceCheck(
        used({ sources: [], complete: false }),
        access,
      ).lost(run),
    ).to.equal(null);
    expect(access.queries).to.deep.equal([]);
  });
});

describe('W-04: what a run used (ExecutionService.sourcesUsed)', () => {
  const executionsWith = (
    events: Record<string, unknown[]>,
    labels: unknown[],
    subjects: Record<string, unknown> = {},
  ): ExecutionService =>
    Object.assign(Object.create(ExecutionService.prototype), {
      runJournal: {
        read: async (_org: string, runId: string) => events[runId] ?? [],
      },
      store: {
        historyLabels: async () => labels,
        readClaimSubject: async (_org: string, runId: string) =>
          subjects[runId] ?? null,
      },
    }) as ExecutionService;
  const citations = (runId: string, knownRecordIds: string[]) => ({
    type: 'x.pipeshub.citations.recorded',
    runId,
    data: { knownRecordIds },
  });

  it('the records its tools and its children read, and the sources of the answers its model saw', async () => {
    const used = await executionsWith(
      {
        'run-1': [
          citations('run-1', [RECORD.recordId]),
          {
            type: 'child.spawned',
            runId: 'run-1',
            data: { childRunId: 'run-child' },
          },
        ],
        'run-child': [citations('run-child', ['rec-child'])],
      },
      [{ complete: true, sources: [EARLIER] }],
    ).sourcesUsed(run);
    expect(used.complete).to.equal(true);
    expect(used.sources).to.have.deep.members([
      RECORD,
      { kind: 'indexed', recordId: 'rec-child' },
      EARLIER,
    ]);
    expect(used.sources).to.have.length(3);
  });

  it('leaves out a live item its own tools read (their own sign-in), and says when a label it saw is missing or incomplete', async () => {
    const live = await executionsWith(
      { 'run-1': [citations('run-1', [RECORD.recordId, 'live:tmp-1'])] },
      [],
    ).sourcesUsed(run);
    expect(live).to.deep.equal({
      sources: [RECORD],
      complete: true,
      truncated: false,
    });
    for (const label of [null, { complete: false, sources: [EARLIER] }]) {
      const seen = await executionsWith({ 'run-1': [] }, [label]).sourcesUsed(
        run,
      );
      expect(seen.complete).to.equal(false);
    }
    expect(
      await executionsWith({ 'run-1': [] }, []).sourcesUsed(run),
    ).to.deep.equal({ sources: [], complete: true, truncated: false });
  });

  it('says when its tools read more records than are kept (the rest are never named); an incomplete label does not', async () => {
    const many = Array.from(
      { length: MAX_SOURCES_READ + 1 },
      (_, i) => `rec-${String(i).padStart(5, '0')}`,
    );
    const cut = await executionsWith(
      { 'run-1': [citations('run-1', many)] },
      [],
    ).sourcesUsed(run);
    expect(cut.truncated).to.equal(true);
    expect(cut.sources).to.have.length(MAX_SOURCES_READ);
    const label = await executionsWith(
      { 'run-1': [citations('run-1', [RECORD.recordId])] },
      [{ complete: false, sources: [EARLIER] }],
    ).sourcesUsed(run);
    expect(label).to.include({ complete: false, truncated: false });
  });

  it("names what an agent-written skill or a recalled memory it loaded was built on (skillLabels), its children's too, incomplete or not", async () => {
    const used = await executionsWith(
      {
        'run-1': [
          skillLoaded('run-1', { complete: true, sources: [RECORD] }),
          {
            type: 'child.spawned',
            runId: 'run-1',
            data: { childRunId: 'run-child' },
          },
        ],
        'run-child': [
          skillLoaded('run-child', { complete: false, sources: [EARLIER] }),
        ],
      },
      [],
    ).sourcesUsed(run);
    expect(used.sources).to.have.deep.members([RECORD, EARLIER]);
    expect(used).to.include({ complete: false, truncated: false });
  });

  it('a skillLabels entry whose label cannot be read leaves the run unconfirmed', async () => {
    const used = await executionsWith(
      { 'run-1': [skillLoaded('run-1', { sources: 'not a label' })] },
      [],
    ).sourcesUsed(run);
    expect(used.truncated).to.equal(true);
  });

  it("names what the memories it was given before its model ran were built on (memory.recalled), its children's too, incomplete or not", async () => {
    const used = await executionsWith(
      {
        'run-1': [
          memoriesGiven('run-1', { complete: true, sources: [RECORD] }),
          {
            type: 'child.spawned',
            runId: 'run-1',
            data: { childRunId: 'run-child' },
          },
        ],
        'run-child': [
          memoriesGiven('run-child', { complete: false, sources: [EARLIER] }),
        ],
      },
      [],
    ).sourcesUsed(run);
    expect(used.sources).to.have.deep.members([RECORD, EARLIER]);
    expect(used).to.include({ complete: false, truncated: false });
  });

  it("a recalled memory whose label cannot be read leaves the run unconfirmed; the event's own truncated flag does not", async () => {
    const unread = await executionsWith(
      { 'run-1': [memoriesGiven('run-1', { sources: 'not a label' })] },
      [],
    ).sourcesUsed(run);
    expect(unread.truncated).to.equal(true);
    const noEntries = await executionsWith(
      {
        'run-1': [
          {
            type: 'x.pipeshub.memory.recalled',
            runId: 'run-1',
            data: { chars: 0 },
          },
        ],
      },
      [],
    ).sourcesUsed(run);
    expect(noEntries.truncated).to.equal(true);
    const shortened = memoriesGiven('run-1', {
      complete: true,
      sources: [RECORD],
    });
    shortened.data.truncated = true;
    const cut = await executionsWith({ 'run-1': [shortened] }, []).sourcesUsed(
      run,
    );
    expect(cut).to.deep.equal({
      sources: [RECORD],
      complete: true,
      truncated: false,
    });
  });

  it('a child names what its parent handed it (its pinned inheritedLabel), incomplete or not; one that cannot be read leaves it unconfirmed', async () => {
    const inherited = await executionsWith({ 'run-1': [] }, [], {
      'run-1': inheriting({ complete: false, sources: [RECORD] }),
    }).sourcesUsed(run);
    expect(inherited).to.deep.equal({
      sources: [RECORD],
      complete: false,
      truncated: false,
    });
    const unread = await executionsWith({ 'run-1': [] }, [], {
      'run-1': inheriting({ sources: 'not a label' }),
    }).sourcesUsed(run);
    expect(unread.truncated).to.equal(true);
  });
});

describe('W-04: the usual approvals still run while access holds', () => {
  const journal =
    (
      events: Record<string, unknown[]>,
      labels: unknown[],
      subjects: Record<string, unknown> = {},
    ) =>
    () =>
      (
        Object.assign(Object.create(ExecutionService.prototype), {
          runJournal: {
            read: async (_org: string, runId: string) => events[runId] ?? [],
          },
          store: {
            historyLabels: async () => labels,
            readClaimSubject: async (_org: string, runId: string) =>
              subjects[runId] ?? null,
          },
        }) as ExecutionService
      ).sourcesUsed(run);
  const read = (ids: string[]) => ({
    type: 'x.pipeshub.citations.recorded',
    runId: 'run-1',
    data: { knownRecordIds: ids },
  });

  it('a run reads a Jira issue live, then asks to write: it runs on her approval with nothing to refuse', async () => {
    const access = new InMemoryRecordReadAccess();
    const { service, control } = serviceWith(
      journal({ 'run-1': [read(['live:jira-PROJ-7'])] }, []),
      access,
    );
    await service.decide(approve);
    expect(control.calledOnce).to.equal(true);
    expect(access.queries).to.deep.equal([]);
  });

  it('an earlier run read the issue live (named on its label): it runs while she can open it, and not once she cannot', async () => {
    const live: CheckedSource = {
      kind: 'live',
      connector: 'JIRA',
      externalRecordId: 'PROJ-7',
    };
    const access = new InMemoryRecordReadAccess()
      .indexCopy('JIRA', 'PROJ-7', 'rec-proj-7')
      .grant(DANA, 'rec-proj-7');
    const used = journal({ 'run-1': [read(['live:jira-PROJ-7'])] }, [
      { complete: true, sources: [live] },
    ]);
    const intact = serviceWith(used, access);
    await intact.service.decide(approve);
    expect(intact.control.calledOnce).to.equal(true);
    access.revoke(DANA, 'rec-proj-7');
    const lost = serviceWith(used, access);
    expect(
      await refusal(lost.service.decide({ ...approve, idempotencyKey: 'k-2' })),
    ).to.equal('ACCESS_LOST');
    expect(lost.control.called).to.equal(false);
  });

  it('an old conversation whose earlier run has no label: it runs while what this run read is readable, and not once it is lost', async () => {
    const access = new InMemoryRecordReadAccess().grant(DANA, RECORD.recordId);
    const used = journal({ 'run-1': [read([RECORD.recordId])] }, [null]);
    const intact = serviceWith(used, access);
    await intact.service.decide(approve);
    expect(intact.control.calledOnce).to.equal(true);
    access.revoke(DANA, RECORD.recordId);
    const lost = serviceWith(used, access);
    expect(
      await refusal(lost.service.decide({ ...approve, idempotencyKey: 'k-2' })),
    ).to.equal('ACCESS_LOST');
    expect(lost.control.called).to.equal(false);
  });

  for (const [how, used] of [
    [
      'it loaded a skill an agent wrote from it (skillLabels)',
      journal(
        {
          'run-1': [
            skillLoaded('run-1', { complete: true, sources: [RECORD] }),
          ],
        },
        [],
      ),
    ],
    [
      'it was given a memory built on it before its model ran (memory.recalled)',
      journal(
        {
          'run-1': [
            memoriesGiven('run-1', { complete: true, sources: [RECORD] }),
          ],
        },
        [],
      ),
    ],
    [
      'its parent handed it what it read (a child, its pinned inheritedLabel)',
      journal({ 'run-1': [] }, [], {
        'run-1': inheriting({ complete: true, sources: [RECORD] }),
      }),
    ],
  ] as const) {
    it(`a run that read nothing itself but ${how}: it runs while she can open the record, and not once she cannot`, async () => {
      const access = new InMemoryRecordReadAccess().grant(
        DANA,
        RECORD.recordId,
      );
      const intact = serviceWith(used, access);
      await intact.service.decide(approve);
      expect(intact.control.calledOnce).to.equal(true);
      access.revoke(DANA, RECORD.recordId);
      const lost = serviceWith(used, access);
      expect(
        await refusal(
          lost.service.decide({ ...approve, idempotencyKey: 'k-2' }),
        ),
      ).to.equal('ACCESS_LOST');
      expect(lost.control.called).to.equal(false);
    });
  }

  it('an incomplete earlier label still has what it names checked', async () => {
    const access = new InMemoryRecordReadAccess().grant(DANA, EARLIER.recordId);
    const used = journal({ 'run-1': [] }, [
      { complete: false, sources: [EARLIER] },
    ]);
    const intact = serviceWith(used, access);
    await intact.service.decide(approve);
    expect(intact.control.calledOnce).to.equal(true);
    access.revoke(DANA, EARLIER.recordId);
    const lost = serviceWith(used, access);
    expect(
      await refusal(lost.service.decide({ ...approve, idempotencyKey: 'k-2' })),
    ).to.equal('ACCESS_LOST');
  });
});

describe('W-04: a conversation grant never answers an ask whose run used a lost source', () => {
  const ASKED = {
    toolId: 'mail@gmail/send',
    key: `sha256:${'5'.repeat(64)}`,
    sensitivity: 'private' as const,
  };
  const BY = 'p_dana';

  function reachWith(check: Pick<ApprovalSourceCheck, 'lost'>) {
    const resolved: string[][] = [];
    const reach = new ConversationGrantReach<undefined>(
      {
        grantState: async (_org: string, runId: string) => ({
          held: [{ ...ASKED, by: BY }],
          openOffers:
            runId === 'run-other' ? new Map([['ix-other', ASKED]]) : new Map(),
          given:
            runId === 'run-given'
              ? new Map([['ix-given', { ...ASKED, by: BY }]])
              : new Map(),
          declined: [],
          openAsks: new Map(),
          declinedHere: new Map(),
        }),
        openSessionRuns: async () =>
          [
            {
              orgId: 'org-1',
              sessionId: 'ses-1',
              runId: 'run-given',
              status: 'running',
              actorId: 'dana',
            },
            {
              orgId: 'org-1',
              sessionId: 'ses-1',
              runId: 'run-other',
              status: 'running',
              actorId: 'dana',
            },
          ] as unknown as HarnessRun[],
      },
      {
        resolveAll: async (command: { interactionIds: readonly string[] }) => {
          resolved.push([...command.interactionIds]);
          return {} as never;
        },
      },
      {
        append: async () => ({
          streamId: 's',
          firstSeq: 2,
          lastSeq: 2,
          ts: '',
        }),
        lastSeq: async (_org: string, streams: readonly string[]) =>
          Object.fromEntries(streams.map((stream) => [stream, 1])),
      } as never,
      { prepare: async (append: never) => append as never },
      async (work) => work(undefined),
      undefined,
      check,
    );
    return { reach, resolved };
  }

  const given = {
    orgId: 'org-1',
    sessionId: 'ses-1',
    runId: 'run-given',
    interactionIds: ['ix-given'],
    by: BY,
    channel: 'web' as const,
    commandId: 'cmd-1',
  };

  it('Dana allows a call for the conversation; her other run, built on a record she has lost, keeps its ask', async () => {
    const { reach, resolved } = reachWith({
      lost: async (r) => (r.runId === 'run-other' ? 'denied' : null),
    });
    const reached = await reach.reach(given);
    expect(reached.answered).to.equal(0);
    expect(resolved).to.deep.equal([]);
  });

  it('an ask raised later is not answered by her grant either', async () => {
    const { reach, resolved } = reachWith({ lost: async () => 'unchecked' });
    const other = {
      orgId: 'org-1',
      sessionId: 'ses-1',
      runId: 'run-other',
      actorId: 'dana',
    } as unknown as HarnessRun;
    expect(await reach.answerHeld(other, ['ix-other'], 'cmd-held')).to.equal(0);
    expect(resolved).to.deep.equal([]);
  });

  /** Her other run holds no copy of the grant yet and has no open ask: the grant is only copied to it. */
  function copyWith(
    check: Pick<ApprovalSourceCheck, 'lost'>,
    /** Where the other run's stream is now; it moves when the run records something. */
    streamAt: () => number = () => 1,
    /** Where the copy's append lands: right after where the stream is, unless another append took the counter first. */
    landsAt: () => number = () => streamAt() + 1,
  ) {
    const appended: unknown[] = [];
    const reach = new ConversationGrantReach<undefined>(
      {
        grantState: async (_org: string, runId: string) => ({
          held: runId === 'run-given' ? [{ ...ASKED, by: BY }] : [],
          openOffers: new Map(),
          given:
            runId === 'run-given'
              ? new Map([['ix-given', { ...ASKED, by: BY }]])
              : new Map(),
          declined: [],
          openAsks: new Map(),
          declinedHere: new Map(),
        }),
        openSessionRuns: async () =>
          ['run-given', 'run-other'].map((runId) => ({
            orgId: 'org-1',
            sessionId: 'ses-1',
            runId,
            status: 'running',
            actorId: 'dana',
          })) as unknown as HarnessRun[],
      },
      { resolveAll: async () => ({}) as never },
      {
        append: async (append: unknown) => {
          appended.push(append);
          const firstSeq = landsAt();
          return { streamId: 's', firstSeq, lastSeq: firstSeq, ts: '' };
        },
        lastSeq: async (_org: string, streams: readonly string[]) =>
          Object.fromEntries(streams.map((stream) => [stream, streamAt()])),
      } as never,
      { prepare: async (append: never) => append as never },
      // A unit that throws writes nothing.
      async (work) => {
        const before = appended.length;
        try {
          return await work(undefined);
        } catch (error) {
          appended.length = before;
          throw error;
        }
      },
      undefined,
      check,
    );
    return { reach, appended };
  }

  it('her grant is never copied to her other run built on a record she has lost: its later calls would pass unasked', async () => {
    const { reach, appended } = copyWith({
      lost: async (r) => (r.runId === 'run-other' ? 'denied' : null),
    });
    const reached = await reach.reach(given);
    expect(reached.shared).to.equal(0);
    expect(appended).to.deep.equal([]);
  });

  it('a source her other run records while the check runs, and she loses before the copy is written, keeps the copy from it', async () => {
    let at = 5;
    let loss: 'denied' | null = null;
    const { reach, appended } = copyWith(
      {
        lost: async (r) => {
          if (r.runId !== 'run-other') return null;
          // The check reads the run as it was; meanwhile it records a source, and she loses it.
          const seen = loss;
          at += 1;
          loss = 'denied';
          return seen;
        },
      },
      () => at,
    );
    const reached = await reach.reach(given);
    expect(reached.shared).to.equal(0);
    expect(appended).to.deep.equal([]);
  });

  it('a source her other run commits after the copy read where its stream stood (no lock on Postgres) keeps the copy from it', async () => {
    // The read in the copy's unit still shows the checked position, but another append took the stream counter
    // first, so the copy would land past it: on every try, until the copy is withheld.
    let tries = 0;
    const { reach, appended } = copyWith(
      { lost: async () => null },
      () => 5,
      () => {
        tries += 1;
        return 7;
      },
    );
    const reached = await reach.reach(given);
    expect(reached.shared).to.equal(0);
    expect(appended).to.deep.equal([]);
    expect(tries).to.equal(3);
  });

  it('control: a run that moves on while its check runs, every source still readable, is checked again and gets the copy', async () => {
    let at = 5;
    let checks = 0;
    const { reach, appended } = copyWith(
      {
        lost: async (r) => {
          if (r.runId === 'run-other' && checks++ === 0) at += 1;
          return null;
        },
      },
      () => at,
    );
    const reached = await reach.reach(given);
    expect(reached.shared).to.equal(1);
    expect(appended).to.have.length(1);
    expect(checks).to.equal(2);
  });

  it('control: with every source readable the grant is copied to her other run as before', async () => {
    const { reach, appended } = copyWith({ lost: async () => null });
    const reached = await reach.reach(given);
    expect(reached.shared).to.equal(1);
    expect(appended).to.have.length(1);
  });

  it('control: with every source readable the grant answers it as before', async () => {
    const { reach, resolved } = reachWith({ lost: async () => null });
    const reached = await reach.reach(given);
    expect(reached.answered).to.equal(1);
    expect(resolved).to.deep.equal([['ix-other']]);
  });
});
