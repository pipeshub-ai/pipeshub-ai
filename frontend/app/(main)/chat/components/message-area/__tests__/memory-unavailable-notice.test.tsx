/**
 * When the memory policy or the person's memory switch could not be read as a turn started, the turn went without
 * memory: the answer says so once, instead of looking like memory was simply off.
 */
import React from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import '@/lib/__tests__/test-i18n';
import type { MessagePart } from '../../../types';
import { RunNotices } from '../agent-activity';

afterEach(() => cleanup());

const UNCHECKED: MessagePart = { type: 'notice', code: 'memory_unavailable', runId: 'run-1' };

describe('the memory-unavailable notice on an answer', () => {
  it('says once that memory could not be checked when the answer started', async () => {
    await i18n.changeLanguage('en-US');
    render(<Theme><RunNotices parts={[UNCHECKED, { ...UNCHECKED }, { type: 'text', content: 'Done.', isFinal: true }]} /></Theme>);
    expect(screen.getAllByRole('note').map((note) => note.textContent)).toEqual([
      "Your memory couldn't be checked when this answer started, so it may have missed things you told it before.",
    ]);
  });
});
