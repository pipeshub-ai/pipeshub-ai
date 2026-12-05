import React, { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { ComposerTriggerContext, ComposerTriggerMenu } from '@/chat/chat-extension';

const host = vi.hoisted(() => ({ seen: [] as boolean[] }));

vi.mock('@/config', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/config')>();
  return {
    ...actual,
    chatSlots: {
      ...actual.chatSlots,
      useComposerTrigger: (ctx: ComposerTriggerContext): ComposerTriggerMenu | null => {
        host.seen.push(ctx.enabled);
        if (!ctx.enabled || !ctx.value.startsWith('#')) return null;
        return {
          start: 0,
          typed: ctx.value,
          query: ctx.value.slice(1),
          groups: [{ key: 'rows', items: [{ key: 'a', label: 'Legal review', value: 'a' }], limit: 100, status: 'ready', noMore: true }],
          onPick: () => {},
        };
      },
    },
  };
});

import { MentionComposerField } from '../mention-composer-field';

function Composer({ listboxControls }: { listboxControls?: string }) {
  const [value, setValue] = useState('');
  return (
    <Theme>
      <MentionComposerField
        value={value}
        mentions={[]}
        onChange={setValue}
        onMentionsChange={() => {}}
        listboxControls={listboxControls}
        aria-label="composer"
      />
    </Theme>
  );
}

afterEach(() => {
  cleanup();
  host.seen = [];
});

describe('a host trigger menu beside another listbox the field drives', () => {
  it('is not asked, and does not open, while that listbox is open', () => {
    render(<Composer listboxControls="slash-menu" />);
    fireEvent.change(screen.getByLabelText('composer'), { target: { value: '#leg' } });
    expect(host.seen.every((enabled) => !enabled)).toBe(true);
    expect(screen.queryByRole('listbox')).toBeNull();
  });

  it('opens as usual when no other listbox is open', async () => {
    render(<Composer />);
    fireEvent.change(screen.getByLabelText('composer'), { target: { value: '#leg' } });
    expect(await screen.findByRole('listbox')).toBeTruthy();
  });
});
