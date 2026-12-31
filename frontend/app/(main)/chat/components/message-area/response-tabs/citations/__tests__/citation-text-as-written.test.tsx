import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));

import { CitationPopoverContent } from '../citation-popover';
import { ReferenceCard } from '../citation-card';
import { buildCitationMapsFromApi, buildCitationMapsFromStreaming } from '../utils';
import type { CitationData, StreamingCitationData } from '../types';
import type { CitationApiResponse } from '@/chat/types';

afterEach(cleanup);

const CODE = 'area = a * b * c  # __all__';

const raw = (blockType?: string) => ({
  content: CODE,
  chunkIndex: 1,
  citationType: 'vectordb|document',
  metadata: {
    recordId: 'r1', recordName: 'pump_control.py', recordType: 'CODE_FILE', connector: 'GITHUB', origin: 'CONNECTOR',
    mimeType: 'text/x-python', extension: 'py', previewRenderable: true, hideWeburl: false, blockText: CODE, blockType,
    webUrl: 'https://github.com/acme/pumps/blob/main/pump_control.py',
  },
});
const saved = (blockType?: string): CitationData =>
  buildCitationMapsFromApi([{ citationId: 'c1', citationData: raw(blockType) } as unknown as CitationApiResponse]).citations.c1;
const streamed = (blockType?: string): CitationData =>
  buildCitationMapsFromStreaming([raw(blockType) as unknown as StreamingCitationData]).citations['streaming-1'];

const surfaces: [string, (c: CitationData) => React.ReactElement][] = [
  ['box', (citation) => <CitationPopoverContent citation={citation} />],
  ['card', (citation) => <ReferenceCard citation={citation} currentTab="citation" />],
];

describe.each(surfaces)('the citation %s', (_name, surface) => {
  it.each([['saved', saved], ['streaming', streamed]] as const)('shows the cited code of a %s answer as written', (_when, cite) => {
    const { container } = render(<Theme>{surface(cite('code'))}</Theme>);
    expect(container.textContent).toContain(CODE);
  });

  it('shows a citation saved without its kind as before', () => {
    const { container } = render(<Theme>{surface(saved())}</Theme>);
    expect(container.textContent).toContain('area = a  b  c  # all');
  });
});
