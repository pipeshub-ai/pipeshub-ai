import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('../section-element', () => ({ FolderTreeItem: ({ node }: { node: { name: string } }) => <div>{node.name}</div> }));

import { CollectionsMode } from '../collections-mode';
import type { EnhancedFolderTreeNode } from '../../types';

const node = (i: number) => ({ id: `kb-${i}`, name: `Shared ${i}`, children: [] }) as unknown as EnhancedFolderTreeNode;
const SHARED_PAGE = Array.from({ length: 20 }, (_, i) => node(i));
const NO_PRIVATE = 'No private files or folders have been added yet';

const props = (over: Partial<React.ComponentProps<typeof CollectionsMode>> = {}) => ({
  sharedTree: SHARED_PAGE,
  privateTree: [],
  currentFolderId: null,
  expandedFolders: {},
  onToggle: () => undefined,
  loadingNodeIds: new Set<string>(),
  ...over,
});

afterEach(cleanup);

describe('collections sidebar with a section missing from the first page', () => {
  it('loads the next page instead of saying you have no collections of your own', () => {
    const loadMore = vi.fn();
    renderInTheme(<CollectionsMode {...props({ collectionsRootLoadMoreHasNext: true, onCollectionsRootLoadMore: loadMore })} />);
    expect(screen.getByText('Shared 0')).toBeTruthy();
    expect(loadMore).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(NO_PRIVATE)).toBeNull();
  });

  it('says the section is empty once every page is loaded', () => {
    const loadMore = vi.fn();
    renderInTheme(<CollectionsMode {...props({ collectionsRootLoadMoreHasNext: false, onCollectionsRootLoadMore: loadMore })} />);
    expect(screen.getByText(NO_PRIVATE)).toBeTruthy();
    expect(loadMore).not.toHaveBeenCalled();
  });

  it('loads nothing extra when both sections already have collections', () => {
    const loadMore = vi.fn();
    renderInTheme(
      <CollectionsMode {...props({ privateTree: [node(99)], collectionsRootLoadMoreHasNext: true, onCollectionsRootLoadMore: loadMore })} />,
    );
    expect(loadMore).not.toHaveBeenCalled();
  });

  it('stops loading by itself after a few pages, leaving Load more to the person', () => {
    const loadMore = vi.fn();
    const { rerender } = renderInTheme(
      <CollectionsMode {...props({ collectionsRootLoadMoreHasNext: true, onCollectionsRootLoadMore: loadMore })} />,
    );
    for (let page = 0; page < 15; page += 1) {
      rerender(<Theme><CollectionsMode {...props({ collectionsRootLoadMoreHasNext: true, collectionsRootLoadMoreLoading: true, onCollectionsRootLoadMore: loadMore })} /></Theme>);
      rerender(<Theme><CollectionsMode {...props({ collectionsRootLoadMoreHasNext: true, onCollectionsRootLoadMore: loadMore })} /></Theme>);
    }
    expect(loadMore).toHaveBeenCalledTimes(10);
    expect(screen.queryByText(NO_PRIVATE)).toBeNull();
  });
});
