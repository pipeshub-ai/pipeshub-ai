/**
 * A saved error answer shows the provider's reason it kept (`errorDetail`) after the reader's words for its code,
 * as the live answer did, so a reload still says why the model call failed.
 */
import { describe, expect, it } from 'vitest';
import '@/lib/__tests__/test-i18n';
import { answerErrorText } from '../harness-errors';
import { loadHistoricalMessages } from '../runtime';
import type { ConversationMessage } from '../types';

const question = { _id: 'u1', messageType: 'user_query', content: 'hi', createdAt: '2026-11-30T12:40:00Z' };

describe("a saved error answer with the provider's reason", () => {
  it('reads the words for its code, then the reason', () => {
    const { messages } = loadHistoricalMessages([
      question,
      {
        _id: 'e1',
        messageType: 'error',
        content: 'worker text',
        errorCode: 'auth_error',
        errorDetail: 'Incorrect API key provided',
        createdAt: '2026-11-30T12:41:00Z',
      },
    ] as ConversationMessage[]);
    expect(messages[1]?.content).toEqual([
      { type: 'text', text: `${answerErrorText('auth_error')}\n\nThe provider said: Incorrect API key provided` },
    ]);
  });

  it("keeps the server's words for a code the web app does not word, then the reason", () => {
    const { messages } = loadHistoricalMessages([
      question,
      {
        _id: 'e1',
        messageType: 'error',
        content: 'Your usage limit for AI models has been reached.',
        errorCode: 'budget_exceeded',
        errorDetail: 'Budget has been exceeded!',
        createdAt: '2026-11-30T12:41:00Z',
      },
    ] as ConversationMessage[]);
    expect(messages[1]?.content).toEqual([
      {
        type: 'text',
        text: 'Your usage limit for AI models has been reached.\n\nThe provider said: Budget has been exceeded!',
      },
    ]);
  });

  it('reads as before without one', () => {
    const { messages } = loadHistoricalMessages([
      question,
      { _id: 'e1', messageType: 'error', content: 'worker text', errorCode: 'auth_error', createdAt: '2026-11-30T12:41:00Z' },
    ] as ConversationMessage[]);
    expect(messages[1]?.content).toEqual([{ type: 'text', text: answerErrorText('auth_error') }]);
  });
});
