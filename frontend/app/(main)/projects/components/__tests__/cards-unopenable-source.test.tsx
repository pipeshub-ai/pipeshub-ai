/**
 * A project's settings list a source the person can't open (the server sent it without a name, `unavailable`), so an
 * editor sees it is there and can remove it, under "A source you can't open", never a name or a blank. Saving another
 * change sends it back as it came. The server says nothing about what it is, so whatever it is, it is listed with the
 * connectors.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { AppliedFilters } from '@/chat/types';

const api = vi.hoisted(() => ({ listCollectionsForChat: vi.fn(), getNodeChildren: vi.fn() }));
vi.mock('@/chat/api', () => ({
  ChatApi: { listCollectionsForChat: (...args: unknown[]) => api.listCollectionsForChat(...args) },
}));
vi.mock('@/app/(main)/knowledge-base/api', () => ({
  KnowledgeHubApi: { getNodeChildren: (...args: unknown[]) => api.getNodeChildren(...args) },
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { useChatStore } from '@/chat/store';
import { CollectionsCard } from '../collections-card';
import { ConnectorsCard } from '../connectors-card';

const CANT_OPEN = "A source you can't open";
const shown = () =>
  [
    document.body.innerHTML,
    ...[...document.querySelectorAll('[aria-label],[title],[alt]')].flatMap((el) =>
      ['aria-label', 'title', 'alt'].map((a) => el.getAttribute(a) ?? '')
    ),
  ].join('\n');

beforeEach(() => {
  api.getNodeChildren.mockReset().mockResolvedValue({ items: [], nodes: [], breadcrumbs: [] });
  useChatStore.setState({ collectionMetaCache: {}, collectionNamesCache: {} });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

/** The row (and its checkbox) of the root that shows this text. */
const rowOf = (text: string) => {
  let el: HTMLElement | null = screen.getByText(text);
  while (el && within(el).queryAllByRole('checkbox').length === 0) el = el.parentElement;
  return within(el as HTMLElement).getAllByRole('checkbox')[0];
};

describe('the Collections card', () => {
  const applied: AppliedFilters = {
    apps: [],
    kb: [{ id: 'kb-notes', name: 'Launch Notes', nodeType: 'app', connector: 'KB' }],
  };

  beforeEach(() => {
    // The person's own list: Board Only is not in it.
    api.listCollectionsForChat.mockResolvedValue({
      knowledgeBases: [{ id: 'kb-notes', name: 'Launch Notes', nodeType: 'app', origin: 'COLLECTION', connector: 'KB', hasChildren: true }],
      nextCursor: null,
    });
  });

  it("shows a saved folder whose name the server could not check as loading, never its id", async () => {
    render(
      <Theme>
        <CollectionsCard
          knowledgeScope={{ apps: [], kb: ['kb-notes'], records: ['folder-plans'] }}
          appliedFilters={{ ...applied, records: [{ id: 'folder-plans', name: '', nodeType: 'folder', connector: 'KB' }] }}
          canEdit
          onChange={vi.fn()}
        />
      </Theme>
    );
    await waitFor(() => expect(screen.getByText('Launch Notes')).toBeTruthy());
    expect(screen.getByText('Loading…')).toBeTruthy();
    expect(screen.queryByText(CANT_OPEN)).toBeNull();
    expect(shown()).not.toContain('folder-plans');
  });

  it('never saves the loading label as its name, after a removal that failed', async () => {
    const onChange = vi.fn();
    const props = {
      knowledgeScope: { apps: [], kb: ['kb-notes'], records: ['folder-plans'] },
      appliedFilters: { ...applied, records: [{ id: 'folder-plans', name: '', nodeType: 'folder', connector: 'KB' }] },
      canEdit: true,
      onChange,
    };
    const view = render(<Theme><CollectionsCard {...props} /></Theme>);
    await waitFor(() => expect(screen.getByText('Launch Notes')).toBeTruthy());
    fireEvent.click(rowOf('Loading…'));
    // The removal failed: the saved selection is back.
    view.rerender(<Theme><CollectionsCard {...props} appliedFilters={{ ...props.appliedFilters }} /></Theme>);
    fireEvent.click(rowOf('Launch Notes'));
    const patch = onChange.mock.calls.at(-1)?.[0];
    expect(patch.appliedFilters.records).toEqual([expect.objectContaining({ id: 'folder-plans', name: '' })]);
    expect(JSON.stringify(useChatStore.getState())).not.toContain('Loading…');
  });
});

