import React from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import type { RecordDetailsResponse } from '@/app/(main)/knowledge-base/types';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { RecordMetadataPanel } from '@/app/(main)/record/components/record-metadata-panel';
import { FileDetailsTab } from '../file-details-tab';

const WEB_URL = 'https://jira.acme-demo.example/browse/INC-2031';

function sourceLink(container: HTMLElement): Element | null {
  return container.querySelector(`a[href="${WEB_URL}"]`);
}

function details(hideWeburl: boolean, webUrl: string = WEB_URL): RecordDetailsResponse {
  return {
    record: {
      id: 'rec-1',
      recordName: 'INC-2031: Synchronised billing retries',
      recordType: 'TICKET',
      origin: 'CONNECTOR',
      webUrl,
      hideWeburl,
    },
    knowledgeBase: null,
    folder: null,
    metadata: { departments: [], categories: [], subcategories1: [], subcategories2: [], subcategories3: [], topics: [], languages: [] },
    permissions: [],
  } as unknown as RecordDetailsResponse;
}

afterEach(cleanup);

describe('FileDetailsTab web URL', () => {
  it('shows the source link for a connector record', () => {
    const { container } = render(<Theme><FileDetailsTab recordDetails={details(false)} /></Theme>);
    expect(sourceLink(container)).not.toBeNull();
  });

  it('hides it when the record says its link cannot be opened', () => {
    const { container } = render(<Theme><FileDetailsTab recordDetails={details(true)} /></Theme>);
    expect(sourceLink(container)).toBeNull();
  });
});

describe('FileDetailsTab web URL scheme', () => {
  it.each(['javascript:alert(1)', ' JavaScript:alert(1)', 'data:text/html,<b>x</b>', 'vbscript:msgbox(1)'])(
    'shows no link for %j',
    (webUrl) => {
      const { container } = render(<Theme><FileDetailsTab recordDetails={details(false, webUrl)} /></Theme>);
      const unsafe = Array.from(container.querySelectorAll('a'))
        .map((a) => a.getAttribute('href') ?? '')
        .filter((h) => !/^(https?:|\/)/i.test(h));
      expect(unsafe).toEqual([]);
    },
  );
});

describe('FileDetailsTab graph link', () => {
  const graphLink = (container: HTMLElement) =>
    Array.from(container.querySelectorAll('a')).find((a) => a.getAttribute('href') === '/graph/?tab=knowledge&node=record%3Arec-1') ?? null;

  it('opens the record in the graph while Labs has the graph on', () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_KNOWLEDGE_GRAPH_VIEW: true } });
    const { container } = render(<Theme><FileDetailsTab recordDetails={details(false)} /></Theme>);
    expect(graphLink(container)).not.toBeNull();
  });

  it('has no graph link while it is off', () => {
    useFeatureFlagsStore.setState({ flags: {} });
    const { container } = render(<Theme><FileDetailsTab recordDetails={details(false)} /></Theme>);
    expect(graphLink(container)).toBeNull();
  });

  // A connector ticket opens Record details, not File details.
  it('is on the Record details panel a connector record opens', () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_KNOWLEDGE_GRAPH_VIEW: true } });
    const { container } = render(<Theme><RecordMetadataPanel recordDetails={details(false)} /></Theme>);
    expect(graphLink(container)).not.toBeNull();
  });

  it('is not on the Record details panel while it is off', () => {
    useFeatureFlagsStore.setState({ flags: {} });
    const { container } = render(<Theme><RecordMetadataPanel recordDetails={details(false)} /></Theme>);
    expect(graphLink(container)).toBeNull();
  });
});
