/**
 * A pick from an answer-choices block on the chat send route: looked up only for an org whose harness is on, and
 * never claimed by a request the route then refuses for its own reasons.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { recordOrgHarnessReader } from '../../../src/modules/agent-harness/config';
import type { DurableAnswerChoiceResolution } from '../../../src/modules/agent-harness/application/answer-choice-picks';
import { ChatTurnHarness, startChatTurnHarness } from './support/chat-turn-harness';

const CONVERSATION = new Types.ObjectId().toHexString();
const PATH = `/conversations/${CONVERSATION}/messages/stream`;
const BODY = {
  query: 'User selections:\n1. "Which one?" → Travel policy',
  chatMode: 'internal_search',
  answers: [{ questionUuid: 'blk1', optionIds: ['o1'] }],
};

describe('a pick from an answer-choices block on the chat send route', () => {
  let http: ChatTurnHarness | undefined;

  afterEach(async () => {
    await http?.close();
    http = undefined;
    sinon.restore();
  });

  it('is not looked up for an org whose harness is off: the turn reaches the classic handler even when the lookup would fail', async () => {
    recordOrgHarnessReader(async () => false);
    const resolve = sinon.stub().rejects(new Error('store down'));
    http = await startChatTurnHarness({
      publicSurface: 'web',
      settings: { orgEnabled: false },
      answerChoices: { resolve },
    });
    const reply = await http.post(PATH, 'session', BODY);
    expect(reply.status).to.equal(200);
    expect(await reply.text()).to.equal('legacy');
    expect(resolve.called).to.equal(false);
  });

  it('is never claimed for a request whose idempotency key is refused', async () => {
    const release = sinon.stub().resolves();
    const chosen: DurableAnswerChoiceResolution = {
      kind: 'chosen',
      choice: { blockId: 'blk1', options: [{ id: 'o1' }], question: 'What is the travel policy?' },
      release,
    };
    const resolve = sinon.stub().resolves(chosen);
    http = await startChatTurnHarness({ publicSurface: 'web', answerChoices: { resolve } });
    const reply = await http.post(PATH, 'session', BODY, { 'idempotency-key': 'not a key!' });
    expect(reply.status).to.equal(400);
    expect(resolve.called).to.equal(false);
    expect(http.submit.called).to.equal(false);
  });
});
