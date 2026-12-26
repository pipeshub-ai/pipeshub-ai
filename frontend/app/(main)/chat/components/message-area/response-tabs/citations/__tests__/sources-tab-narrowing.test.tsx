/**
 * The Sources tab's filter row (plan Task 7.3; TS-UIS-07 and TS-UIS-08 at unit level): it narrows the list of sources
 * only and says the answer is unchanged; a name on a source card adds that person; a source the viewer cannot read
 * is never listed or counted. Provenance comes from the citation's metadata, built by the citation map builders.
 */
import React from 'react';
import { describe, it, expect, afterEach, beforeAll, vi } from 'vitest';
import { render, screen, cleanup, fireEvent } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { SourcesTab } from '../sources-tab';
import { buildCitationMapsFromApi, buildCitationMapsFromStreaming } from '../utils';
import type { CitationApiResponse } from '@/chat/types';
import type { StreamingCitationData } from '../types';

vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/app/(main)/workspace/connectors/demo-data/use-demo-data', () => ({
  useDemoDataActive: () => false,
  useIsDemoSource: () => false,
}));

const PRIYA = { id: 'u-priya', name: 'Priya Shah', isCurrentUser: false };
const ARJUN = { id: 'u-arjun', name: 'Arjun Rao', isCurrentUser: false };

function apiCitation(i: number, meta: Record<string, unknown>): CitationApiResponse {
  return {
    citationId: `c-${i}`,
    citationData: {
      content: `passage ${i}`,
      chunkIndex: i,
      citationType: 'vectordb|document',
      metadata: {
        recordId: `rec-${i}`,
        recordName: `Source ${i}`,
        connector: 'SHAREPOINT ONLINE',
        recordType: 'FILE',
        extension: 'pdf',
        mimeType: 'application/pdf',
        origin: 'CONNECTOR',
        ...meta,
      },
    },
  } as unknown as CitationApiResponse;
}

const UNAVAILABLE = { citationId: 'c-9', citationData: { unavailable: true, chunkIndex: 9 } } as unknown as CitationApiResponse;

function maps() {
  return buildCitationMapsFromApi([
    apiCitation(1, { author: PRIYA, lastModifiedBy: ARJUN, location: ['Sales'] }),
    apiCitation(2, { author: ARJUN }),
    apiCitation(3, { author: null }),
    UNAVAILABLE,
  ]);
}

const sourceCards = () => screen.queryAllByText(/^Source \d$/);

beforeAll(async () => {
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
  await i18n.changeLanguage('en-US');
});
afterEach(() => cleanup());

describe('citation provenance from the server', () => {
  it('reads people, dates and the folder trail, and drops a malformed person rather than show a placeholder', () => {
    const api = buildCitationMapsFromApi([
      apiCitation(1, { author: PRIYA, sourceCreatedAtTimestamp: 1_700_000_000_000, location: ['A', 3, 'B'] }),
      apiCitation(2, { author: { id: 'x' }, lastModifiedBy: { name: 'No id' }, sourceLastModifiedTimestamp: 'soon' }),
    ]);
    expect(api.citations['c-1']).toMatchObject({ author: PRIYA, sourceCreatedAtTimestamp: 1_700_000_000_000, location: ['A', 'B'] });
    expect(api.citations['c-2']).toMatchObject({ author: null, lastModifiedBy: null, sourceLastModifiedTimestamp: null, location: null });
    const streamed = buildCitationMapsFromStreaming([
      { content: 'x', chunkIndex: 1, citationType: '', metadata: { recordId: 'r', recordName: 'R', author: ARJUN } } as unknown as StreamingCitationData,
    ]);
    expect(streamed.citations['streaming-1'].author).toEqual(ARJUN);
  });
});

