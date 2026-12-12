/**
 * A deleted record's text left a saved answer: the server stores only `sourceRemoved: { scope }`, and the chat words
 * it above the answer in the reader's language.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { ConversationMessage } from '../../../types';

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const { SourceRemovedNotice, sourceRemovedOf } = await import('../source-removed-notice');
const { loadHistoricalMessages } = await import('../../../runtime');

const LOCALES = ['en-US', 'en-IN', 'de-DE', 'es-ES', 'hi-IN', 'ko-KR', 'zh-CN', 'zh-SG', 'zh-TW', 'cs-CZ'];

afterEach(cleanup);

describe('the source-removed notice', () => {
  it('reads only a known scope from the saved flag', () => {
    expect(sourceRemovedOf({ scope: 'part' })).toBe('part');
    expect(sourceRemovedOf({ scope: 'whole' })).toBe('whole');
    expect(sourceRemovedOf({ scope: 'other' })).toBe(null);
    expect(sourceRemovedOf(undefined)).toBe(null);
  });

  it('says whether part or all of the answer went', () => {
    render(<Theme><SourceRemovedNotice scope="part" /></Theme>);
    expect(screen.getByTestId('source-removed-notice').textContent).toContain(
      'Part of this answer came from a source that was deleted, so that part was removed.',
    );
    cleanup();
    render(<Theme><SourceRemovedNotice scope="whole" /></Theme>);
    expect(screen.getByTestId('source-removed-notice').textContent).toContain(
      'This answer came only from sources that were deleted, so it was removed.',
    );
  });

  it('has its words in every language the app ships', async () => {
    for (const locale of LOCALES) {
      const words = (await import(`@/lib/i18n/locales/${locale}.json`)).default.chat.sourceRemoved;
      expect(typeof words.part, locale).toBe('string');
      expect(typeof words.whole, locale).toBe('string');
    }
  });

  it("carries the saved answer's flag onto its row", () => {
    const base = {
      contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [],
      createdAt: '2026-12-11T00:00:00.000Z', updatedAt: '2026-12-11T00:00:00.000Z',
    };
    const loaded = loadHistoricalMessages([
      { ...base, _id: 'u1', messageType: 'user_query', content: 'pay?' },
      { ...base, _id: 'b1', messageType: 'bot_response', content: '[1].', sourceRemoved: { scope: 'whole' } },
    ] as unknown as ConversationMessage[]);
    const row = loaded.messages.find((m) => m.role === 'assistant');
    expect((row?.metadata?.custom as Record<string, unknown>).sourceRemoved).toEqual({ scope: 'whole' });
  });
});
