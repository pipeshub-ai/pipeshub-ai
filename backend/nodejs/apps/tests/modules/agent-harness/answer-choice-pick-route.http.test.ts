/**
 * A pick from an answer-choices block on the chat send route: looked up only for an org whose harness is on, never
 * looked up for a request the route then refuses for its own reasons, and refused when its admission finds the block
 * picked from already (the admission replays a retry under the same key first).
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { recordOrgHarnessReader } from '../../../src/modules/agent-harness/config';
import type { DurableAnswerChoiceResolution } from '../../../src/modules/agent-harness/application/answer-choice-picks';
import { answerChoiceUsed } from '../../../src/modules/agent-harness/domain/followups';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { RECORD_CHOICES_LABEL } from '../../../src/libs/utils/answer-choices';
import {
  ChatTurnHarness,
  logged,
  ORG,
  sseFrames,
  startChatTurnHarness,
} from './support/chat-turn-harness';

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
    choice: {
      blockId: 'blk1',
      options: [{ id: 'o1' }],
      question: 'What is the travel policy?',
    },
  };

  it('is never looked up for a request whose idempotency key is refused', async () => {
    const resolve = sinon.stub().resolves(chosen);
    http = await startChatTurnHarness({
      publicSurface: 'web',
      answerChoices: { resolve },
    });
    const reply = await http.post(PATH, 'session', BODY, {
      'idempotency-key': 'not a key!',
    });
    expect(reply.status).to.equal(400);
    expect(resolve.called).to.equal(false);
    expect(http.submit.called).to.equal(false);
  });

  it('answers 409 when the admission finds the block picked from already (another tab, or an earlier turn under another key)', async () => {
    recordOrgHarnessReader(async () => true);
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

  describe('sent again after its answer was lost, through the real admission', () => {
    const BLOCK = {
      kind: 'answer_choices' as const,
      id: 'blk1',
      label: RECORD_CHOICES_LABEL,
      options: [
        { id: 'o1', recordId: 'r1' },
        { id: 'o2', recordId: 'r2' },
      ],
    };
    const FIRST_KEY = '6f1d2c3b-4a59-4e8d-9c7b-1a2b3c4d5e6f';
    const OTHER_KEY = '0a9b8c7d-6e5f-4a3b-8c1d-2e3f4a5b6c7d';
    type Inside = {
      runs: Map<string, HarnessRun>;
      activeSessions: Map<string, string>;
    };
    const runsOf = (h: ChatTurnHarness): Map<string, HarnessRun> =>
      (h.store as unknown as Inside).runs;
    // What a worker's terminal commit leaves in the store: the run completed (with its follow-ups), the session free.
    const finish = (
      h: ChatTurnHarness,
      runId: string,
      followups?: HarnessRun['followups'],
    ): void => {
      const inside = h.store as unknown as Inside;
      const [key, run] = [...inside.runs.entries()].find(
        ([, r]) => r.runId === runId,
      )!;
      run.status = 'completed';
      if (followups !== undefined) run.followups = followups;
      for (const [session, active] of inside.activeSessions)
        if (active === key) inside.activeSessions.delete(session);
    };
    const handleOf = async (
      reply: Response,
    ): Promise<{ runId?: string; conversationId?: string }> =>
      (sseFrames(await reply.text())[0]?.data['value'] ?? {}) as {
        runId?: string;
        conversationId?: string;
      };

    it('replays the run the first send started under the same key, and refuses a pick under another key', async () => {
      recordOrgHarnessReader(async () => true);
      http = await startChatTurnHarness({
        publicSurface: 'web',
        answerChoices: 'durable',
      });
      // An earlier turn of the conversation, finished with a block of answer choices.
      const earlier = (await handleOf(
        await http.post('/conversations/stream', 'session', {
          query: 'Find the travel policy',
          chatMode: 'internal_search',
          protocol: 'agui',
        }),
      )) as { runId?: string; conversationId?: string };
      expect(earlier.runId).to.be.a('string');
      finish(http, earlier.runId!, [BLOCK] as HarnessRun['followups']);

      const followUp = `/conversations/${earlier.conversationId}/messages/stream`;
      const send = (key: string) =>
        http!.post(
          followUp,
          'session',
          { ...BODY, protocol: 'agui' },
          { 'idempotency-key': key },
        );
      const first = await send(FIRST_KEY);
      expect(first.status).to.equal(200);
      const picked = await handleOf(first);
      expect(picked.runId).to.be.a('string').and.not.equal(earlier.runId);

      // The answer to the first send was lost: the same key, while its run still runs, is that run.
      const again = await send(FIRST_KEY);
      expect(again.status).to.equal(200);
      expect(await handleOf(again)).to.deep.equal(picked);
      expect(
        logged(http.lines, 'admission.accepted').map(
          (line) => line['replayed'],
        ),
      ).to.deep.equal([false, false, true]);

      // A pick under another key, once that run is done, is a second use of the choice.
      finish(http, picked.runId!);
      const other = await send(OTHER_KEY);
      expect(other.status).to.equal(409);
      expect(await other.text()).to.include('This choice was already used');
      const runs = [...runsOf(http).values()].filter((r) => r.orgId === ORG);
      expect(
        runs.map((r) => r.runId).sort(),
        'no run for the refused pick',
      ).to.deep.equal([earlier.runId, picked.runId].sort());
    });
  });
});
