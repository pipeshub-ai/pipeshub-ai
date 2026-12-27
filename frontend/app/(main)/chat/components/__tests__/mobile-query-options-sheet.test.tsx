import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/ui/mobile-bottom-sheet', () => ({
  MobileBottomSheet: ({ open, title, onBack, children }: { open: boolean; title: string; onBack?: () => void; children: React.ReactNode }) =>
    open ? <section aria-label={title}>{onBack ? <button onClick={onBack}>Back</button> : null}{children}</section> : null,
}));
vi.mock('@/chat/components/chat-panel/expansion-panels/connectors-collections/collections-tab', () => ({ CollectionsTab: () => <div>collections tab</div> }));
vi.mock('@/chat/components/chat-panel/expansion-panels/agent-scoped-resources-panel', () => ({ AgentScopedResourcesPanel: () => null }));
vi.mock('@/chat/components/chat-panel/expansion-panels/universal-agent-resources-panel', () => ({ UniversalAgentResourcesPanel: () => null }));
vi.mock('@/chat/components/chat-panel/expansion-panels/model-selector/model-selector-panel', () => ({ ModelSelectorPanel: () => null }));
// The filter panel footer from config (empty by default). The mobile sheet must draw it under the collections list, as the desktop panel does.
vi.mock('@/config', () => ({
  FilterPanelFooterExtras: (p: { selection: unknown }) => <div data-testid="footer-extras" data-has-selection={String(Boolean(p.selection))} />,
  useComposerFilterGroups: () => ({ groups: [], chosen: [], clearAll: () => () => undefined }),
}));

import { Theme } from '@radix-ui/themes';
import { useChatStore } from '@/chat/store';
import { MobileQueryOptionsSheet } from '@/chat/components/chat-panel/expansion-panels/mobile-query-options-sheet';

afterEach(cleanup);

describe('the mobile query options sheet, Connectors and Collections page', () => {
  it('draws the filter panel footer extras under the collections list, with the same selection', () => {
    useChatStore.getState().setQueryMode('chat');
    render(<Theme><MobileQueryOptionsSheet open onOpenChange={() => {}} selection={{ apps: [], kb: [] }} onSelectionChange={() => {}} /></Theme>);
    fireEvent.click(screen.getByText(/Connectors and Collections/i));
    expect(screen.getByText('collections tab')).toBeTruthy();
    expect(screen.getByTestId('footer-extras').getAttribute('data-has-selection')).toBe('true');
  });
});
