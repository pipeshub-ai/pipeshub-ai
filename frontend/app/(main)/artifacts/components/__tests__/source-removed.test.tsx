import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';
import type { ArtifactListItem } from '../../types';
import { ArtifactsDataTable } from '../artifacts-data-table';

const kb = vi.hoisted(() => ({ streamRecord: vi.fn() }));
vi.mock('@/app/(main)/knowledge-base/api', () => ({ KnowledgeBaseApi: kb }));
vi.mock('@/app/components/ui', () => ({ FileIcon: () => null, EmptyIcon: () => null }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));

const GONE: ArtifactListItem = {
  artifactId: 'a1', name: 'report.png', artifactType: 'IMAGE', mimeType: 'image/png', version: 1, sourceRemoved: true,
};

function renderTable(viewMode: 'list' | 'grid') {
  render(
    <Theme>
      <ArtifactsDataTable
        items={[GONE]}
        viewMode={viewMode}
        ownership="all"
        isLoading={false}
        error={null}
        hasActiveFilters={false}
        sortBy="createdAtTimestamp"
        sortOrder="desc"
        onSort={vi.fn()}
        onPreview={vi.fn()}
        onDownload={vi.fn()}
        onOpenChat={vi.fn()}
        onShare={vi.fn()}
        onDelete={vi.fn()}
        onRetry={vi.fn()}
        onClearFilters={vi.fn()}
        pagination={{ page: 1, limit: 50, totalCount: 1, totalPages: 1 }}
        onPageChange={vi.fn()}
      />
    </Theme>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('an artifact whose source was deleted', () => {
  it.each(['list', 'grid'] as const)('says so in the %s view, worded by the app, and fetches no image', (viewMode) => {
    globalThis.IntersectionObserver = undefined as never;
    renderTable(viewMode);
    const badge = screen.getByText('Source deleted');
    expect(badge.getAttribute('title')).toContain('Run the chat again');
    expect(kb.streamRecord).not.toHaveBeenCalled();
  });
});
