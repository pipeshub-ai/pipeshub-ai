/**
 * An approval grants no access its person has since lost (`ApprovalSourceCheck`), on every store: a run reads, holds a
 * call, and the person's decision goes through the real decision path to the real journal. Runs in memory
 * (`approval-source-check.test.ts`), on MongoDB (`approval-source-check.mongo.itest.ts`) and on PostgreSQL
 * (`approval-source-check.pg.itest.ts`). What the record authorization answers is the test's to say.
 */
import { expect } from 'chai';
import { randomUUID } from 'crypto';
import { Types } from 'mongoose';
import { InMemoryApproverDirectory } from '../../../../src/modules/agent-harness/adapters/in-memory-interactions';
import { ApprovalSourceCheck } from '../../../../src/modules/agent-harness/application/approval-source-check';
import { ConversationGrantReach } from '../../../../src/modules/agent-harness/application/conversation-grant-reach';
import { InteractionService } from '../../../../src/modules/agent-harness/application/interaction-service';
import { JournalService } from '../../../../src/modules/agent-harness/application/journal-service';
import { SessionInteractionService } from '../../../../src/modules/agent-harness/application/session-interactions';
import { SharedCitationService } from '../../../../src/modules/agent-harness/application/shared-citations';
import {
  HarnessDecisionRefusedError,
  HarnessUnavailableError,
} from '../../../../src/modules/agent-harness/domain/errors';
import type {
  HarnessRun,
  RunTransition,
  StoreClock,
} from '../../../../src/modules/agent-harness/domain/execution';
import type { JournalEventInput } from '../../../../src/modules/agent-harness/domain/journal';
import type { TurnLabel } from '../../../../src/modules/agent-harness/domain/turn-labels';
import type { JournalRecordIndex } from '../../../../src/modules/agent-harness/ports/journal-record-index';
import type { JournalStore } from '../../../../src/modules/agent-harness/ports/journal-store';
import {
  RecordAccessUnavailableError,
  type RecordReadAccess,
  type SourceReadQuery,
  type SourceStatus,
} from '../../../../src/modules/agent-harness/ports/record-access';
import {
  sourceKey,
  type CheckedSource,
} from '../../../../src/modules/agent-harness/projection/citation-source';
import { testCipher } from './data-protection';
import {
  ContractBackend,
  ContractClock,
  ContractHarness,
  contractClock,
  createContractHarness,
} from './execution-store-contract';
import { workerEvent } from './journal-fixtures';
import { HARNESS_ENABLED } from './rollout';

export interface ApprovalBackend<Tx> extends ContractBackend {
  journal: JournalStore<Tx>;
  /** Written by the journal's appends, as the app composes it. */
  index: JournalRecordIndex<Tx>;
  transact<T>(work: (tx: Tx) => Promise<T>, orgId: string): Promise<T>;
}

const PLAN = 'rec-board-plan';
const PRICES = 'rec-price-list';
const FOLDER = 'group-finance-folder';
const indexed = (recordId: string): CheckedSource => ({
  kind: 'indexed',
  recordId,
});

/** What a search or a fetch of these records journals; `more` adds or replaces fields. */
export const read = (
  recordIds: readonly string[],
  more: Record<string, unknown> = {},
): JournalEventInput =>
  workerEvent(
    'x.pipeshub.citations.recorded',
    {
      records: Object.fromEntries(
        recordIds.map((id) => [`content-${id}`, { id, connector: 'KB' }]),
      ),
      knownRecordIds: [...recordIds],
      knownRecordNames: recordIds.map((id) => ({ id, name: `Name of ${id}` })),
      ...more,
    },
    { critical: false },
  );

const answered = (label?: TurnLabel): JournalEventInput =>
  workerEvent(
    'x.pipeshub.answer.finalized',
    {
      outcome: 'answered',
      answer: 'Done.',
      partTexts: ['Done.'],
      citations: [],
      confidence: null,
      ...(label !== undefined ? { label } : {}),
    },
    { critical: false },
  );

/** What the record authorization answers: a source is readable while `open` holds it. */
class Authority implements RecordReadAccess {
  readonly open = new Set<string>();
  readonly asked: SourceReadQuery[] = [];
  down = false;