describe('SourcesTab narrowing', () => {
  it('narrows sources only and shows the answer-unchanged note', () => {
    render(
      <Theme>
        <SourcesTab citationMaps={maps()} />
      </Theme>,
    );
    expect(sourceCards()).toHaveLength(3);
    expect(screen.queryByTestId('sources-narrowing-note')).toBeNull();
    fireEvent.click(screen.getAllByRole('button', { name: 'Show only items by Priya Shah' })[0]);
    expect(sourceCards().map((c) => c.textContent)).toEqual(['Source 1']);
    const note = screen.getByTestId('sources-narrowing-note').textContent ?? '';
    expect(note).toContain('Showing 1 of 3 sources.');
    expect(note).toContain("Filtering this list doesn't change the answer.");
    // Source 3 records no author: the note says so instead of leaving the drop unexplained.
    expect(note).toContain("1 source doesn't record an author, so it's hidden");
  });

  it('name click adds person filter', () => {
    render(
      <Theme>
        <SourcesTab citationMaps={maps()} />
      </Theme>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Show only items Arjun Rao last changed' }));
    expect(screen.getByRole('button', { name: 'Last modified by is Arjun Rao' })).toBeTruthy();
    expect(sourceCards().map((c) => c.textContent)).toEqual(['Source 1']);
  });

  it('unavailable citations are not narrowed', () => {
    render(
      <Theme>
        <SourcesTab citationMaps={maps()} />
      </Theme>,
    );
    fireEvent.click(screen.getAllByRole('button', { name: 'Show only items by Arjun Rao' })[0]);
    // Three readable sources are counted; the one the viewer cannot read is neither listed nor counted.
    expect(screen.getByTestId('sources-narrowing-note').textContent).toContain('Showing 1 of 3 sources.');
    expect(screen.queryByText(/Source 9/)).toBeNull();
  });

  it('a new set of sources (a regenerated answer) starts unfiltered', () => {
    const { rerender } = render(
      <Theme>
        <SourcesTab citationMaps={maps()} />
      </Theme>,
    );
    fireEvent.click(screen.getAllByRole('button', { name: 'Show only items by Priya Shah' })[0]);
    expect(sourceCards()).toHaveLength(1);
    const regenerated = buildCitationMapsFromApi([
      apiCitation(4, { author: ARJUN, recordId: 'rec-4', recordName: 'Source 4' }),
      apiCitation(5, { author: ARJUN, recordId: 'rec-5', recordName: 'Source 5' }),
    ]);
    rerender(
      <Theme>
        <SourcesTab citationMaps={regenerated} />
      </Theme>,
    );
    expect(sourceCards().map((c) => c.textContent)).toEqual(['Source 4', 'Source 5']);
    expect(screen.queryByTestId('sources-narrowing-note')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Author is Priya Shah' })).toBeNull();
  });

  it('a filter left on while only one source remains can still be cleared', () => {
    const { rerender } = render(
      <Theme>
        <SourcesTab citationMaps={maps()} />
      </Theme>,
    );
    fireEvent.click(screen.getAllByRole('button', { name: 'Show only items by Priya Shah' })[0]);
    // The same answer read again: sources 2 and 3 are now unavailable to this viewer.
    const fewer = buildCitationMapsFromApi([
      apiCitation(1, { author: PRIYA, lastModifiedBy: ARJUN, location: ['Sales'] }),
      { citationId: 'c-2', citationData: { unavailable: true, chunkIndex: 2, metadata: { recordId: 'rec-2' } } } as unknown as CitationApiResponse,
      { citationId: 'c-3', citationData: { unavailable: true, chunkIndex: 3, metadata: { recordId: 'rec-3' } } } as unknown as CitationApiResponse,
    ]);
    rerender(
      <Theme>
        <SourcesTab citationMaps={fewer} />
      </Theme>,
    );
    const clear = screen.queryByRole('button', { name: 'Clear Author filter' });
    if (clear) {
      fireEvent.click(clear);
      expect(screen.queryByTestId('sources-narrowing-note')).toBeNull();
    } else {
      // Or the filter did not survive the change at all.
      expect(screen.queryByRole('button', { name: 'Author is Priya Shah' })).toBeNull();
      expect(screen.queryByTestId('sources-narrowing-note')).toBeNull();
    }
    expect(sourceCards().map((c) => c.textContent)).toEqual(['Source 1']);
  });

  it('says there are no sources when every source is unavailable, instead of a blank tab', () => {
    render(
      <Theme>
        <SourcesTab
          citationMaps={{
            // A listed source whose only citation the viewer cannot read now.
            sourcesOrder: ['rec-9'],
            sources: { 'rec-9': 'c-9' },
            citations: { 'c-9': { ...buildCitationMapsFromApi([UNAVAILABLE]).citations['c-9'], recordId: 'rec-9' } },
            citationsOrder: { 9: 'c-9' },
          }}
        />
      </Theme>,
    );
    expect(screen.getByText('Nothing read yet')).toBeTruthy();
  });

  it('keeps the sync time out of the card: no Synced badge on a source', () => {
    const m = buildCitationMapsFromApi([apiCitation(1, { updatedAt: new Date(Date.now() - 3 * 3600_000).toISOString() }), apiCitation(2, {})]);
    const { container } = render(
      <Theme>
        <SourcesTab citationMaps={m} />
      </Theme>,
    );
    expect(container.textContent).not.toContain('Synced');
  });
});
