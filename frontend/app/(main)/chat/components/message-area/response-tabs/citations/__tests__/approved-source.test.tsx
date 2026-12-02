/**
 * A web page from one of the org's approved sources is labelled "Org-approved" wherever the
 * citation is shown, from the live stream and from a saved answer alike.
 */
import React from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { render, cleanup, screen } from '@testing-library/react';
import { i18n } from '@/lib/i18n';
import { Theme } from '@radix-ui/themes';
import type { CitationApiResponse } from '@/chat/types';
import type { StreamingCitationData } from '../types';

import { buildCitationMapsFromApi, buildCitationMapsFromStreaming } from '../utils';
import { ApprovedSourceBadge } from '../approved-source-badge';

const metadata = (approvedSource?: boolean) => ({
  recordId: 'https://www.fda.gov/drugs',
  recordName: 'FDA drugs',
  webUrl: 'https://www.fda.gov/drugs',
  origin: 'WEB_SEARCH',
  connector: 'WEB',
  recordType: 'WEBPAGE',
  mimeType: 'text/html',
  orgId: 'o1',
  ...(approvedSource === undefined ? {} : { approvedSource }),
});

afterEach(cleanup);

describe('approved web sources', () => {
  it('a saved answer keeps the flag', () => {
    const maps = buildCitationMapsFromApi([
      { citationId: 'c1', citationData: { _id: 'c1', content: 'x', chunkIndex: 1, citationType: 'web|url', metadata: metadata(true) } },
      { citationId: 'c2', citationData: { _id: 'c2', content: 'y', chunkIndex: 2, citationType: 'web|url', metadata: metadata() } },
    ] as unknown as CitationApiResponse[]);
    expect(maps.citations['c1']?.approvedSource).toBe(true);
    expect(maps.citations['c2']?.approvedSource).toBeUndefined();
  });

  it('the live stream keeps the flag, and only a true flag counts', () => {
    const maps = buildCitationMapsFromStreaming([
      { content: 'x', chunkIndex: 1, citationType: 'web|url', metadata: metadata(true) },
      { content: 'y', chunkIndex: 2, citationType: 'web|url', metadata: { ...metadata(), approvedSource: 'yes' } },
    ] as unknown as StreamingCitationData[]);
    expect(maps.citations['streaming-1']?.approvedSource).toBe(true);
    expect(maps.citations['streaming-2']?.approvedSource).toBeUndefined();
  });

  it('shows the badge only for an approved source', () => {
    render(<Theme><ApprovedSourceBadge approved /><ApprovedSourceBadge /></Theme>);
    expect(screen.getAllByTestId('approved-source-badge')).toHaveLength(1);
    expect(screen.getByText(i18n.t('chat.orgApproved'))).toBeTruthy();
    expect(i18n.t('chat.orgApproved')).not.toBe('chat.orgApproved');
  });
});
