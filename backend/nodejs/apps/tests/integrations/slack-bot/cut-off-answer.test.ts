import 'reflect-metadata';
import { expect } from 'chai';
import { CUT_OFF_FAIL_REASON } from '../../../src/modules/enterprise_search/utils/cut-off-answer';
import { slackFailureText, type BotResponse } from '../../../src/integrations/slack-bot/src/helpers';

/**
 * A cut-off answer's row holds the model's partial text. Slack posts a failed turn through its error path (escaped,
 * cut short, no sources), so for a cut-off answer it posts the fixed notice only: never the fragment as if it were
 * the answer. Any other failed row still posts its own sentence.
 */
describe('Slack: a failed turn', () => {
  const partial = 'Q3 revenue for Project Falcon was $4.2M per the board memo [1] and';

  for (const errorCode of ['answer_cut_off', 'answer_cut_off_cpu']) {
    it(`${errorCode}: posts the cut-off notice, not the partial text`, () => {
      const text = slackFailureText({ messageType: 'error', content: partial, errorCode } as BotResponse);
      expect(text).to.equal(CUT_OFF_FAIL_REASON);
      expect(text).not.to.contain('Falcon');
      expect(text).to.match(/cut off/);
    });
  }

  it('any other failure posts its own words', () => {
    const words = 'The AI model took too long to start answering. Try again, or ask a shorter question.';
    const text = slackFailureText({ messageType: 'error', content: words, errorCode: 'model_timeout' } as BotResponse);
    expect(text).to.contain('took too long to start answering');
  });
});
