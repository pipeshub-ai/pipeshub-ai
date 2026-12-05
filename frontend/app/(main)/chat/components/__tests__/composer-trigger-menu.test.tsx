import React, { useState } from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { ComposerTriggerContext, ComposerTriggerMenu } from '@/chat/chat-extension';
import type { MentionMenuItem } from '@/chat/utils/mention-groups';

// A host's trigger hook, swapped in for the default: `#word` at the start of a word lists the rows that contain `word`.
const host = vi.hoisted(() => ({
  rows: [] as { key: string; label: string }[],
  picked: [] as string[],
  seen: [] as boolean[],
}));

vi.mock('@/config', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/config')>();
  return {
    ...actual,
    chatSlots: {
      ...actual.chatSlots,
      useComposerTrigger: (ctx: ComposerTriggerContext): ComposerTriggerMenu | null => {
        host.seen.push(ctx.enabled);
        if (!ctx.enabled) return null;
        const found = /(^|\s)#([\p{L}\p{N}][^\s#]*)?$/u.exec(ctx.value.slice(0, ctx.caret));
        if (!found) return null;
        const query = found[2] ?? '';
        const start = ctx.caret - query.length - 1;
        const items: MentionMenuItem[] = host.rows
          .filter((row) => row.label.toLowerCase().includes(query.toLowerCase()))
          .map((row) => ({ key: row.key, label: row.label, value: row.key, checkbox: <span data-testid={`box-${row.key}`} /> }));
        return {
          start,
          typed: `#${query}`,
          query,
          groups: [{ key: 'rows', items, limit: 100, status: 'ready', noMore: true }],
          footer: null,
          label: 'Stub suggestions',
          onPick: (item) => host.picked.push(item.key),
        };
      },
    },
  };
});

import { MentionComposerField } from '../mention-composer-field';

function Composer({ onKeyDown, readOnly = false }: { onKeyDown?: (e: React.KeyboardEvent) => void; readOnly?: boolean }) {
  const [value, setValue] = useState('');
  return (
    <Theme>
      <MentionComposerField
        value={value}
        mentions={[]}
        onChange={setValue}
        onMentionsChange={() => {}}
        onKeyDown={onKeyDown}
        readOnly={readOnly}
        aria-label="composer"
      />
    </Theme>
  );
}

const field = () => screen.getByLabelText('composer') as HTMLTextAreaElement;
const type = (value: string) => {
  fireEvent.change(field(), { target: { value } });
};

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.scrollTo = vi.fn() as unknown as typeof Element.prototype.scrollTo;
});

afterEach(() => {
  cleanup();
  host.rows = [];
  host.picked = [];
  host.seen = [];
});

describe('a host trigger menu in the composer', () => {
  it('opens at a trigger the host recognises, filters, and shows nothing for a typed word the host ignores', async () => {
    host.rows = [{ key: 'a', label: 'Legal review' }, { key: 'b', label: 'Finance' }];
    render(<Composer />);
    type('C#');
    expect(screen.queryByRole('listbox')).toBeNull();
    type('#');
    expect(await screen.findAllByRole('option')).toHaveLength(2);
    // The host names the list, and draws its own checkbox in each row.
    expect(screen.getByRole('listbox', { name: 'Stub suggestions' })).toBeTruthy();
    expect(screen.getByTestId('box-a')).toBeTruthy();
    type('#leg');
    await waitFor(() => expect(screen.getAllByRole('option')).toHaveLength(1));
    expect(field().value).toBe('#leg');
  });

  it('opens no menu when the host lists no rows, and leaves the typed text', () => {
    render(<Composer />);
    type('#leg');
    expect(screen.queryByRole('listbox')).toBeNull();
    expect(field().value).toBe('#leg');
  });

  it('keeps the menu open after a pick, hands the pick to the host, and drops the typed text when the menu closes', async () => {
    host.rows = [{ key: 'a', label: 'Legal review' }, { key: 'b', label: 'Legal hold' }];
    render(<Composer />);
    type('see #leg');
    fireEvent.click(await screen.findByRole('option', { name: /Legal review/ }));
    fireEvent.click(await screen.findByRole('option', { name: /Legal hold/ }));
    expect(host.picked).toEqual(['a', 'b']);
    expect(screen.getAllByRole('option')).toHaveLength(2);
    expect(field().value).toBe('see #leg');
    fireEvent.keyDown(field(), { key: 'Escape' });
    await waitFor(() => expect(field().value).toBe('see '));
    expect(screen.queryByRole('listbox')).toBeNull();
  });

  it('Escape closes the menu and leaves the text when nothing was picked', async () => {
    host.rows = [{ key: 'a', label: 'Legal review' }];
    render(<Composer />);
    type('#leg');
    await screen.findByRole('listbox');
    fireEvent.keyDown(field(), { key: 'Escape' });
    expect(screen.queryByRole('listbox')).toBeNull();
    expect(field().value).toBe('#leg');
    expect(host.picked).toEqual([]);
  });

  it('Enter with no row highlighted picks nothing and is left to the field; arrows highlight, then Enter picks', async () => {
    host.rows = [{ key: 'a', label: 'Legal review' }, { key: 'b', label: 'Legal hold' }];
    const keys: string[] = [];
    render(<Composer onKeyDown={(e) => keys.push(e.key)} />);
    type('#leg');
    await screen.findByRole('listbox');
    expect(screen.getAllByRole('option').every((row) => row.getAttribute('aria-selected') === 'false')).toBe(true);
    fireEvent.keyDown(field(), { key: 'Enter' });
    expect(host.picked).toEqual([]);
    expect(keys).toEqual(['Enter']);
    fireEvent.keyDown(field(), { key: 'ArrowDown' });
    fireEvent.keyDown(field(), { key: 'ArrowDown' });
    fireEvent.keyDown(field(), { key: 'Enter' });
    expect(host.picked).toEqual(['b']);
    expect(keys).toEqual(['Enter']);
  });

  it('is off in a read-only field', () => {
    host.rows = [{ key: 'a', label: 'Legal review' }];
    render(<Composer readOnly />);
    expect(host.seen.every((enabled) => !enabled)).toBe(true);
  });
});
