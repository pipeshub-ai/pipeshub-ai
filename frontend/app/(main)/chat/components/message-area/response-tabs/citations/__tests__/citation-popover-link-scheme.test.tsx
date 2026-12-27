import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));

import { CitationPopoverContent } from '../citation-popover';
import type { CitationData } from '../types';

const citation = (webUrl: string): CitationData => ({
  citationId: 'c1',
  content: 'A page about connectors.',
  chunkIndex: 1,
  recordId: 'r1',
  recordName: 'connectors',
  connector: 'CONFLUENCE',
  recordType: 'WEBPAGE',
  mimeType: 'text/html',
  extension: 'html',
  previewRenderable: true,
  hideWeburl: false,
  webUrl,
  citationType: 'vectordb|document',
  origin: 'CONNECTOR',
});

const hrefs = (container: HTMLElement) => Array.from(container.querySelectorAll('a')).map((a) => a.getAttribute('href'));

function renderWith(webUrl: string) {
  return render(
    <Theme>
      <CitationPopoverContent citation={citation(webUrl)} onPreview={vi.fn()} onOpenInCollection={vi.fn()} />
    </Theme>,
  );
}

afterEach(cleanup);

describe('citation pop-over source link', () => {
  it.each(['https://acme.atlassian.net/wiki/spaces/ENG/pages/1', '/record/r1/preview#blockIndex=5'])(
    'links %s',
    (webUrl) => {
      const { container } = renderWith(webUrl);
      expect(hrefs(container).some((h) => h?.startsWith(webUrl))).toBe(true);
    },
  );

  it.each(['javascript:alert(1)', ' JavaScript:alert(1)', 'data:text/html,<b>x</b>', 'vbscript:msgbox(1)'])(
    'gives no link for %j',
    (webUrl) => {
      const { container } = renderWith(webUrl);
      expect(hrefs(container).filter((h) => h && !/^(https?:|\/)/i.test(h))).toEqual([]);
      expect(hrefs(container).some((h) => h?.toLowerCase().includes('script:') || h?.startsWith('data:'))).toBe(false);
    },
  );
});
