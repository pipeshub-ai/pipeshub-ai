import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';

import '@/lib/__tests__/test-i18n';

const router = { replace: vi.fn(), push: vi.fn() };
const search = { params: new URLSearchParams() };
const api = vi.hoisted(() => ({ list: vi.fn(), get: vi.fn(), listVersions: vi.fn() }));
const toastError = vi.hoisted(() => vi.fn());

vi.mock('next/navigation', () => ({
  useRouter: () => router,
  useSearchParams: () => search.params,
}));
vi.mock('../api', () => ({ ArtifactsApi: api }));
vi.mock('@/app/(main)/knowledge-base/api', () => ({
  KnowledgeBaseApi: { streamRecord: vi.fn().mockResolvedValue(new Blob(['x'])) },
}));
vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('@/app/components/file-preview', () => ({
  FilePreviewSidebar: ({ file }: { file: { name: string } }) => <div role="dialog" aria-label={file.name} />,
}));
vi.mock('@/app/components/file-preview/utils', () => ({
  isLegacyWordDocFile: () => false,
  isPresentationFile: () => false,
  resolvePreviewMimeAfterStream: (mime: string) => mime,
}));
vi.mock('@/app/components/share', () => ({ ShareSidebar: () => null }));
vi.mock('../components/header', () => ({ ArtifactsHeader: () => null }));
vi.mock('../components/filter-bar', () => ({ ArtifactsFilterBar: () => null }));
vi.mock('../components/artifacts-data-table', () => ({ ArtifactsDataTable: () => null }));
vi.mock('@/lib/store/toast-store', () => ({ toast: { error: toastError } }));

import ArtifactsPage from '../page';
import { useArtifactsStore } from '../store';

const DETAIL = { artifactId: 'a9', name: 'pricing.pdf', artifactType: 'DOCUMENT', version: 1, role: 'READER' };

beforeEach(() => {
  useArtifactsStore.setState(useArtifactsStore.getInitialState(), true);
  URL.createObjectURL = vi.fn(() => 'blob:preview');
  URL.revokeObjectURL = vi.fn();
  api.list.mockResolvedValue({
    items: [],
    pagination: { page: 1, limit: 50, totalCount: 0, totalPages: 0 },
    counts: { all: 0, mine: 0, shared: 0 },
  });
  api.get.mockResolvedValue(DETAIL);
  api.listVersions.mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('notification deep link', () => {
  it('opens the shared tab and the artifact, then drops the id from the URL', async () => {
    search.params = new URLSearchParams('tab=shared&artifactId=a9');
    render(<ArtifactsPage />);

    expect(await screen.findByRole('dialog', { name: 'pricing.pdf' })).toBeTruthy();
    expect(api.get).toHaveBeenCalledWith('a9');
    expect(router.replace).toHaveBeenCalledWith('/artifacts/?tab=shared', { scroll: false });
    expect(useArtifactsStore.getState().ownership).toBe('shared');
    await waitFor(() => expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ ownership: 'shared' })));
  });

  it('lists once on a first visit from a link, and only the linked tab', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    search.params = new URLSearchParams('tab=shared&artifactId=a9');
    render(<ArtifactsPage />);

    expect(await screen.findByRole('dialog', { name: 'pricing.pdf' })).toBeTruthy();
    // Past the 300 ms search debounce, the last thing that could start another list.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });
    vi.useRealTimers();
    expect(api.list).toHaveBeenCalledTimes(1);
    expect(api.list).toHaveBeenCalledWith(expect.objectContaining({ ownership: 'shared' }));
  });

  it('works when the page is already open on another tab', async () => {
    search.params = new URLSearchParams('tab=mine');
    const { rerender } = render(<ArtifactsPage />);
    await waitFor(() => expect(useArtifactsStore.getState().ownership).toBe('mine'));
    router.replace.mockClear();

    search.params = new URLSearchParams('tab=shared&artifactId=a9');
    rerender(<ArtifactsPage />);

    expect(await screen.findByRole('dialog', { name: 'pricing.pdf' })).toBeTruthy();
    expect(useArtifactsStore.getState().ownership).toBe('shared');
    expect(router.replace).toHaveBeenCalledWith('/artifacts/?tab=shared', { scroll: false });
    expect(router.replace).not.toHaveBeenCalledWith('/artifacts/?tab=mine', { scroll: false });
  });

  it("a failure of our own is not 'no longer available': it could not open it, in generic words", async () => {
    api.get.mockRejectedValue(new Error('404'));
    search.params = new URLSearchParams('tab=shared&artifactId=a9');
    render(<ArtifactsPage />);

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Couldn't open this artifact", expect.objectContaining({ showCloseButton: true })),
    );
    expect(toastError).not.toHaveBeenCalledWith('This artifact is no longer available');
    expect(toastError.mock.calls[0][1].description).not.toMatch(/404/);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it.each([404, 410])('a %i from the server reads as gone', async (statusCode) => {
    api.get.mockRejectedValue({ type: 'NOT_FOUND', statusCode, message: 'Artifact not found' });
    search.params = new URLSearchParams('tab=shared&artifactId=gone');
    render(<ArtifactsPage />);

    await waitFor(() => expect(toastError).toHaveBeenCalledWith('This artifact is no longer available'));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it("a refusal is not 'no longer available': it says it could not open it and why", async () => {
    api.get.mockRejectedValue({
      type: 'AUTHORIZATION_ERROR',
      statusCode: 403,
      message: 'Your role cannot open artifacts shared from another team',
      requestId: 'req-5',
    });
    search.params = new URLSearchParams('tab=shared&artifactId=a9');
    render(<ArtifactsPage />);

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Couldn't open this artifact", {
        description: 'Your role cannot open artifacts shared from another team. Reference: req-5',
        showCloseButton: true,
      }),
    );
    expect(toastError).not.toHaveBeenCalledWith('This artifact is no longer available');
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
