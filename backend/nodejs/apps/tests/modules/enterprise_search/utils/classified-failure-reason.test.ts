import { expect } from 'chai';
import {
  buildAIResponseMessage,
  classifiedFailureChange,
  CUT_OFF_FAIL_REASON,
  recordClassifiedFailureOnSession,
} from '../../../../src/modules/enterprise_search/utils/utils';
import { ownersRunFailures } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions';
import { hiddenRowFor } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';

/**
 * A cut-off answer (`answer_cut_off`) keeps the text the model had shown in its message row, which is checked per
 * record for every reader. The session's failure record (`failReason`, `conversationErrors`) is returned to the owner
 * without that check, so it must never carry the model's text: once the owner loses a cited record the row is hidden,
 * and the text must not survive beside it.
 */
describe('a failed answer records a fixed reason on its session, never the model text', () => {
  const PARTIAL = 'Q3 revenue for Project Falcon was $4.2M per the board memo [1] and';
  const cutOff = (errorCode: string) =>
    ({ answer: PARTIAL, answerMatchType: 'Error', errorCode, citations: [], confidence: 'Low' }) as unknown as Parameters<
      typeof classifiedFailureChange
    >[0];

  for (const code of ['answer_cut_off', 'answer_cut_off_cpu']) {
    it(`${code}: the run change and the owner's view of the session carry the fixed reason`, () => {
      const change = classifiedFailureChange(cutOff(code));
      expect(change.failReason).to.equal(CUT_OFF_FAIL_REASON);
      expect(change.appendError?.message).to.equal(CUT_OFF_FAIL_REASON);
      expect(JSON.stringify(change)).not.to.contain('Falcon');
      const ownerView = ownersRunFailures(
        { userId: 'owner', failReason: change.failReason, conversationErrors: [{ ...change.appendError, requestedBy: 'owner' }] },
        'owner',
      );
      expect(ownerView.failReason).to.equal(CUT_OFF_FAIL_REASON);
      expect(JSON.stringify(ownerView)).not.to.contain('Falcon');
      // The row keeps the partial answer (shown under the notice) and is the only place it lives: hidden per record.
      const row = buildAIResponseMessage({ data: cutOff(code), statusCode: 200 } as never);
      expect(row.messageType).to.equal('error');
      expect(row.content).to.equal(PARTIAL);
      const hidden = hiddenRowFor(
        { _id: 'r1', messageType: 'error', content: PARTIAL, authorUserId: 'owner' } as never,
        { verdict: 'hidden', reason: 'no_access' } as never,
        { userId: 'owner', ownerId: 'owner' },
      );
      expect(hidden.content).not.to.contain('Falcon');
    });

    it(`${code}: the classic save path records the same fixed reason`, () => {
      const conversation = { userId: 'owner', conversationErrors: [] } as unknown as Parameters<
        typeof recordClassifiedFailureOnSession
      >[0];
      recordClassifiedFailureOnSession(conversation, cutOff(code));
      expect(JSON.stringify(conversation)).not.to.contain('Falcon');
      expect((conversation as { failReason?: string }).failReason).to.equal(CUT_OFF_FAIL_REASON);
    });
  }

  it('any other error answer keeps its own fixed sentence as the reason', () => {
    const words = 'The local AI model took too long to start answering. Try again or ask a shorter question.';
    const change = classifiedFailureChange({ ...cutOff('model_timeout_cpu'), answer: words } as never);
    expect(change.failReason).to.equal(words);
  });
});
