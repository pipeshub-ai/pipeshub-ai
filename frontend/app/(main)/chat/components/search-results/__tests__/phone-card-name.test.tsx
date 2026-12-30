/** On a phone the record's name has the card's full width, above its buttons; on a wider screen they share a row. */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import type { SearchResultItem } from '@/chat/types';

const screenSize = vi.hoisted(() => ({ mobile: true }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => screenSize.mobile }));

import { SearchResultCard } from '../search-result-card';

const result = {
  score: 0.9,
  citationType: 'vectordb|document',
  content: 'Hotels are capped at 180 EUR.',
  metadata: { orgId: 'o', recordId: 'r', virtualRecordId: 'v', recordName: 'qa-travel-policy.md', recordType: 'FILE', origin: 'UPLOAD', connector: 'KB', connectorId: 'kb', webUrl: '/record/r' },
} as unknown as SearchResultItem;

const header = () => {
  render(<Theme><SearchResultCard result={result} onOpenSource={vi.fn()} onPreview={vi.fn()} /></Theme>);
  expect(screen.getByText('qa-travel-policy.md')).toBeTruthy();
  return screen.getByTestId('search-result-header').className;
};

afterEach(cleanup);

describe('SearchResultCard header', () => {
  it('stacks the buttons under the name on a phone', () => {
    screenSize.mobile = true;
    expect(header()).toContain('rt-r-fd-column');
  });

  it('keeps one row on a wider screen', () => {
    screenSize.mobile = false;
    expect(header()).toContain('rt-r-fd-row');
  });
});
