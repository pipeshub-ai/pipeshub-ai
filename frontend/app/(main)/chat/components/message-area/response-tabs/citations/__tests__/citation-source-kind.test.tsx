import React from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import en from '@/lib/i18n/locales/en-US.json';
import type { CitationApiResponse } from '@/chat/types';
import type { StreamingCitationData } from '../types';
import { buildCitationMapsFromApi, buildCitationMapsFromStreaming } from '../utils';
import { InlineCitationBadge } from '../inline-citation-badge';

afterEach(() => cleanup());

// A file an agent tool read straight from Drive (P1b C-18): the backend adds
// sourceKind and the item's external id; the rest is an ordinary citation.
const metadata = {
  recordName: 'Plan.pdf',
  recordId: 'live:0123456789abcdef0123456789abcdef',
  connector: 'DRIVE',
  connectorId: 'toolset-1',
  recordType: 'FILE',
  mimeType: 'application/pdf',
  extension: 'pdf',
  previewRenderable: false,
  orgId: 'o1',
  recordVersion: 1,
  origin: 'CONNECTOR',
  webUrl: '',
};
const provenance = { sourceKind: 'live', externalRecordId: 'file-1' };

const saved = (extra: object) =>
  [
    {
      citationId: 'c1',
      citationData: {
        _id: 'c1',
        content: 'The plan ships in May.',
        chunkIndex: 1,
        citationType: 'vectordb|document',
        metadata: { ...metadata, ...extra },
      },
    },
  ] as unknown as CitationApiResponse[];

const streamed = (extra: object) =>
  [
    {
      content: 'The plan ships in May.',
      chunkIndex: 1,
      citationType: 'vectordb|document',
      metadata: { ...metadata, blockText: '', blockType: 'text', hideWeburl: false, ...extra },
    },
  ] as unknown as StreamingCitationData[];

describe('a live citation the viewer may see (C-18)', () => {
  it('maps exactly as the same citation without its provenance, saved or streaming', () => {
    expect(buildCitationMapsFromApi(saved(provenance))).toEqual(buildCitationMapsFromApi(saved({})));
    expect(buildCitationMapsFromStreaming(streamed(provenance))).toEqual(buildCitationMapsFromStreaming(streamed({})));
  });

  it('renders as an ordinary citation, not the placeholder', () => {
    const maps = buildCitationMapsFromApi(saved(provenance));
    expect(maps.citations.c1).toMatchObject({ content: 'The plan ships in May.', recordName: 'Plan.pdf', previewRenderable: false });
    render(
      <Theme>
        <InlineCitationBadge chunkIndex={1} citation={maps.citations.c1} />
      </Theme>,
    );
    expect(screen.queryByTestId('citation-unavailable')).toBeNull();
  });

  it('when it cannot be verified for a shared viewer it is the one placeholder', () => {
    // Node sends the same shape for "denied" and "unverifiable": the browser is not told why.
    const maps = buildCitationMapsFromApi([
      { citationId: 'unavailable-0', citationData: { chunkIndex: 1, unavailable: true } },
    ] as unknown as CitationApiResponse[]);
    render(
      <Theme>
        <InlineCitationBadge chunkIndex={1} citation={maps.citations['unavailable-0']} />
      </Theme>,
    );
    expect(screen.getByTestId('citation-unavailable').textContent).toContain(en.chat.citationUnavailable);
    expect(maps.sourcesOrder).toEqual([]);
  });
});

// MEM-V2-CIT-1a: the verification fields and the `chat` kind are accepted by every store before any writer sets
// them. Until CIT-6 teaches the client the chat kind, a citation carrying them must read exactly as one without.
describe('a citation with the verification fields or a kind this client does not know (CIT-1a)', () => {
  const verification = {
    externalRevisionId: 'etag-7',
    blockId: 'blk-1',
    span: { start: 4, end: 16 },
    quote: { exact: 'ships in May', prefix: 'The plan ', suffix: '.' },
    blockHash: 'sha256-9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08',
    quoteHash: 'sha256-n4bQgYhMfWWaL+qgxVrQFaO/TxsrC4Is0V1sFbDwCgg=',
    recordHash: 'md5-1B2M2Y8AsgTpgAmY7PhCfg==',
    fetchedAt: '2026-12-15T10:00:00.000Z',
    indexedAt: '2026-12-14T09:30:00.000Z',
  };

  it.each([
    ['the new fields', verification],
    ['a kind from a later release', { sourceKind: 'something-new', futureField: { nested: true } }],
  ])('maps %s exactly as the same citation without them, saved or streaming', (_label, extra) => {
    expect(buildCitationMapsFromApi(saved(extra))).toEqual(buildCitationMapsFromApi(saved({})));
    expect(buildCitationMapsFromStreaming(streamed(extra))).toEqual(buildCitationMapsFromStreaming(streamed({})));
  });

  it.each(['chat', ' Chat '])(
    'shows a text-free chat citation (kind %j) as the placeholder, saved or streaming, until CIT-6',
    (sourceKind) => {
      const chat = { ...verification, quote: undefined, sourceKind, recordName: '', recordId: 'chat-1' };
      const fromApi = buildCitationMapsFromApi(
        [{ citationId: 'c1', citationData: { _id: 'c1', content: '', chunkIndex: 1, citationType: 't', metadata: { ...metadata, ...chat } } }] as unknown as CitationApiResponse[],
      );
      const fromStream = buildCitationMapsFromStreaming(streamed({ ...chat }).map((c) => ({ ...c, content: '' })));
      for (const maps of [fromApi, fromStream]) {
        expect(Object.values(maps.citations)[0]).toMatchObject({ unavailable: true, content: '', recordId: '' });
        expect(maps.sourcesOrder).toEqual([]);
      }
      render(
        <Theme>
          <InlineCitationBadge chunkIndex={1} citation={fromApi.citations.c1} />
        </Theme>,
      );
      expect(screen.getByTestId('citation-unavailable')).toBeTruthy();
    },
  );

  it('renders a record citation with the new fields as an ordinary citation', () => {
    const maps = buildCitationMapsFromApi(saved({ ...verification }));
    render(
      <Theme>
        <InlineCitationBadge chunkIndex={1} citation={maps.citations.c1} />
      </Theme>,
    );
    expect(screen.queryByTestId('citation-unavailable')).toBeNull();
  });
});
