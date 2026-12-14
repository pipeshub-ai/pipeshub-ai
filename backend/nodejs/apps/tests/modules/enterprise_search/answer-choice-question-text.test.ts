// A pick whose asked question is stored without text (null on an older row, missing, empty) is refused: the answers
// are dropped and no claim is held, so nothing of the pick reaches the AI service.
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  RECORD_CHOICES_LABEL,
  resolveAnswerChoice,
} from '../../../src/libs/utils/answer-choices';
import {
  ANSWER_CHOICE_FIELD,
  answerChoiceTurn,
} from '../../../src/modules/enterprise_search/utils/answer-choice-turn';
import { buildAiChatRequest } from '../../../src/modules/enterprise_search/utils/ai-chat-payload';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import {
  makeOrgContext,
  runWithOrgContext,
} from '../../../src/libs/context/orgContext';

const asUser = <T>(fn: () => T): T =>
  runWithOrgContext(
    makeOrgContext({
      orgId: 'org',
      userId: 'u1',
      kind: 'user',
      source: 'jwt',
      requestId: 'r1',
    }),
    fn,
  );
const CONVERSATION = '507f1f77bcf86cd799439011';
const BLOCK = {
  id: 'blk-1',
  label: RECORD_CHOICES_LABEL,
  options: [{ id: 'o1', recordId: 'rec-a' }, { id: 'o2' }],
};
const PICK = [{ questionUuid: 'blk-1', optionIds: ['o1'] }];
const history = (content: unknown): any[] => [
  { _id: 'm1', messageType: 'user_query', content },
  {
    _id: 'm2',
    messageType: 'bot_response',
    content: 'A.',
    answerChoices: BLOCK,
  },
];

describe('a pick whose question has no text', () => {
  const releases: Array<() => void> = [];
  afterEach(() => {
    sinon.restore();
    setConversationRepository();
    for (const r of releases.splice(0)) r();
  });
  for (const [name, content] of [
    ['null', null],
    ['missing', undefined],
    ['empty', ''],
    ['a number', 5],
  ] as const) {
    // A number throws in the earlier `trimStart` filter; the route step's catch fails closed.
    if (typeof content !== 'number')
      it(`content ${name}: refused`, () => {
        expect(resolveAnswerChoice(history(content), PICK).kind).to.equal(
          'refused',
        );
      });
    it(`content ${name}: the route step drops the answers and holds no claim`, async () => {
      setConversationRepository({
        findForTurn: async () => ({ _id: CONVERSATION, orgId: 'org' }),
        listMessages: async () => history(content).map((dto) => ({ dto })),
      } as any);
      const req: any = {
        body: { query: 'Use another copy', answers: PICK },
        params: { conversationId: CONVERSATION },
        user: { userId: 'u1', orgId: 'org' },
      };
      const res: any = { once: sinon.spy(), locals: {} };
      const next = sinon.spy();
      await asUser(() =>
        answerChoiceTurn(() => ({ kind: 'chat' }))(req, res, next),
      );
      for (const c of res.once.getCalls())
        if (c.args[0] === 'finish') releases.push(c.args[1]);
      expect(next.calledOnce, 'next called once').to.equal(true);
      expect(req.body.answers, 'answers kept').to.equal(undefined);
      expect(req.body[ANSWER_CHOICE_FIELD], 'choice set').to.equal(undefined);
      if (typeof content === 'number') {
        // The lookup failed: the turn is refused with that error, never run as a plain follow-up.
        expect(next.firstCall.args[0]).to.be.instanceOf(Error);
        return;
      }
      expect(next.firstCall.args, 'goes on as a plain follow-up').to.deep.equal(
        [],
      );
      const request = buildAiChatRequest({ kind: 'assistant' }, req.body, {
        previousConversations: [],
        isNewConversation: false,
        conversationId: CONVERSATION,
      } as any);
      expect(
        (request.payload as any).answers,
        'answers sent to the AI service',
      ).to.equal(undefined);
    });
  }
  it('a real question is chosen', () => {
    expect(
      resolveAnswerChoice(history('What is the leave policy?'), PICK).kind,
    ).to.equal('chosen');
  });
});