  give(...sources: CheckedSource[]): void {
    for (const source of sources) this.open.add(sourceKey(source));
  }

  take(...sources: CheckedSource[]): void {
    for (const source of sources) this.open.delete(sourceKey(source));
  }

  decide(query: SourceReadQuery): Promise<ReadonlyMap<string, SourceStatus>> {
    this.asked.push(query);
    if (this.down)
      return Promise.reject(
        new RecordAccessUnavailableError('unavailable', 'injected'),
      );
    return Promise.resolve(
      new Map(
        query.sources.map((source) => [
          sourceKey(source),
          this.open.has(sourceKey(source)) ? 'readable' : 'denied',
        ]),
      ),
    );
  }
}

export function describeApprovalSourceCheckContract<Tx>(
  name: string,
  createBackend: (clock: StoreClock) => ApprovalBackend<Tx>,
): void {
  describe(`an approval runs nothing once its person lost what it was built on: ${name}`, function () {
    this.timeout(60_000);
    let clock: ContractClock;
    let backend: ApprovalBackend<Tx>;
    let h: ContractHarness;
    let authority: Authority;
    /** The person's account can sign in. */
    let active: boolean;
    let service: SessionInteractionService;
    let dana: string;
    let orgId: string;

    beforeEach(async () => {
      clock = contractClock();
      backend = createBackend(clock);
      await backend.reset?.();
      h = createContractHarness(backend, clock);
      h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
      orgId = new Types.ObjectId().toString();
      dana = new Types.ObjectId().toString();
      authority = new Authority();
      active = true;
      const sources = new ApprovalSourceCheck({
        executions: h.service,
        runs: backend.executionStore,
        held: backend.index,
        access: new SharedCitationService(authority),
        actors: {
          authorize: (_org, actorId) =>
            Promise.resolve(
              active
                ? { authorization: `Bearer ${actorId}` }
                : { refused: 'actor_disabled' as const },
            ),
        },
      });
      const interactions = new InteractionService(h.service);
      service = new SessionInteractionService({
        executions: h.service,
        interactions,
        sources,
        grants: new ConversationGrantReach<Tx>(
          h.service,
          interactions,
          backend.journal,
          new JournalService(backend.payloads, testCipher()),
          (work) => backend.transact(work, orgId),
          undefined,
          sources,
        ),
        sessions: {
          findStreamAccess: () => Promise.resolve({ audience: 'owner' }),
        } as never,
        roles: { roleOf: () => Promise.resolve('owner') },
        approvers: new InMemoryApproverDirectory(
          new Map([[orgId, new Set(['approver-1'])]]),
        ),
      });
    });

    let commits = 0;
    const commit = (
      run: HarnessRun,
      events: JournalEventInput[],
      transition?: RunTransition,
    ) =>
      h.service.commit({
        commandId: `${run.runId}:${String((commits += 1))}`,
        orgId: run.orgId,
        runId: run.runId,
        workerId: 'worker-a',
        attemptId: 'attempt-worker-a',
        fence: run.fence,
        events,
        legacyEvents: [],
        ...(transition !== undefined ? { transition } : {}),
        outbox: [],
      });
    const start = async (
      sessionId?: string,
      agentKey?: string,
    ): Promise<HarnessRun> => {
      clock.set(clock.now() + 1);
      const { run } = await h.admit({
        orgId,
        actorId: dana,
        ...(sessionId !== undefined ? { sessionId } : {}),
        ...(agentKey !== undefined ? { agentKey } : {}),
        authorization: 'Bearer dana',
      });
      return h.claim(run);
    };
    /** A turn that read and answered; its answer carries `label`. */
    const turn = async (
      events: JournalEventInput[],
      label: TurnLabel | undefined,
      sessionId?: string,
      agentKey?: string,
    ): Promise<HarnessRun> => {
      const run = await start(sessionId, agentKey);
      await commit(run, [...events, answered(label)], {
        status: 'completed',
        outcome: 'answer',
      });
      return run;
    };
    const asks = (id: string): JournalEventInput[] => [
      workerEvent('interaction.requested', {
        interactionId: id,
        kind: 'approval',
        bindingDigest: `sha256:${'1'.repeat(64)}`,
      }),
      workerEvent(
        'interaction.explained',
        {
          interactionId: id,
          rule: 'flow_external_write',
          layer: 'flow',
          toolId: 'mail@gmail/send',
          sensitivity: 'private',
          sources: [],
          moreSources: 0,
          destination: { label: 'mail', key: `sha256:${'5'.repeat(64)}` },
          conversationGrant: true,
        },
        { critical: false },
      ),
    ];
    /** A turn that read and now holds the calls `ids` for its person. */
    const holding = async (
      events: JournalEventInput[],
      sessionId?: string,
      agentKey?: string,
      ids: readonly string[] = ['ix.approve.send'],
    ): Promise<HarnessRun> => {
      const run = await start(sessionId, agentKey);
      await commit(run, events);
      await commit(run, ids.flatMap(asks), {
        status: 'waiting_approval',
        detail: {
          kind: 'suspend',
          reason: 'approval',
          interactionId: ids[0] as string,
        },
      });
      return run;
    };
    const decide = (
      run: HarnessRun,
      more: Partial<Parameters<SessionInteractionService['decide']>[0]> = {},
    ) =>
      service.decide({
        orgId,
        actorId: dana,
        sessionId: run.sessionId,
        ...(run.agentKey ? { agentKey: run.agentKey } : {}),
        runId: run.runId,
        interactionId: 'ix.approve.send',
        decision: 'approved',
        idempotencyKey: 'press',
        channel: 'web',
        ...more,
      });
    /** What the journal says was decided of the run's asks. */
    const decided = async (run: HarnessRun): Promise<unknown[]> =>
      (await backend.journal.readRun(orgId, run.runId, 0, 500))
        .filter((event) => event.type === 'interaction.resolved')
        .map((event) => event.data?.['decision']);
    const runs = async (run: HarnessRun): Promise<void> => {
      await decide(run);
      expect(await decided(run)).to.deep.equal(['approved']);
    };
    const refused = async (
      pending: Promise<unknown>,
    ): Promise<HarnessDecisionRefusedError> => {
      const error = await pending.then(
        () => undefined,
        (reason: unknown) => reason,
      );
      expect(error).to.be.instanceOf(HarnessDecisionRefusedError);
      expect((error as HarnessDecisionRefusedError).code).to.equal(
        'ACCESS_LOST',
      );
      return error as HarnessDecisionRefusedError;
    };
    /** Refused, and the call is still held: its person can deny it. */
    const refuses = async (run: HarnessRun): Promise<void> => {
      await refused(decide(run));
      expect(await decided(run)).to.deep.equal([]);
      const now = await h.service.get(orgId, run.runId);
      expect(now?.openInteractions).to.deep.equal(['ix.approve.send']);
    };

    it('a record the run read: the call runs while she can open it, and not once she lost it; Deny always works', async () => {
      authority.give(indexed(PLAN));
      await runs(await holding([read([PLAN])]));
      const run = await holding([read([PLAN])]);
      authority.take(indexed(PLAN));
      await refuses(run);
      await decide(run, { decision: 'denied', idempotencyKey: 'deny' });
      expect(await decided(run)).to.deep.equal(['denied']);
    });

    it('asks as the person the run acts for, whoever decides, and says so to whoever that is', async () => {
      const run = await holding([read([PLAN])]);
      expect((await refused(decide(run))).message).to.match(
        /^You no longer have access .* new chat\.$/,
      );
      const approver = await refused(decide(run, { actorId: 'approver-1' }));
      expect(approver.message).to.match(
        /^The person this task runs for no longer has access /,
      );
      expect(
        new Set(authority.asked.map((query) => query.authorization)),
      ).to.deep.equal(new Set([`Bearer ${dana}`]));
    });

    it('nothing runs for a person whose account was switched off', async () => {
      authority.give(indexed(PLAN));
      const run = await holding([read([PLAN])]);
      active = false;
      await refused(decide(run, { actorId: 'approver-1' }));
      expect(await decided(run)).to.deep.equal([]);
    });

    it('while access cannot be checked nothing is approved and nobody is told they lost it; the next press works', async () => {
      authority.give(indexed(PLAN));
      const run = await holding([read([PLAN])]);
      authority.down = true;
      const error = await decide(run).then(
        () => undefined,
        (reason: unknown) => reason,
      );
      expect(error).to.be.instanceOf(HarnessUnavailableError);
      expect(await decided(run)).to.deep.equal([]);
      authority.down = false;
      await runs(run);
    });

    it('a run that read nothing asks nothing', async () => {
      await runs(await holding([]));
      expect(authority.asked).to.deep.equal([]);
    });

    it('a press that comes again after the decision is answered with it, whatever was lost since', async () => {
      authority.give(indexed(PLAN));
      const run = await holding([read([PLAN])]);
      const first = await decide(run);
      authority.take(indexed(PLAN));
      expect((await decide(run)).receipt?.commandId).to.equal(
        first.receipt?.commandId,
      );
      expect(
        (await decide(run, { idempotencyKey: 'another tab' })).interaction,
      ).to.deep.equal({
        interactionId: 'ix.approve.send',
        decision: 'approved',
        alreadyDecided: true,
      });
      expect(await decided(run)).to.deep.equal(['approved']);
    });

    it('"Allow all" allows all of a run\'s calls or none: they were built on the same reads', async () => {
      const ids = ['ix.approve.one', 'ix.approve.two'];
      const all = (run: HarnessRun) =>
        service.decideAll({
          orgId,
          actorId: dana,
          sessionId: run.sessionId,
          runId: run.runId,
          interactionIds: ids,
          decision: 'approved',
          idempotencyKey: randomUUID(),
          channel: 'web',
        });
      const run = await holding(
        [read([PLAN, PRICES])],
        undefined,
        undefined,
        ids,
      );
      authority.give(indexed(PRICES));
      await refused(all(run));
      expect(await decided(run)).to.deep.equal([]);
      authority.give(indexed(PLAN));
      await all(run);
      expect(await decided(run)).to.deep.equal(['approved', 'approved']);
    });

    it('more records than an answer lists are all asked about: one lost among them stops the call', async () => {
      const many = Array.from({ length: 2_100 }, (_, i) => `rec-${String(i)}`);
      authority.give(...many.map(indexed));
      const run = await holding(
        [0, 700, 1_400].map((at) => read(many.slice(at, at + 700))),
      );
      const last = indexed('rec-2099');
      authority.take(last);
      await refuses(run);
      authority.give(last);
      await runs(run);
    });

    describe('what it read that was never by her own access', () => {
      it("a service agent's own knowledge", async () => {
        const asAgent = { asAgent: true };
        const first = await turn(
          [read([PLAN], asAgent)],
          { complete: true, sources: [indexed(PLAN)] },
          undefined,
          'agent-1',
        );
        await runs(
          await holding(
            [read([PRICES], asAgent)],
            first.sessionId,
            first.agentKey,
          ),
        );
        // A later turn that read nothing itself goes by the turns before it.
        const other = await turn(
          [read([PLAN], asAgent)],
          { complete: true, sources: [indexed(PLAN)] },
          undefined,
          'agent-1',
        );
        await runs(await holding([], other.sessionId, other.agentKey));
        // One of them is enough, also where the chat began before its journals said who read.
        const begun = await turn(
          [read([PLAN])],
          { complete: true, sources: [indexed(PLAN)] },
          undefined,
          'agent-1',
        );
        await turn(
          [read([PRICES], asAgent)],
          { complete: true, sources: [indexed(PLAN), indexed(PRICES)] },
          begun.sessionId,
          begun.agentKey,
        );
        await runs(await holding([], begun.sessionId, begun.agentKey));
      });

      it('a record a publication lets her read, until the publication ends', async () => {
        const published: CheckedSource = {
          kind: 'indexed',
          recordId: PLAN,
          publicationId: 'pub-1',
        };
        const through = read([PLAN], {
          records: { content: { id: PLAN, publicationId: 'pub-1' } },
          finalResults: [
            { metadata: { recordId: PLAN, publicationId: 'pub-1' } },
          ],
        });
        authority.give(published);
        await runs(await holding([through]));
        const run = await holding([through]);
        authority.take(published);
        await refuses(run);
      });

      it("a live item: a colleague's indexed copy of it says nothing about her sign-in", async () => {
        const live = read([], {
          toolRecords: [
            {
              id: 'live:1',
              connector: 'JIRA',
              external_record_id: 'PROJ-7',
              sourceKind: 'live',
            },
          ],
        });
        const first = await turn([live], {
          complete: true,
          sources: [
            { kind: 'live', connector: 'JIRA', externalRecordId: 'PROJ-7' },
          ],
        });
        await runs(await holding([live], first.sessionId));
        expect(authority.asked).to.deep.equal([]);
      });

      it('the folder a listing named, which the record authorization knows nothing of', async () => {
        const listing = read([PLAN], { knownRecordIds: [PLAN, FOLDER] });
        authority.give(indexed(PLAN));
        const first = await turn([listing], {
          complete: true,
          sources: [indexed(PLAN), indexed(FOLDER)],
        });
        await runs(await holding([listing], first.sessionId));
      });

      it("a skill's words, which an admin approved for everyone who may load it", async () => {
        const skill = (label: TurnLabel) =>
          read([], { skillLabels: [{ skill: 'quarterly-notes', label }] });
        await runs(
          await holding([
            skill({ complete: true, sources: [indexed(PLAN)] }),
            skill({ complete: false, sources: [] }),
          ]),
        );
      });
    });

    describe('what the earlier turns of the chat read', () => {
      const label: TurnLabel = { complete: true, sources: [indexed(PLAN)] };

      it('stops the call once she lost it, also when this turn read nothing', async () => {
        authority.give(indexed(PLAN));
        const first = await turn([read([PLAN])], label);
        await runs(await holding([], first.sessionId));
        const other = await turn([read([PLAN])], label);
        const run = await holding([], other.sessionId);
        authority.take(indexed(PLAN));
        await refuses(run);
      });

      it('stops it in the chat of an agent that reads as whoever asks too', async () => {
        authority.give(indexed(PLAN), indexed(PRICES));
        const first = await turn([read([PLAN])], label, undefined, 'agent-1');
        const readsToo = await holding(
          [read([PRICES])],
          first.sessionId,
          first.agentKey,
        );
        const other = await turn([read([PLAN])], label, undefined, 'agent-1');
        const readsNothing = await holding([], other.sessionId, other.agentKey);
        authority.take(indexed(PLAN));
        await refuses(readsToo);
        await refuses(readsNothing);
      });

      it('no longer counts once the record was deleted and its text left the chat', async () => {
        const first = await turn([read([PLAN])], label);
        const run = await holding([], first.sessionId);
        // Deleted, its text still in the chat's journal.
        await refuses(run);
        const refs = await backend.index.find(orgId, [PLAN]);
        expect(refs.map((ref) => ref.runId)).to.deep.equal([first.runId]);
        for (const ref of refs)
          await backend.index.forget(orgId, ref.streamId, [ref], ref.seq);
        await runs(run);
      });

      it('is not held against her where nobody recorded it (a turn from before labels, or one that used an outside tool)', async () => {
        for (const unknown of [undefined, { complete: false, sources: [] }]) {
          const first = await turn([read([PLAN])], unknown);
          await runs(await holding([], first.sessionId));
        }
      });
    });

    describe('what she allowed for the conversation', () => {
      it("answers a later turn's ask only while she can open what that turn was built on", async () => {
        authority.give(indexed(PLAN), indexed(PRICES));
        const first = await holding([read([PLAN])]);
        await decide(first, { scope: 'conversation' });
        const again = await h.claim(first);
        await commit(
          again,
          [answered({ complete: true, sources: [indexed(PLAN)] })],
          { status: 'completed', outcome: 'answer' },
        );
        const next = await holding([read([PRICES])], first.sessionId);
        authority.take(indexed(PRICES));
        const answer = () =>
          service.answerHeldGrants(next, ['ix.approve.send'], randomUUID());
        expect(await answer()).to.equal(0);
        expect(await decided(next)).to.deep.equal([]);
        authority.give(indexed(PRICES));
        expect(await answer()).to.equal(1);
        expect(await decided(next)).to.deep.equal(['approved']);
      });
    });
  });
}
