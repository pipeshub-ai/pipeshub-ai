import React from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { cleanup, render, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const env = vi.hoisted(() => ({
  replace: vi.fn(),
  pathname: '/record/r1/',
  rendered: [] as Array<{ citations?: unknown[]; activeCitationId?: string | null }>,
  position: vi.fn(),
}));
vi.mock('@/lib/electron/in-app-back', () => ({ canGoBackInApp: () => false }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ back: vi.fn(), push: vi.fn(), replace: env.replace }),
  usePathname: () => env.pathname,
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));
vi.mock('@/app/components/file-preview/renderers/file-preview-renderer', () => ({
  FilePreviewRenderer: (props: { citations?: unknown[]; activeCitationId?: string | null }) => {
    env.rendered.push(props);
    return <div data-testid="preview" />;
  },
}));
vi.mock('../record-metadata-panel', () => ({ RecordMetadataPanel: () => null }));
vi.mock('../zoom-action-bar', () => ({ ZoomActionBar: () => null }));
vi.mock('@/app/components/ui/auth-guard', () => ({ LoadingScreen: () => <div>loading</div> }));
vi.mock('@/app/(main)/knowledge-base/api', () => {
  const getRecordDetails = vi.fn(async () => ({
    record: { id: 'r1', recordName: 'Plan.pdf', recordType: 'FILE', mimeType: 'application/pdf', origin: 'UPLOAD' },
  }));
  return {
    KnowledgeBaseApi: {
      getRecordDetails,
      getRecordDetailsForOpen: async () => ({ details: await getRecordDetails(), grant: null }),
      streamRecord: vi.fn(async () => new Blob(['x'], { type: 'application/pdf' })),
      getRecordBlockPosition: env.position,
    },
  };
});
vi.mock('@/lib/record-content', async () => {
  const { PartyLeftError, SessionEndedError } = await vi.importActual<typeof import('@/lib/record-content')>('@/lib/record-content');
  return {
    PartyLeftError,
    SessionEndedError,
    openRecordContent: () => ({
      promise: Promise.resolve({ url: 'blob:x', blob: new Blob(['x'], { type: 'application/pdf' }), mime: 'application/pdf', etag: null, release: () => {} }),
      leave: () => {},
    }),
  };
});

import { RecordViewShell } from '../record-view-shell';
import RecordPage from '../../page';
import { blockIndexFromHash, citationFromPosition } from '../../hooks/use-shared-citation';

beforeAll(() => {
  URL.createObjectURL = () => 'blob:x';
  URL.revokeObjectURL = () => {};
});
afterEach(() => {
  cleanup();
  env.rendered.length = 0;
  env.position.mockReset();
  env.replace.mockReset();
  window.location.hash = '';
});

describe('a pasted citation link', () => {
  it('keeps its #blockIndex when /record/<id>/preview redirects to the record page', () => {
    env.pathname = '/record/r1/preview';
    window.location.hash = '#blockIndex=5';
    env.position.mockRejectedValue(new Error('not asked here'));
    render(<Theme><RecordPage /></Theme>);
    expect(env.replace).toHaveBeenCalledWith('/record/r1/#blockIndex=5');
  });

  it('opens the preview at the cited block: its page and box, as a chat citation opens', async () => {
    window.location.hash = '#blockIndex=5';
    const box = [{ x: 0.1, y: 0.2 }, { x: 0.5, y: 0.2 }, { x: 0.5, y: 0.3 }, { x: 0.1, y: 0.3 }];
    env.position.mockResolvedValue({ recordId: 'r1', blockIndex: 5, pageNum: [4], boundingBox: box, text: 'Dose' });
    render(<Theme><RecordViewShell recordId="r1" /></Theme>);
    await waitFor(() => expect(env.rendered.at(-1)?.activeCitationId).toBe('shared-link'));
    expect(env.position).toHaveBeenCalledWith('r1', 5);
    expect(env.rendered.at(-1)?.citations).toEqual([
      expect.objectContaining({ id: 'shared-link', pageNumbers: [4], boundingBox: box, content: 'Dose' }),
    ]);
  });

  it('opens at the top, asking nothing, without a block; and still opens when the block is refused', async () => {
    render(<Theme><RecordViewShell recordId="r1" /></Theme>);
    await waitFor(() => expect(env.rendered.length).toBeGreaterThan(0));
    expect(env.position).not.toHaveBeenCalled();
    cleanup();
    window.location.hash = '#blockIndex=2';
    env.position.mockRejectedValue(new Error('404'));
    render(<Theme><RecordViewShell recordId="r1" /></Theme>);
    await waitFor(() => expect(env.position).toHaveBeenCalled());
    expect(env.rendered.at(-1)?.activeCitationId ?? null).toBeNull();
  });
});

describe('blockIndexFromHash', () => {
  it.each([
    ['#blockIndex=0', 0],
    ['#blockIndex=12&x=1', 12],
    ['#:~:text=foo', null],
    ['#blockIndex=-1', null],
    ['#blockIndex=1e3', null],
    ['#blockIndex=20971520', 20971520],
    ['#blockIndex=2147483647', 2147483647],
    ['#blockIndex=2147483648', null],
    ['', null],
  ])('%s -> %s', (hash, expected) => expect(blockIndexFromHash(hash)).toBe(expected));
});

describe('citationFromPosition', () => {
  it('opens a slide as its page of the converted deck, and a row on its own sheet', () => {
    expect(citationFromPosition({ recordId: 'r', blockIndex: 1, pageNum: [3], slideNumber: 3 })).toMatchObject({ pageNumbers: [3], slideNumber: 3 });
    expect(citationFromPosition({ recordId: 'r', blockIndex: 0, blockNum: [9], sheetName: 'Stock', sheetNum: 2 })).toMatchObject({
      paragraphNumbers: [9], sheetName: 'Stock', sheetNum: 2,
    });
  });

  it('claims no page, row or sheet for a block the server places nowhere', () => {
    const c = citationFromPosition({ recordId: 'r', blockIndex: 0, text: 'a sheet summary' });
    expect([c.pageNumbers, c.paragraphNumbers, c.sheetName, c.sheetNum, c.slideNumber]).toEqual([undefined, undefined, undefined, undefined, undefined]);
  });
});
