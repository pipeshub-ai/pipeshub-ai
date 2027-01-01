/**
 * A regenerate asks a card reply again as it was stored: its option ids only while a live worker reads them
 * (`card_answers`, decided as for a new reply), and the open-card decision it was stored with, never one made against
 * the later clock.
 */
import { expect } from 'chai';
import {
  CardAnswersStep,
  OpenCardReplyStep,
} from '../../../src/modules/agent-harness/application/admission/policy-steps';
import { policyContext } from '../../../src/modules/agent-harness/application/admission/context';
import { turnAskedAgain } from '../../../src/modules/agent-harness/domain/asked-again';
import {
  CARD_ANSWERS_FEATURE,
  OPEN_CARD_REPLY_FEATURE,
  workerInput,
} from '../../../src/modules/agent-harness/domain/worker-input';
import {
  admittedOpenCardReply,
  withOpenCardReply,
} from '../../../src/libs/repositories/agent-harness/run-admission-store/history-turns';
import { goldenSpecSubject } from './support/golden-run-spec';

const OWNER = '1'.repeat(24);
const IDS = [{ questionUuid: 'q-1', optionIds: ['eu'] }];
const INPUT = goldenSpecSubject().run.input!;
const STORED = {
  questionId: 'm-1',
  query: 'the European one',
  chatMode: 'quick',
  attachments: [],
  answers: IDS,
  openCardReply: true,
};

describe('a card reply asked again', () => {
  const step = async (live: boolean, request: Record<string, unknown>) => {
    const withheld: string[] = [];
    const context = policyContext(
      { orgId: 'o', actorId: OWNER, idempotencyKey: 'k', deadlineMs: 1, input: INPUT, ...request } as never,
      {},
    );
    await new CardAnswersStep({
      live: async (feature) => (feature === CARD_ANSWERS_FEATURE ? live : feature === 'chat'),
      metrics: { withheld: (feature: string) => withheld.push(feature) } as never,
    }).run(context);
    return { decided: context.cardAnswers, withheld };
  };

  it('is decided by the worker check though the browser sends no ids with a regenerate', async () => {
    expect(await step(true, { regenerate: { messageId: 'a-1' } })).to.deep.equal({ decided: true, withheld: [] });
    expect(await step(false, { regenerate: { messageId: 'a-1' } })).to.deep.equal({
      decided: undefined,
      withheld: [CARD_ANSWERS_FEATURE],
    });
    expect((await step(true, {})).decided, 'a new turn without ids has nothing to decide').to.equal(undefined);
  });

  it('carries its stored ids only while a live worker reads them, and its message keeps them either way', () => {
    const command = (cardAnswersRead?: boolean) =>
      ({ actorId: OWNER, input: INPUT, regenerate: { messageId: 'a-1' }, ...(cardAnswersRead ? { cardAnswersRead } : {}) }) as never;
    const served = turnAskedAgain(command(true), STORED, OWNER);
    expect(served.input.cardAnswers).to.deep.equal(IDS);
    const unserved = turnAskedAgain(command(), STORED, OWNER);
    expect(unserved.input).to.not.have.property('cardAnswers');
    expect(unserved.turn.answers).to.deep.equal(IDS);
    expect(unserved.turn.openCardReply).to.equal(true);
  });

  it('keeps the open-card decision it was stored with after its card expired', () => {
    const card = { name: 'ask_user_question', questions: [{ uuid: 'q-1', question: 'Which region?', options: [{ id: 'eu', label: 'Europe' }] }], expiresAt: '2026-01-02T00:00:00.000Z' };
    const turns = [
      { role: 'user_query', content: 'Make the report' },
      { role: 'bot_response', content: '', tool_results: [{ tool_name: 'ask_user_question', status: 'success', result: JSON.stringify(card) }] },
    ];
    const after = Date.parse('2026-01-03T00:00:00.000Z');
    expect(admittedOpenCardReply(turns, 'the European one', after, undefined), 'a new message: the clock decides').to.equal(false);
    expect(admittedOpenCardReply(turns, 'the European one', after, { openCardReply: true })).to.equal(true);
    expect(admittedOpenCardReply(turns, 'Summarise the policy', after, { openCardReply: false })).to.equal(false);
    expect(admittedOpenCardReply(turns, 'the European one', after, {}), 'stored before it was decided').to.equal(true);
    expect(admittedOpenCardReply(turns, 'User selections:\n1. "Which region?" → Europe', after, { openCardReply: true })).to.equal(undefined);
  });

  describe('the open-card decision in the run input', () => {
    const decide = async (live: boolean, request: Record<string, unknown>) => {
      const withheld: string[] = [];
      const context = policyContext(
        { orgId: 'o', actorId: OWNER, idempotencyKey: 'k', deadlineMs: 1, input: INPUT, ...request } as never,
        {},
      );
      await new OpenCardReplyStep({
        live: async (feature) => (feature === OPEN_CARD_REPLY_FEATURE ? live : feature === 'chat'),
        metrics: { withheld: (feature: string) => withheld.push(feature) } as never,
      }).run(context);
      return { decided: context.openCardReply, withheld };
    };

    it('is sent only while a live worker reads it, for a turn in a conversation', async () => {
      expect(await decide(true, { sessionId: 's-1' })).to.deep.equal({ decided: true, withheld: [] });
      expect(await decide(false, { sessionId: 's-1', regenerate: { messageId: 'a-1' } })).to.deep.equal({
        decided: undefined,
        withheld: [OPEN_CARD_REPLY_FEATURE],
      });
      expect(await decide(true, {}), 'a new conversation follows no card').to.deep.equal({ decided: undefined, withheld: [] });
    });

    it("is the store's decision, never a value the client sent", () => {
      const sent = { ...INPUT, openCardReply: false };
      expect(withOpenCardReply(sent, true).openCardReply).to.equal(true);
      expect(withOpenCardReply(sent, undefined)).to.not.have.property('openCardReply');
      expect(withOpenCardReply(INPUT, undefined)).to.deep.equal(INPUT);
    });

    it('reaches a claiming worker only for a run that requires the feature', () => {
      const input = { ...INPUT, openCardReply: true };
      expect(workerInput({ input, requires: { foldVersion: 1, features: [OPEN_CARD_REPLY_FEATURE] } })?.openCardReply).to.equal(true);
      expect(workerInput({ input, requires: { foldVersion: 1, features: [] } })).to.not.have.property('openCardReply');
    });
  });
});