describe('the Connectors card', () => {
  const HIDDEN = 'hidden-0123456789abcdef';
  const withHidden = {
    knowledgeScope: { apps: ['app-jira'], kb: [], records: [HIDDEN] },
    appliedFilters: {
      apps: [{ id: 'app-jira', name: 'Jira', nodeType: 'app', connector: 'JIRA' }],
      kb: [],
      records: [{ id: HIDDEN, name: '', nodeType: 'hidden', connector: '', unavailable: true }],
    } as AppliedFilters,
  };
  const renderCard = async (onChange = vi.fn()) => {
    api.listCollectionsForChat.mockResolvedValue({
      knowledgeBases: [{ id: 'app-jira', name: 'Jira', nodeType: 'app', connector: 'JIRA', hasChildren: true }],
      nextCursor: null,
    });
    render(<Theme><ConnectorsCard {...withHidden} canEdit onChange={onChange} /></Theme>);
    await waitFor(() => expect(screen.getByText('Jira')).toBeTruthy());
    return onChange;
  };

  it("lists a source they can't open, ticked, under the shared label, and removes it when unticked", async () => {
    const onChange = await renderCard();
    expect(shown()).not.toContain(HIDDEN);
    const box = rowOf(CANT_OPEN);
    expect(box.getAttribute('data-state') ?? box.getAttribute('aria-checked')).toMatch(/^(checked|true)$/);
    fireEvent.click(box);
    const patch = onChange.mock.calls.at(-1)?.[0];
    expect(patch.knowledgeScope).toMatchObject({ apps: ['app-jira'], records: [] });
    expect(patch.appliedFilters.records).toEqual([]);
  });

  it('still lists it after a lookup of its place was refused', async () => {
    const refused = { name: '', nodeType: 'hidden', connector: '', ancestorIds: [], unavailable: true };
    useChatStore.setState({ collectionMetaCache: { [HIDDEN]: refused } });
    await renderCard();
    expect(screen.getByText(CANT_OPEN)).toBeTruthy();
  });

  it('sends it back as it came when another change is saved', async () => {
    const onChange = await renderCard();
    fireEvent.click(rowOf('Jira'));
    const patch = onChange.mock.calls.at(-1)?.[0];
    expect(patch.knowledgeScope).toMatchObject({ apps: [], records: [HIDDEN] });
    expect(patch.appliedFilters.records).toEqual([expect.objectContaining({ id: HIDDEN, name: '', nodeType: 'hidden' })]);
  });

  it('never saves the loading label as a saved folder\'s name, after a removal that failed', async () => {
    api.listCollectionsForChat.mockResolvedValue({
      knowledgeBases: [{ id: 'app-jira', name: 'Jira', nodeType: 'app', connector: 'JIRA', hasChildren: true }],
      nextCursor: null,
    });
    const onChange = vi.fn();
    const props = {
      knowledgeScope: { apps: ['app-jira'], kb: [], records: ['folder-epics'] },
      appliedFilters: {
        apps: [{ id: 'app-jira', name: 'Jira', nodeType: 'app', connector: 'JIRA' }],
        kb: [],
        records: [{ id: 'folder-epics', name: '', nodeType: 'folder', connector: 'JIRA' }],
      },
      canEdit: true,
      onChange,
    };
    const view = render(<Theme><ConnectorsCard {...props} /></Theme>);
    await waitFor(() => expect(screen.getByText('Jira')).toBeTruthy());
    fireEvent.click(rowOf('Loading…'));
    view.rerender(<Theme><ConnectorsCard {...props} appliedFilters={{ ...props.appliedFilters }} /></Theme>);
    fireEvent.click(rowOf('Jira'));
    const patch = onChange.mock.calls.at(-1)?.[0];
    expect(patch.appliedFilters.records).toEqual([expect.objectContaining({ id: 'folder-epics', name: '' })]);
    expect(JSON.stringify(useChatStore.getState())).not.toContain('Loading…');
  });
});
