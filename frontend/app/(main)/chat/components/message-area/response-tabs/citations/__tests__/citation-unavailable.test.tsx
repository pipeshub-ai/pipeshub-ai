import React from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import fs from 'node:fs';
import path from 'node:path';

import en from '@/lib/i18n/locales/en-US.json';
import type { CitationApiResponse } from '@/chat/types';
import type { StreamingCitationData } from '../types';
import { buildCitationMapsFromApi, buildCitationMapsFromStreaming } from '../utils';
import { InlineCitationBadge } from '../inline-citation-badge';
import { CitationsTab } from '../citations-tab';

afterEach(() => cleanup());

// jsdom has no matchMedia; the reference cards' useIsMobile needs it.
Object.defineProperty(window, 'matchMedia', {
  configurable: true,
  writable: true,
  value: (query: string) => ({
    matches: false,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }),
});

const LABEL = en.chat.citationUnavailable;
const DELETED_LABEL = en.chat.citationDeleted;

const readable = {
  citationId: 'c1',
  citationData: {
    _id: 'c1',
    content: 'Revenue grew 12%.',
    chunkIndex: 1,
    citationType: 'vectordb|document',
    metadata: {
      recordName: 'Q3 report.pdf',
      recordId: 'r1',
      connector: 'DRIVE',
      recordType: 'FILE',
      mimeType: 'application/pdf',
      extension: 'pdf',
      previewRenderable: true,
      orgId: 'o1',
      recordVersion: 0,
      webUrl: 'https://files.test/q3',
    },
  },
};
// What Node sends a shared viewer for a record they cannot read (P1b C-6).
const withheld = { citationId: 'unavailable-1', citationData: { chunkIndex: 2, unavailable: true } };

describe('a citation the shared viewer cannot read', () => {
  it('keeps its number from a saved answer, and is no source', () => {
    const maps = buildCitationMapsFromApi([readable, withheld] as unknown as CitationApiResponse[]);
    expect(maps.citationsOrder[2]).toBe('unavailable-1');
    expect(maps.citations['unavailable-1']).toMatchObject({ chunkIndex: 2, unavailable: true, recordId: '', recordName: '', content: '' });
    expect(maps.citations['unavailable-1'].webUrl).toBeUndefined();
    expect(maps.sourcesOrder).toEqual(['r1']);
  });

  it('keeps its number from the live stream, and is no source', () => {
    const maps = buildCitationMapsFromStreaming([
      { chunkIndex: 3, unavailable: true },
    ] as unknown as StreamingCitationData[]);
    expect(maps.citations['streaming-3']).toMatchObject({ chunkIndex: 3, unavailable: true });
    expect(maps.sourcesOrder).toEqual([]);
  });

  it('renders inline as "source not available to you", with no link', () => {
    const maps = buildCitationMapsFromApi([withheld] as unknown as CitationApiResponse[]);
    render(
      <Theme>
        <InlineCitationBadge chunkIndex={2} citation={maps.citations['unavailable-1']} />
      </Theme>,
    );
    const badge = screen.getByTestId('citation-unavailable');
    expect(badge.textContent).toContain(LABEL);
    expect(badge.textContent).toContain('2');
    expect(badge.querySelector('a')).toBeNull();
  });

  it('renders in the Citations tab beside the readable ones', () => {
    const maps = buildCitationMapsFromApi([readable, withheld] as unknown as CitationApiResponse[]);
    render(
      <Theme>
        <CitationsTab citationMaps={maps} />
      </Theme>,
    );
    expect(screen.getByTestId('citation-unavailable-card').textContent).toContain(LABEL);
    expect(screen.getAllByText(/Q3 report/).length).toBeGreaterThan(0);
  });

  it('is translated in every locale', () => {
    const dir = path.resolve(__dirname, '../../../../../../../../lib/i18n/locales');
    const locales = fs.readdirSync(dir).filter((f) => f.endsWith('.json'));
    expect(locales.length).toBeGreaterThan(1);
    for (const file of locales) {
      const locale = JSON.parse(fs.readFileSync(path.join(dir, file), 'utf8')) as { chat: Record<string, unknown> };
      for (const key of ['citationUnavailable', 'citationDeleted']) {
        const text = locale.chat[key];
        expect(typeof text === 'string' && text.length > 0, `${file} ${key}`).toBe(true);
      }
    }
  });
});

describe('a citation of a deleted record', () => {
  // What the conversation store keeps once the record is deleted: its place, no text.
  const deleted = {
    citationId: 'c9',
    citationData: {
      _id: 'c9',
      content: '',
      chunkIndex: 3,
      citationType: 'vectordb|document',
      metadata: { recordId: 'r9', recordName: '', orgId: 'o1', mimeType: 'application/pdf', recordDeleted: true, previewRenderable: false, hideWeburl: true },
    },
  };

  it('keeps its number, shows as unavailable and is no source', () => {
    const maps = buildCitationMapsFromApi([readable, deleted] as unknown as CitationApiResponse[]);
    expect(maps.citationsOrder[3]).toBe('c9');
    expect(maps.citations['c9']).toMatchObject({ chunkIndex: 3, unavailable: true, deleted: true, recordId: '', recordName: '', content: '' });
    expect(maps.sourcesOrder).toEqual(['r1']);
  });

  it('says "source deleted" inline, not that the reader lacks access, with no link', () => {
    const maps = buildCitationMapsFromApi([deleted] as unknown as CitationApiResponse[]);
    render(
      <Theme>
        <InlineCitationBadge chunkIndex={3} citation={maps.citations['c9']} />
      </Theme>,
    );
    const badge = screen.getByTestId('citation-unavailable');
    expect(badge.textContent).toContain(DELETED_LABEL);
    expect(badge.textContent).not.toContain(LABEL);
    expect(badge.textContent).toContain('3');
    expect(badge.querySelector('a')).toBeNull();
  });

  it('says "source deleted" in the Citations tab, beside a withheld one that keeps its own label', () => {
    const maps = buildCitationMapsFromApi([readable, withheld, deleted] as unknown as CitationApiResponse[]);
    render(
      <Theme>
        <CitationsTab citationMaps={maps} />
      </Theme>,
    );
    const cards = screen.getAllByTestId('citation-unavailable-card').map((card) => card.textContent ?? '');
    expect(cards).toHaveLength(2);
    expect(cards.filter((text) => text.includes(DELETED_LABEL))).toHaveLength(1);
    expect(cards.filter((text) => text.includes(LABEL))).toHaveLength(1);
  });
});
