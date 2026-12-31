import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));

import { CitationPopoverContent } from '../citation-popover';
import { ReferenceCard } from '../citation-card';
import { buildCitationMapsFromApi } from '../utils';
import type { CitationData } from '../types';
import type { CitationApiResponse } from '@/chat/types';

afterEach(cleanup);

/** A listed record's citation as the server sends it: its source address, or the record's page marked hidden. */
const listed = (connector: string, webUrl: string, hideWeburl: boolean): CitationData =>
  buildCitationMapsFromApi([
    {
      citationId: 'c1',
      citationData: {
        content: 'Created 2026-10-26', chunkIndex: 1, citationType: 'vectordb|document',
        metadata: {
          recordId: 'r1', recordName: 'Item', connector, recordType: 'TICKET', origin: 'CONNECTOR', mimeType: '',
          extension: '', blockType: 'listed_facts', previewRenderable: true, webUrl, hideWeburl,
        },
      },
    } as unknown as CitationApiResponse,
  ]).citations.c1;

const surfaces: [string, (c: CitationData) => React.ReactElement][] = [
  ['box', (citation) => <CitationPopoverContent citation={citation} />],
  ['card', (citation) => <ReferenceCard citation={citation} currentTab="citation" />],
];

describe.each(surfaces)('"Open in …" on the citation %s of a listed record', (_name, surface) => {
  it('is offered where the source gives its address', () => {
    render(<Theme>{surface(listed('JIRA', 'https://acme.atlassian.net/browse/KAN-1', false))}</Theme>);
    expect(screen.getAllByText('Open in Jira')).toHaveLength(1);
  });

  it('is not offered where the source withholds it', () => {
    const { container } = render(<Theme>{surface(listed('GITLAB', '/record/r1', true))}</Theme>);
    expect(screen.queryAllByText(/^Open/)).toHaveLength(0);
    expect(container.querySelector('a[href]')).toBeNull();
  });
});

it('the box opens the ticket itself', () => {
  render(<Theme><CitationPopoverContent citation={listed('JIRA', 'https://acme.atlassian.net/browse/KAN-1', false)} /></Theme>);
  expect(screen.getByText('Open in Jira').closest('a')?.getAttribute('href')).toBe('https://acme.atlassian.net/browse/KAN-1');
});
