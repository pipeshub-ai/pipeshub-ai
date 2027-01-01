/**
 * Whether text typed after a question card answers it reaches the durable run as admission decided it
 * (`openCardReply` in the run's input), on MongoDB and PostgreSQL alike. A regenerate keeps the decision its question
 * was stored with: a reply typed while the card was open is still the card's reply after the card expired, where the
 * worker's own clock (the run's `createdAt`) would read it as a request of its own. Only a worker that advertises
 * `open_card_reply` is sent it. The in-memory store keeps no conversation to read a card from, so this is not part of
 * the store contract.
 */
import { expect } from 'chai';
import type { HarnessRun, RunTransition } from '../../../../src/modules/agent-harness/domain/execution';
import type { JournalEventInput } from '../../../../src/modules/agent-harness/domain/journal';
import type { WorkerFeature } from '../../../../src/modules/agent-harness/contracts/generated/ext/pipeshub/enums';
import { LIVENESS_FEATURE } from '../../../../src/modules/agent-harness/domain/worker-compat';
import { OPEN_CARD_REPLY_FEATURE } from '../../../../src/modules/agent-harness/domain/worker-input';
import { WorkerFeatureAvailability } from '../../../../src/modules/agent-harness/application/worker-feature-availability';
import { InMemoryWorkerFeatureSightings } from '../../../../src/modules/agent-harness/adapters/in-memory-worker-feature-sightings';
import {
  contractClock,
  createContractHarness,
  freshContractBackend,
  START,
  type ContractBackendFactory,
  type ContractClock,
  type ContractHarness,
  type ContractHooks,
} from './execution-store-contract';
import { workerEvent } from './journal-fixtures';
import { HARNESS_ENABLED } from './rollout';

/** Open when the reply is admitted (the contract clock starts at `START`), expired by the time it is regenerated. */
const EXPIRES_AT = START + 60_000;
const AFTER_EXPIRY = START + 120_000;
const CARD = {
  name: 'ask_user_question',
  questions: [{
    uuid: 'q-region',
    question: 'Which region?',
    options: [
      { id: 'opt_eu', label: 'Europe', isUserInput: false },
      { id: 'opt_us', label: 'United States', isUserInput: false },
    ],
    multiSelect: false,
  }],
  expiresAt: new Date(EXPIRES_AT).toISOString(),
};
const TYPED = 'the European one';
const COMPLETED: RunTransition = { status: 'completed', outcome: 'answer' };
const answer = (text: string): JournalEventInput =>
  workerEvent('x.pipeshub.answer.finalized', { outcome: 'answered', answer: text, partTexts: [text], citations: [], confidence: null }, { critical: false });
const ask = (query: string) => ({
  input: { query, recordIds: [], filters: {}, attachments: [], model: { chatMode: 'auto' } },
});

export function describeCardReplyDecision(
  name: string,
  createBackend: ContractBackendFactory,
  hooks: ContractHooks = {},
): void {
  describe(`A typed card reply keeps its admission's decision on the durable path: ${name}`, function () {
    this.timeout(60_000);
    let h: ContractHarness;
    let clock: ContractClock;
    let availability: WorkerFeatureAvailability;

    if (hooks.before) before(hooks.before);
    if (hooks.after) after(hooks.after);
    beforeEach(async () => {
      clock = contractClock();
      h = createContractHarness(await freshContractBackend(createBackend, clock), clock);
      h.setRollout({ ...HARNESS_ENABLED, harnessMajor: 2 });
      const now = { now: () => Date.now() };
      availability = new WorkerFeatureAvailability({ sightings: new InMemoryWorkerFeatureSightings(now), clock: now });
      h.setWorkerFeatures(availability);
    });

    const end = async (run: HarnessRun, events: JournalEventInput[]) => {
      const claimed = await h.claim(run);
      await h.service.commit({
        commandId: `${run.runId}:end`,
        orgId: run.orgId,
        runId: run.runId,
        workerId: 'worker-a',
        attemptId: 'attempt-worker-a',
        fence: claimed.fence,
        events,
        legacyEvents: [],
        transition: COMPLETED,
        outbox: [],
      });
    };

    /** A turn that ends on the card, then `reply` typed while the card is open: the reply's admission. */
    const typedReply = async (features: readonly WorkerFeature[], reply = TYPED) => {
      await availability.observe(features);
      const first = await h.admit(ask('Make the quarterly report'));
      await end(first.run, [
        workerEvent('x.pipeshub.question.asked', { callId: 'call-ask', status: 'success', toolData: CARD }),
        answer('Which region?'),
      ]);
      return await h.admit({ sessionId: first.sessionId, ...ask(reply) });
    };

    /** The reply's run answers; once the card has expired the person regenerates that answer. */
    const regeneratedAfterExpiry = async (reply: HarnessRun) => {
      await end(reply, [answer('Here is the European report.')]);
      clock.set(AFTER_EXPIRY);
      const last = (await h.backend.transcripts!.written(reply)).at(-1)!;
      const again = await h.admit({
        sessionId: reply.sessionId,
        regenerate: { messageId: String(last['_id']) },
        ...ask('something the browser made up'),
      });
      return { admitted: again.run, claimed: await h.claim(again.run) };
    };

    it('a reply typed while the card was open is still its reply when regenerated after the card expired', async () => {
      const reply = await typedReply([LIVENESS_FEATURE, 'card_answers', OPEN_CARD_REPLY_FEATURE]);
      expect(reply.run.requires?.features).to.include(OPEN_CARD_REPLY_FEATURE);

      const { admitted, claimed } = await regeneratedAfterExpiry(reply.run);
      expect(claimed.input?.query).to.equal(TYPED);
      expect(claimed.input?.openCardReply).to.equal(true);
      expect(admitted.requires?.features).to.include(OPEN_CARD_REPLY_FEATURE);
    });

    it('a reply typed once the card expired reaches the run as a request of its own', async () => {
      await availability.observe([LIVENESS_FEATURE, 'card_answers', OPEN_CARD_REPLY_FEATURE]);
      const first = await h.admit(ask('Make the quarterly report'));
      await end(first.run, [
        workerEvent('x.pipeshub.question.asked', { callId: 'call-ask', status: 'success', toolData: CARD }),
        answer('Which region?'),
      ]);
      clock.set(AFTER_EXPIRY);
      const late = await h.admit({ sessionId: first.sessionId, ...ask('Summarise the travel policy') });
      expect((await h.claim(late.run)).input?.openCardReply).to.equal(false);
    });

    it('a worker that does not read the decision is sent none, and decides as before', async () => {
      const reply = await typedReply([LIVENESS_FEATURE, 'card_answers']);
      expect(reply.run.requires?.features ?? []).to.not.include(OPEN_CARD_REPLY_FEATURE);
      expect((await h.claim(reply.run)).input).to.not.have.property('openCardReply');
    });

    it('a turn with nothing to decide carries no decision', async () => {
      await availability.observe([LIVENESS_FEATURE, 'card_answers', OPEN_CARD_REPLY_FEATURE]);
      const first = await h.admit(ask('Make the quarterly report'));
      await end(first.run, [answer('Here it is.')]);
      const next = await h.admit({ sessionId: first.sessionId, ...ask('And for last year?') });
      expect(next.run.requires?.features ?? []).to.not.include(OPEN_CARD_REPLY_FEATURE);
      expect((await h.claim(next.run)).input).to.not.have.property('openCardReply');
    });
  });
}
