import React from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { Theme } from '@radix-ui/themes';
import { act, cleanup, screen } from '@testing-library/react';
import { KbDataTable } from '../components/kb-data-table';
import { useKnowledgeBaseStore } from '../store';
import { hubNode, installBrowserShims, renderInTheme } from './kb-page-harness';

vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));

// A host with a draft in its own state: it keeps the draft only while it stays mounted.
function DraftHost() {
  const [draft, setDraft] = React.useState('');
  return <input aria-label="draft" value={draft} onChange={(e) => setDraft(e.target.value)} />;
}
const EXTRA = { header: null, cell: () => null, host: <DraftHost /> };
// The edition's hook is read through the config seam, so that is what is replaced.
vi.mock('@/config', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config')>()),
  useKbListExtraColumns: () => EXTRA,
}));

const items = [hubNode({ id: 'r1', name: 'Budget.xlsx' })];
const base = { items, onItemClick: () => {}, showSourceColumn: false };

function table(props: { isRefreshing?: boolean }) {
  return <KbDataTable {...base} {...props} />;
}

beforeAll(installBrowserShims);
afterEach(() => {
  cleanup();
  useKnowledgeBaseStore.setState({ viewMode: 'list' });
});

describe('the extension panel host in the records table', () => {
  it.each(['grid', 'list'] as const)('stays mounted while the %s refreshes', (viewMode) => {
    useKnowledgeBaseStore.setState({ viewMode });
    const { rerender } = renderInTheme(table({}));
    const input = screen.getByLabelText('draft') as HTMLInputElement;
    act(() => {
      input.focus();
    });
    // Type into the host's own state.
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    act(() => {
      setter.call(input, 'half-written');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect((screen.getByLabelText('draft') as HTMLInputElement).value).toBe('half-written');

    rerender(<Theme>{table({ isRefreshing: true })}</Theme>);
    expect(screen.getByLabelText('draft')).toBe(input);
    expect((screen.getByLabelText('draft') as HTMLInputElement).value).toBe('half-written');

    rerender(<Theme>{table({})}</Theme>);
    expect(screen.getByLabelText('draft')).toBe(input);
  });

  it('stays mounted when the view switches between the list and the grid', () => {
    useKnowledgeBaseStore.setState({ viewMode: 'list' });
    renderInTheme(table({}));
    const input = screen.getByLabelText('draft');
    act(() => useKnowledgeBaseStore.setState({ viewMode: 'grid' }));
    expect(screen.getByLabelText('draft')).toBe(input);
    expect(screen.getAllByLabelText('draft')).toHaveLength(1);
  });
});
