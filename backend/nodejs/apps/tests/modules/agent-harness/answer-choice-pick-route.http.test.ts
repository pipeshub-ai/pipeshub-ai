/**
 * A pick from an answer-choices block on the chat send route: looked up only for an org whose harness is on, never
 * looked up for a request the route then refuses for its own reasons, and refused when its admission finds the block
 * picked from already.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { recordOrgHarnessReader } from '../../../src/modules/agent-harness/config';
import type { DurableAnswerChoiceResolution } from '../../../src/modules/agent-harness/application/answer-choice-picks';
import { answerChoiceUsed } from '../../../src/modules/agent-harness/domain/followups';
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
    recordOrgHarnessReader(null);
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

  const chosen: DurableAnswerChoiceResolution = {
    kind: 'chosen',
    choice: { blockId: 'blk1', options: [{ id: 'o1' }], question: 'What is the travel policy?' },
  };

  it('is never looked up for a request whose idempotency key is refused', async () => {
    const resolve = sinon.stub().resolves(chosen);
    http = await startChatTurnHarness({ publicSurface: 'web', answerChoices: { resolve } });
    const reply = await http.post(PATH, 'session', BODY, { 'idempotency-key': 'not a key!' });
    expect(reply.status).to.equal(400);
    expect(resolve.called).to.equal(false);
    expect(http.submit.called).to.equal(false);
  });

  it('answers 409 when the block was picked from already, whether the lookup or the admission finds it', async () => {
    recordOrgHarnessReader(async () => true);
    const used = sinon.stub().resolves({ kind: 'already_chosen' });
    http = await startChatTurnHarness({ publicSurface: 'web', answerChoices: { resolve: used } });
    const early = await http.post(PATH, 'session', BODY);
    expect(early.status).to.equal(409);
    expect(await early.text()).to.include('This choice was already used');
    expect(http.submit.called).to.equal(false);
    await http.close();

    // Picked by another tab between the lookup and this admission: the admission refuses it.
    http = await startChatTurnHarness({
      publicSurface: 'web',
      answerChoices: { resolve: sinon.stub().resolves(chosen) },
      admitFails: answerChoiceUsed(),
    });
    const late = await http.post(PATH, 'session', BODY);
    expect(late.status).to.equal(409);
    expect(await late.text()).to.include('This choice was already used');
    expect(http.submit.called).to.equal(true);
  });
});
