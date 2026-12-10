import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, screen, cleanup, fireEvent, act } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import type { SearchResultItem } from '@/chat/types';
import { SearchResultCard } from '../search-result-card';

vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));

afterEach(() => cleanup());

// Radix's tooltip measures its trigger; jsdom has no ResizeObserver.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
} as unknown as typeof ResizeObserver;

describe('SearchResultCard', () => {
  // The sync time is not the record's date: it is said only in a tooltip, never on the card's line.
  it('says when the record last synced, in a tooltip only', async () => {
    const item = {
      score: 0.9,
      citationType: 'vectordb|document',
      content: 'Quarterly numbers',
      metadata: {
        orgId: 'org-1',
        recordId: 'rec-1',
        virtualRecordId: 'vr-1',
        recordName: 'Q3 report',
        recordType: 'FILE',
        origin: 'CONNECTOR',
        connector: 'DRIVE',
        updatedAt: new Date(Date.now() - 3 * 3600_000).toISOString(),
      },
    } as SearchResultItem;

    const { container } = render(
      <Theme>
        <SearchResultCard result={item} onOpenSource={vi.fn()} onPreview={vi.fn()} />
      </Theme>,
    );

    expect(container.textContent).not.toContain('Synced');
    const place = container.querySelector('[data-provenance-place]') as HTMLElement;
    expect(place).toBeTruthy();
    await act(async () => {
      fireEvent.focus(place);
    });
    expect((await screen.findByRole('tooltip')).textContent).toContain('Synced to PipesHub 3 hours ago.');
  });
});
