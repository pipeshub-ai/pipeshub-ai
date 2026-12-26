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
  limit: 100,
  roots: vi.fn(async () => ({ knowledgeBases: [] as unknown[], nextCursor: null })),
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
          groups: [{ key: 'rows', items, limit: host.limit, status: 'ready', noMore: host.limit >= 100 }],
          footer: null,
          label: 'Stub suggestions',
          onPick: (item) => host.picked.push(item.key),
        };
      },
    },
  };
});

vi.mock('@/chat/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/chat/api')>();
  return { ...actual, ChatApi: { ...actual.ChatApi, listCollectionsForChat: host.roots } };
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
  host.limit = 100;
  host.roots.mockClear();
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

  it('drops every token picked from while the menu stayed open, not only the last', async () => {
    host.rows = [{ key: 'a', label: 'Legal review' }, { key: 'f', label: 'Finance' }];
    render(<Composer />);
    type('x #leg');
    fireEvent.click(await screen.findByRole('option', { name: /Legal review/ }));
    type('x #leg #fin');
    fireEvent.click(await screen.findByRole('option', { name: /Finance/ }));
    expect(host.picked).toEqual(['a', 'f']);
    fireEvent.keyDown(field(), { key: 'Escape' });
    await waitFor(() => expect(field().value).toBe('x '));
  });

  it('leaves a picked token alone once the text before it changed, so unpicked text at its old place stays', async () => {
    host.rows = [{ key: 'a', label: 'Legal review' }];
    render(<Composer />);
    type('ab #leg');
    fireEvent.click(await screen.findByRole('option', { name: /Legal review/ }));
    type('xy #leg #leg');
    await screen.findByRole('listbox', { name: 'Stub suggestions' });
    fireEvent.keyDown(field(), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull());
    expect(field().value).toBe('xy #leg #leg');
  });

  it('keeps text typed at a picked token\'s place: only typing on at the end leaves the token to clean up', async () => {
    host.rows = [{ key: 'a', label: 'Legal review' }];
    render(<Composer />);
    type('x #leg');
    fireEvent.click(await screen.findByRole('option', { name: /Legal review/ }));
    // `#leg unpicked ` inserted at 2: the caret ends mid-text, not at the end.
    const el = field();
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(el, 'x #leg unpicked #leg');
    el.setSelectionRange(16, 16);
    fireEvent.change(el);
    // The caret is on no `#` token, so the menu closes, and its cleanup runs.
    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull());
    expect(field().value).toBe('x #leg unpicked #leg');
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

  it('reads a host row keyed like a source as the host\'s own row', async () => {
    host.rows = [{ key: 'source:legal', label: 'Legal review' }];
    render(<Composer />);
    type('#');
    fireEvent.click(await screen.findByRole('option', { name: /Legal review/ }));
    expect(host.picked).toEqual(['source:legal']);
  });

  it('keeps Sources out when a host group opens from its "more" row', async () => {
    host.rows = [{ key: 'a', label: 'Legal review' }, { key: 'b', label: 'Legal hold' }];
    host.limit = 1;
    render(<Composer />);
    type('#');
    fireEvent.click(await screen.findByRole('option', { name: /1 more/ }));
    await waitFor(() => expect(screen.getAllByRole('option')).toHaveLength(2));
    expect(host.roots).not.toHaveBeenCalled();
  });

  it('scrolls the row the first arrow key highlights into view', async () => {
    host.rows = [{ key: 'a', label: 'Legal review' }, { key: 'b', label: 'Legal hold' }];
    render(<Composer />);
    type('#leg');
    await screen.findByRole('listbox');
    vi.mocked(Element.prototype.scrollIntoView).mockClear();
    fireEvent.keyDown(field(), { key: 'ArrowDown' });
    await waitFor(() => expect(Element.prototype.scrollIntoView).toHaveBeenCalled());
  });

  it('takes the typed text away when its menu closes because `@` opened, and starts `@` on a menu of its own', async () => {
    host.rows = [{ key: 'a', label: 'Legal review' }];
    render(<Composer />);
    type('x #leg');
    fireEvent.click(await screen.findByRole('option', { name: /Legal review/ }));
    const hostList = screen.getByRole('listbox', { name: 'Stub suggestions' });
    type('x #leg @');
    await waitFor(() => expect(field().value).toBe('x @'));
    const mentionList = await screen.findByRole('listbox', { name: 'Mention suggestions' });
    expect(hostList.isConnected).toBe(false);
    expect(mentionList.isConnected).toBe(true);
  });

  it('is off in a read-only field', () => {
    host.rows = [{ key: 'a', label: 'Legal review' }];
    render(<Composer readOnly />);
    expect(host.seen.every((enabled) => !enabled)).toBe(true);
  });
});
