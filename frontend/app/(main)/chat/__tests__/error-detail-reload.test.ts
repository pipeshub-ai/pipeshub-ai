/**
 * A saved error answer shows the provider's reason it kept (`errorDetail`) after its words, as the live answer
 * did, so a reload still says why the model call failed.
 */
import { describe, expect, it } from 'vitest';
import '@/lib/__tests__/test-i18n';
import { loadHistoricalMessages } from '../runtime';
import type { ConversationMessage } from '../types';

const question = { _id: 'u1', messageType: 'user_query', content: 'hi', createdAt: '2026-11-30T12:40:00Z' };
const failed = (fields: Record<string, unknown>) =>
  loadHistoricalMessages([
    question,
    {
      _id: 'e1',
      messageType: 'error',
      // A gateway's budget refusal: a code the web app does not word, so the saved words are the ones shown.
      content: 'Your usage limit for AI models has been reached.',
      errorCode: 'budget_exceeded',
      createdAt: '2026-11-30T12:41:00Z',
      ...fields,
    },
  ] as ConversationMessage[]).messages[1]?.content;

describe("a saved error answer with the provider's reason", () => {
  it('reads its words, then the reason', () => {
    expect(failed({ errorDetail: 'Budget has been exceeded!' })).toEqual([
      {
        type: 'text',
        text: 'Your usage limit for AI models has been reached.\n\nThe provider said: Budget has been exceeded!',
      },
    ]);
  });

  it('reads as before without one', () => {
    expect(failed({})).toEqual([{ type: 'text', text: 'Your usage limit for AI models has been reached.' }]);
  });
});
