import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';
import type { ArtifactListItem } from '../types';
import { useArtifactsStore } from '../store';
import ArtifactsPage from '../page';

globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as never;
Element.prototype.scrollIntoView ??= () => {};
Object.defineProperty(window, 'matchMedia', {
  configurable: true,
  writable: true,
  value: (query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }),
});

const search = vi.hoisted(() => ({ params: new URLSearchParams() }));
const router = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }));
vi.mock('next/navigation', () => ({ useRouter: () => router, usePathname: () => '/artifacts', useSearchParams: () => search.params }));

const api = vi.hoisted(() => ({ list: vi.fn(), listVersions: vi.fn(), get: vi.fn(), streamRecord: vi.fn(), streamDownloadRecord: vi.fn() }));
vi.mock('../api', () => ({ ArtifactsApi: { list: api.list, listVersions: api.listVersions, get: api.get } }));
vi.mock('@/app/(main)/knowledge-base/api', () => ({
  KnowledgeBaseApi: { streamRecord: api.streamRecord, streamDownloadRecord: api.streamDownloadRecord },
}));
vi.mock('@/app/components/file-preview', () => ({ FilePreviewSidebar: () => <section aria-label="File preview" /> }));

const REPORT: ArtifactListItem = {
  artifactId: 'a 1', name: 'Dashboard report 2026-06-15 05-30.json', artifactType: 'DASHBOARD_SNAPSHOT',
  mimeType: 'application/vnd.pipeshub.dashboard-snapshot+json', version: 1, role: 'OWNER',
};
const PAGE = '/artifacts/report/?artifactId=a%201';

beforeEach(() => {
  search.params = new URLSearchParams();
  useArtifactsStore.setState(useArtifactsStore.getInitialState(), true);
  api.list.mockResolvedValue({ items: [REPORT], pagination: { page: 1, limit: 50, totalCount: 1, totalPages: 1 }, counts: { all: 1, mine: 1, shared: 0 } });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const show = () => render(<Theme><ArtifactsPage /></Theme>);
const nothingRead = () => {
  for (const read of [api.listVersions, api.streamRecord, api.streamDownloadRecord]) expect(read).not.toHaveBeenCalled();
  expect(screen.queryByRole('region', { name: 'File preview' })).toBeNull();
};

describe('a report among the artifacts', () => {
  it.each(['list', 'grid'])('is called a report and opens on its own page, never as a file (%s)', async (view) => {
    search.params = new URLSearchParams(`view=${view}`);
    show();
    const row = await screen.findByRole('button', { name: REPORT.name });
    expect(row.textContent).toMatch(/Report/);
    expect(row.textContent).not.toContain('DASHBOARD_SNAPSHOT');
    fireEvent.click(row);
    await waitFor(() => expect(router.push).toHaveBeenCalledWith(PAGE));
    nothingRead();
  });

  it('offers no raw file: it holds ids where the page shows names', async () => {
    show();
    const trigger = await screen.findByRole('button', { name: `More options for ${REPORT.name}` });
    act(() => trigger.focus());
    fireEvent.keyDown(trigger, { key: 'Enter' });
    const items = await screen.findAllByRole('menuitem');
    const names = items.map((item) => item.textContent ?? '');
    expect(names.some((name) => name.includes('Download'))).toBe(false);
    expect(['Preview', 'Share', 'Delete'].every((name) => names.some((shown) => shown.includes(name)))).toBe(true);
  });

  it('a link to it in the list goes to its page', async () => {
    search.params = new URLSearchParams('tab=shared&artifactId=a%201');
    api.get.mockResolvedValue({ ...REPORT, role: 'READER' });
    show();
    await waitFor(() => expect(router.push).toHaveBeenCalledWith(PAGE));
    expect(router.replace).toHaveBeenCalledWith('/artifacts/?tab=shared', { scroll: false });
    nothingRead();
  });
});
