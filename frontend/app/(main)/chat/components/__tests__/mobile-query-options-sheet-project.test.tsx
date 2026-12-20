/**
 * In a project chat on a phone, "More options" → "Connectors, collections & actions" is the project's own panel, as
 * on a desktop: it lists the project's sources ("A source you can't open" for one the person can't open), its button
 * says "Reset to project defaults", and nothing outside the project can be picked there. The org-wide pickers (the
 * assistant's collections list, the agent-mode resources panel) are never offered in a project chat; a pick in them
 * went to the chat's own filters, not the project's.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

const api = vi.hoisted(() => ({ getNodeChildren: vi.fn(), searchNodes: vi.fn() }));
vi.mock('@/app/(main)/knowledge-base/api', () => ({
  KnowledgeHubApi: {
    getNodeChildren: (...args: unknown[]) => api.getNodeChildren(...args),
    searchNodes: (...args: unknown[]) => api.searchNodes(...args),
  },
}));
vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));
vi.mock('@/app/components/ui/mobile-bottom-sheet', () => ({
  MobileBottomSheet: ({ open, title, onBack, children }: { open: boolean; title: string; onBack?: () => void; children: React.ReactNode }) =>
    open ? <section aria-label={title}>{onBack ? <button onClick={onBack}>Back</button> : null}{children}</section> : null,
}));
// The org-wide pickers, each with what a pick there did: a collection outside the project into the chat's filters.
const orgWide = vi.hoisted(() => (label: string) =>
  function OrgWide({ onSelectionChange }: { onSelectionChange?: (next: { apps: string[]; kb: string[] }) => void }) {
    return (
      <div>
        {label}
        <button onClick={() => onSelectionChange?.({ apps: [], kb: ['private-kb'] })}>Private collection</button>
      </div>
    );
  });
vi.mock('@/chat/components/chat-panel/expansion-panels/connectors-collections/collections-tab', () => ({
  CollectionsTab: orgWide('org-wide collections'),
}));
vi.mock('@/chat/components/chat-panel/expansion-panels/universal-agent-resources-panel', () => ({
  UniversalAgentResourcesPanel: orgWide('org-wide agent resources'),
}));
vi.mock('@/chat/components/chat-panel/expansion-panels/model-selector/model-selector-panel', () => ({ ModelSelectorPanel: () => null }));

import { Theme } from '@radix-ui/themes';
import { useChatStore } from '@/chat/store';
import type { QueryMode } from '@/chat/types';
import { MobileQueryOptionsSheet } from '@/chat/components/chat-panel/expansion-panels/mobile-query-options-sheet';

const CANT_OPEN = "A source you can't open";

beforeEach(() => {
  api.getNodeChildren.mockImplementation(() => new Promise(() => {}));
  api.searchNodes.mockImplementation(() => new Promise(() => {}));
  useChatStore.setState({
    projectScope: {
      projectId: 'p1',
      connectors: [],
      knowledgeCollectionRows: [
        { id: 'kb-notes', name: 'Launch Notes', sourceType: 'KB' },
        { id: 'kb-board', name: '', sourceType: 'KB', unavailable: true },
      ],
      knowledgeDefaults: { apps: [], kb: ['kb-notes', 'kb-board'] },
      linkedKnowledgeBaseId: null,
      toolGroups: [],
      mcpGroups: [],
      toolCatalogFullNames: [],
    },
    projectKnowledgeScope: null,
    collectionMetaCache: {
      'kb-notes': { name: 'Launch Notes', nodeType: 'app', connector: 'KB', ancestorIds: [] },
      'kb-board': { name: '', nodeType: 'app', connector: 'KB', unavailable: true },
    },
    collectionNamesCache: { 'kb-notes': 'Launch Notes' },
  } as never);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function openSheet(mode: QueryMode, onSelectionChange = vi.fn()) {
  useChatStore.getState().setQueryMode(mode);
  render(
    <Theme>
      <MobileQueryOptionsSheet open onOpenChange={() => {}} isProjectChat selection={{ apps: [], kb: [] }} onSelectionChange={onSelectionChange} />
    </Theme>
  );
  return onSelectionChange;
}

describe('the phone sheet in a project chat', () => {
  for (const mode of ['chat', 'agent'] as const) {
    it(`in ${mode} mode lists the project's sources, as the desktop panel does, and resets to the project's`, () => {
      const onSelectionChange = openSheet(mode);
      // One way in, the project's panel; neither org-wide picker is offered.
      expect(screen.queryByText(/Connectors and Collections/i)).toBeNull();
      fireEvent.click(screen.getByTestId('mobile-project-resources'));
      expect(screen.queryByText(/org-wide/)).toBeNull();
      fireEvent.click(screen.getByRole('tab', { name: /collections/i }));
      const sheet = screen.getByRole('region', { name: 'Connectors, collections & actions' });
      expect(within(sheet).getByText('Launch Notes')).toBeTruthy();
      expect(within(sheet).getByText(CANT_OPEN)).toBeTruthy();
      expect(within(sheet).queryByText('Private collection')).toBeNull();
      expect(within(sheet).getByRole('button', { name: 'Reset to project defaults' })).toBeTruthy();
      expect(within(sheet).queryByRole('button', { name: 'Reset to defaults' })).toBeNull();
      expect(onSelectionChange).not.toHaveBeenCalled();
    });
  }

  it("a pick there narrows only the project's own sources, never the chat's filters", () => {
    const onSelectionChange = openSheet('chat');
    fireEvent.click(screen.getByTestId('mobile-project-resources'));
    fireEvent.click(screen.getByRole('tab', { name: /collections/i }));
    // Untick Launch Notes: the question is narrowed to what is left of the project's own sources.
    const row = screen.getByText('Launch Notes').closest('[class*="rt-Flex"]') as HTMLElement;
    fireEvent.click(within(row.parentElement as HTMLElement).getAllByRole('checkbox')[0]);
    const narrowed = useChatStore.getState().projectKnowledgeScope;
    expect(narrowed?.kb ?? []).not.toContain('kb-notes');
    for (const id of narrowed?.kb ?? []) expect(['kb-notes', 'kb-board']).toContain(id);
    expect(onSelectionChange).not.toHaveBeenCalled();
  });

  it('in web search has no sources row, as the desktop composer has no panel', () => {
    openSheet('web-search');
    expect(screen.queryByTestId('mobile-project-resources')).toBeNull();
    expect(screen.queryByText(/Connectors and Collections/i)).toBeNull();
  });

  it('outside a project the sheet is unchanged', () => {
    useChatStore.getState().setQueryMode('chat');
    render(
      <Theme>
        <MobileQueryOptionsSheet open onOpenChange={() => {}} selection={{ apps: [], kb: [] }} onSelectionChange={() => {}} />
      </Theme>
    );
    expect(screen.queryByTestId('mobile-project-resources')).toBeNull();
    fireEvent.click(screen.getByText(/Connectors and Collections/i));
    expect(screen.getByText('org-wide collections')).toBeTruthy();
  });
});
