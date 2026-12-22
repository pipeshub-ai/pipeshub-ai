import { describe, expect, it } from 'vitest';
import { answerErrorText } from '../harness-errors';

describe('an error answer for a gateway budget refusal', () => {
  it('has no canned wording of its own, so the server own message stays on screen', () => {
    // The worker words this refusal ("Your usage limit for AI models has been reached ... Ask a workspace admin")
    // under the code budget_exceeded. A canned line for an unknown code would replace it, or show a generic one.
    expect(answerErrorText('budget_exceeded')).toBeNull();
  });

  it('still words a provider out-of-credit answer from its code', () => {
    expect(answerErrorText('quota_exceeded')).toMatch(/credit|limit|quota/i);
  });
});
