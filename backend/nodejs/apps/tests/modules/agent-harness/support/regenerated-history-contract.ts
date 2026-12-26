/**
 * Try again in a chat with an answer its person can't open, on a store that keeps the chat's own rows: what admission
 * gave the run and what its next claim checks are read by the same check of the chat the product binds, with the
 * access service answering for it. The run waits for an approval in between.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { registerUpstreams } from '../../../../src/libs/http/upstream-call';
import { getConversationRepository, type NewMessage } from '../../../../src/libs/repositories/conversation';
import { ADMISSION_CHECK_HOLDS_MS } from '../../../../src/modules/agent-harness/application/execution-service';
import { InteractionService } from '../../../../src/modules/agent-harness/application/interaction-service';
import type { HarnessRun } from '../../../../src/modules/agent-harness/domain/execution';
import { principalRefFor } from '../../../../src/modules/agent-harness/domain/run-spec';
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker';
import { senderHistoryCheck } from '../../../../src/modules/enterprise_search/utils/own-answers';
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config';
import { FakeAIBackend } from '../../enterprise_search/controller/chat-test-harness';
import { admittedHistory, conflictCode, ContractHarness } from './execution-store-contract';
import { workerEvent } from './journal-fixtures';
import { HARNESS_ENABLED } from './rollout';

const LEASE = 60_000;
const FACT = 'The budget is 4.2M.';
const INTERACTION = 'ix.approve.t2.0';
const NONE = { recordIds: [], complete: true };
const FROM_1 = { recordIds: ['rec-1'], complete: true };
const appConfig = {
  aiBackend: 'http://ai.test',
  iamBackend: 'http://iam.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never;

const text = (query: string) => ({
  input: { query, recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } },
});
const asked = (content: string) => ({ messageType: 'user_query', content });
const answered = (content: string, sourcesRead: object, sourcesGiven: object) => ({
  messageType: 'bot_response',
  content,
  citations: [],
  sourcesRead,
  sourcesGiven,
});

export function describeRegeneratedHistoryContract(
  store: string,
  createHarness: () => Promise<ContractHarness>,
  /** Runs `work` as the org, as the claim's route and job bind it. */
  asOrg: <T>(orgId: string, work: () => Promise<T>) => Promise<T> = (_orgId, work) => work(),
): void {
  describe(`${store}: Try again in a chat with an answer its person can't open`, () => {
    let h: ContractHarness;
    let readable: string[];

    beforeEach(async () => {
      h = await createHarness();
      h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 as const });
      readable = [];
      accessCheckBreakers.reset();
      registerAppUpstreams(appConfig);
      const backend = new FakeAIBackend();
      backend.install();
      backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => ({
        status: 200,
        body: {
          accessible: (body.recordIds as string[]).filter((id) => readable.includes(id)),
          deleted: [],
          published: [],
          accessibleUrls: [],
          unmatchedUrls: [],
        },
      }));
      const check = senderHistoryCheck(() => appConfig);
      h.setSenderHistory((query) => asOrg(query.orgId, () => check(query)));
    });
    afterEach(() => {
      registerUpstreams({});
      sinon.restore();
    });

    const commit = (run: HarnessRun, name: string, transition: Record<string, unknown>, events: Parameters<typeof h.service.commit>[0]['events'] = []) =>
      h.service.commit({
        commandId: `${run.runId}:${name}`,
        orgId: run.orgId,
        runId: run.runId,
        workerId: run.workerId as string,
        attemptId: run.attemptId as string,
        fence: run.fence,
        events: events as never,
        legacyEvents: [],
        transition: transition as never,
        outbox: [],
      });
    const rowsOf = async (sessionId: string) =>
      asOrg(h.tenant.orgId, async () =>
        (await getConversationRepository().listMessages(sessionId, { orgId: h.tenant.orgId })).map(
          (row) => row.dto as unknown as { _id: unknown; messageType: string; content: string },
        ),
      );
    const answer = async (run: HarnessRun, words: string) =>
      commit(await h.claim(run, 'worker-0', LEASE), 'done', { status: 'completed', outcome: 'answer' }, [
        workerEvent(
          'x.pipeshub.answer.finalized',
          { outcome: 'answered', answer: words, partTexts: [words], citations: [], confidence: null },
          { critical: false },
        ),
      ]);
    /** A chat of one harness turn and `rows`. */
    const chatWith = async (rows: object[]): Promise<string> => {
      const { run, sessionId } = await h.admit(text('hello'));
      await answer(run, 'Hello.');
      await asOrg(h.tenant.orgId, () =>
        getConversationRepository().appendMessages(sessionId, h.tenant.orgId, rows as unknown as NewMessage[]),
      );
      return sessionId;
    };
    /** A chat of one harness turn and `rows`, whose last answer is asked again; the run waits for an approval. */
    const askedAgain = async (rows: object[]): Promise<HarnessRun> => {
      const sessionId = await chatWith(rows);
      const last = (await rowsOf(sessionId)).at(-1)!;
      const { run } = await h.admit({
        sessionId,
        regenerate: { messageId: String(last._id) },
        deadlineMs: 24 * 60 * LEASE,
        ...text('sent by the page'),
      });
      expect((await rowsOf(sessionId)).map((row) => String(row._id))).to.not.include(String(last._id));
      const working = await h.claim(run, 'worker-a', LEASE);
      await commit(
        working,
        'suspend',
        { status: 'waiting_approval', detail: { kind: 'suspend', reason: 'approval', interactionId: INTERACTION } },
        [workerEvent('interaction.requested', { interactionId: INTERACTION, kind: 'approval', bindingDigest: `sha256:${'1'.repeat(64)}` })],
      );
      return run;
    };
    const approve = (run: HarnessRun) =>
      new InteractionService(h.service).resolve({
        orgId: run.orgId,
        runId: run.runId,
        interactionId: INTERACTION,
        decision: 'approved',
        channel: 'web',
        by: principalRefFor(run.actorId),
        commandId: `${run.runId}:decide`,
      });
    const given = async (run: HarnessRun): Promise<unknown[]> =>
      ((await admittedHistory(h.backend, run)) as Array<Record<string, unknown>>).map((turn) => turn['content']);
    const now = async (run: HarnessRun): Promise<HarnessRun> => (await h.service.get(run.orgId, run.runId))!;

    it("an agent's question asked again names what its asker brought with it, never what the request says", async () => {
      const agent = { agentKey: 'agent-1', authorization: 'Bearer user' };
      const sent = (record: string, upload: string) => ({
        input: {
          ...text('budget?').input,
          appliedFilters: { records: [{ id: record, mentioned: true }, { id: 'rec-agent', mentioned: false }] },
          attachments: [{ recordId: upload }],
        },
      });
      const namedBy = async (run: HarnessRun): Promise<string[]> =>
        (await h.backend.journal.readRun(run.orgId, run.runId, 0, 100))
          .filter((event) => event.type === 'x.pipeshub.history.labelled')
          .flatMap((event) => (event.data?.['label'] as { sources: Array<{ recordId: string }> }).sources)
          .map((source) => source.recordId);
      const { run: first, sessionId } = await h.admit({ ...agent, ...sent('rec-at', 'upload-1') });
      await commit(await h.claim(first, 'worker-0', LEASE), 'done', { status: 'completed', outcome: 'answer' }, [
        workerEvent(
          'x.pipeshub.answer.finalized',
          { outcome: 'answered', answer: 'Hello.', partTexts: ['Hello.'], citations: [], confidence: null },
          { critical: false },
        ),
      ]);
      const last = (await rowsOf(sessionId)).at(-1)!;
      const { run } = await h.admit({
        ...agent,
        sessionId,
        regenerate: { messageId: String(last._id) },
        ...sent('rec-of-the-request', 'upload-of-the-request'),
      });
      expect(await namedBy(run)).to.deep.equal(['rec-at', 'upload-1']);
    });

    it('the answer asked again is the one they lost: approved, the run goes on', async () => {
      const run = await askedAgain([asked('budget?'), answered(FACT, FROM_1, NONE)]);
      expect(run.historyWithheld).to.equal(true);
      expect(await given(run)).to.deep.equal(['hello', 'Hello.']);
      await approve(run);
      expect((await h.claim(await now(run), 'worker-b', LEASE)).status).to.equal('running');
    });

    it('an answer before it is the one they lost: approved, the run goes on without it', async () => {
      const run = await askedAgain([
        asked('budget?'),
        answered(FACT, FROM_1, NONE),
        asked('thanks'),
        answered('You are welcome.', NONE, NONE),
      ]);
      expect(run.historyWithheld).to.equal(true);
      expect(await given(run)).to.deep.equal(['hello', 'Hello.', 'budget?', '']);
      await approve(run);
      expect((await h.claim(await now(run), 'worker-b', LEASE)).status).to.equal('running');
    });

    it('an answer it was given is lost before the approval: the run ends', async () => {
      readable = ['rec-1'];
      const run = await askedAgain([
        asked('budget?'),
        answered(FACT, FROM_1, NONE),
        asked('thanks'),
        answered('You are welcome.', NONE, NONE),
      ]);
      expect(run.historyWithheld).to.equal(undefined);
      expect(await given(run)).to.include(FACT);
      readable = [];
      await approve(run);
      expect(await conflictCode(h.claim(await now(run), 'worker-b', LEASE))).to.equal('RUN_NOT_CLAIMABLE');
      expect((await now(run)).status).to.equal('failed');
      const failed = (await h.backend.journal.readRun(run.orgId, run.runId, 0, 100)).find((event) => event.type === 'run.failed');
      expect(failed?.data?.['errorType']).to.equal('history_changed');
    });

    describe('a chat that holds a copy of another person\'s answer, with a reply it gave before its last one', () => {
      const STORY = 'The budget was 4.2M last year.';
      const ADDED = 'And in one word?';
      const LAST = 'Unchanged.';
      const COUNTED = { recordIds: [], complete: true, callsCounted: true };
      /** The turn as a copy of the chat stores it (`copiedParts`). */
      const copied = (sourcesRead: object, sourcesGiven: object) => [
        { ...asked('budget?'), copied: true },
        {
          ...answered(LAST, sourcesRead, sourcesGiven),
          copied: true,
          parts: [
            { type: 'text', content: STORY },
            { type: 'user_input', content: ADDED, messageSeq: 1, askedBy: 'e'.repeat(24) },
            { type: 'text', content: LAST, isFinal: true },
          ],
        },
      ];
      for (const [what, rows] of [
        ['its run read', copied({ ...COUNTED, recordIds: ['rec-1'] }, NONE)],
        ['an earlier answer its run was given used', copied(COUNTED, FROM_1)],
      ] as const) {
        it(`is given all of it while the copier can open what ${what}, and none of it once they lost it`, async () => {
          readable = ['rec-1'];
          const sessionId = await chatWith(rows as object[]);
          const { run: open } = await h.admit({ sessionId, ...text('go on') });
          expect(open.historyWithheld).to.equal(undefined);
          expect(await given(open)).to.deep.equal(['hello', 'Hello.', 'budget?', STORY, ADDED, LAST]);
          await answer(open, 'Sure.');

          readable = [];
          const { run: closed } = await h.admit({ sessionId, ...text('and now?') });
          expect(closed.historyWithheld).to.equal(true);
          const left = await given(closed);
          expect(left.slice(0, 4)).to.deep.equal(['hello', 'Hello.', 'budget?', '']);
          for (const words of [STORY, ADDED, LAST]) expect(JSON.stringify(left)).to.not.include(words);
        });

        it(`was given it, and the copier loses what ${what} before the claim: the run ends`, async () => {
          readable = ['rec-1'];
          const sessionId = await chatWith(rows as object[]);
          const { run } = await h.admit({ sessionId, ...text('go on') });
          expect(await given(run)).to.include(STORY);
          readable = [];
          // A claim right after the admission goes by the admission's own check.
          h.setNow(run.createdAt + ADMISSION_CHECK_HOLDS_MS);
          expect(await conflictCode(h.claim(await now(run), 'worker-b', LEASE))).to.equal('RUN_NOT_CLAIMABLE');
          expect((await now(run)).status).to.equal('failed');
        });
      }
    });
  });
}
