/**
 * An answer that used a deleted record is removed whole: the server stores only `sourceRemoved: true`, and the chat
 * words it in place of the answer in the reader's language.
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
  it('reads only `true` as removed; an older object value or anything else is not', () => {
    expect(sourceRemovedOf(true)).toBe(true);
    expect(sourceRemovedOf({ scope: 'part' })).toBe(false);
    expect(sourceRemovedOf({ scope: 'whole' })).toBe(false);
    expect(sourceRemovedOf('true')).toBe(false);
    expect(sourceRemovedOf(undefined)).toBe(false);
  });

  it('says the answer was removed, with Ask again only when given one', () => {
    render(<Theme><SourceRemovedNotice /></Theme>);
    expect(screen.getByTestId('source-removed-notice').textContent).toContain(
      'This answer was removed because a file it used was deleted.',
    );
    expect(screen.queryByRole('button')).toBeNull();
    cleanup();
    const onAskAgain = vi.fn();
    render(<Theme><SourceRemovedNotice onAskAgain={onAskAgain} /></Theme>);
    screen.getByRole('button', { name: 'Ask again' }).click();
    expect(onAskAgain).toHaveBeenCalledTimes(1);
  });

  it('has its words in every language the app ships, and no partial-removal line', async () => {
    for (const locale of LOCALES) {
      const words = (await import(`@/lib/i18n/locales/${locale}.json`)).default.chat.sourceRemoved;
      expect(Object.keys(words), locale).toEqual(['notice']);
      expect(typeof words.notice, locale).toBe('string');
    }
  });

  it("carries the saved answer's flag onto its row", () => {
    const base = {
      contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [],
      createdAt: '2026-12-11T00:00:00.000Z', updatedAt: '2026-12-11T00:00:00.000Z',
    };
    const loaded = loadHistoricalMessages([
      { ...base, _id: 'u1', messageType: 'user_query', content: 'pay?' },
      { ...base, _id: 'b1', messageType: 'bot_response', content: '', sourceRemoved: true },
    ] as unknown as ConversationMessage[]);
    const row = loaded.messages.find((m) => m.role === 'assistant');
    expect((row?.metadata?.custom as Record<string, unknown>).sourceRemoved).toBe(true);
  });
});
