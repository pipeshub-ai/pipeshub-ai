/**
 * The project Files card reloads its list after an upload. When a sign-out
 * cancelled the upload it must not: the reload (and the request creating the
 * project's storage) would run in the next person's session.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const upload = vi.hoisted(() => ({ uploadFiles: vi.fn() }));
const projectApi = vi.hoisted(() => ({ ensureKnowledgeBase: vi.fn() }));
const hubApi = vi.hoisted(() => ({ getNodeChildren: vi.fn() }));
const kbApi = vi.hoisted(() => ({ deleteRecord: vi.fn() }));
vi.mock('../../hooks/use-kb-stream-upload', () => ({ useKbStreamUpload: () => upload }));
vi.mock('@/chat/project-api', () => ({ ProjectApi: projectApi }));
vi.mock('@/knowledge-base/api', () => ({ KnowledgeHubApi: hubApi, KnowledgeBaseApi: kbApi }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { FilesCard } from '../files-card';
import { useToastStore } from '@/lib/store/toast-store';

function chooseFile(container: HTMLElement) {
  const input = container.querySelector('input[type="file"]') as HTMLInputElement;
  fireEvent.change(input, { target: { files: [new File(['x'], 'a.txt')] } });
}

async function uploadAndSettle(finished: boolean) {
  upload.uploadFiles.mockResolvedValue(finished);
  projectApi.ensureKnowledgeBase.mockResolvedValue('kb-1');
  hubApi.getNodeChildren.mockResolvedValue({ items: [] });
  const { container } = render(
    <Theme>
      <FilesCard projectId="p1" linkedKnowledgeBaseId={null} canEdit onKbCreated={vi.fn()} />
    </Theme>,
  );
  chooseFile(container);
  await act(async () => {});
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('the project Files card after an upload', () => {
  it('reloads its list when the upload finished', async () => {
    await uploadAndSettle(true);

    expect(projectApi.ensureKnowledgeBase).toHaveBeenCalledWith('p1');
    expect(hubApi.getNodeChildren).toHaveBeenCalledTimes(1);
  });

  it('sends nothing more when a sign-out cancelled the upload', async () => {
    await uploadAndSettle(false);

    expect(projectApi.ensureKnowledgeBase).not.toHaveBeenCalled();
    expect(hubApi.getNodeChildren).not.toHaveBeenCalled();
  });
});

describe('a list that lags behind the upload', () => {
  it('is read again until it has the new file, and then left alone', async () => {
    vi.useFakeTimers();
    try {
      upload.uploadFiles.mockResolvedValue(true);
      hubApi.getNodeChildren.mockResolvedValue({ items: [] });
      const { container } = render(
        <Theme>
          <FilesCard projectId="p1" linkedKnowledgeBaseId="kb-1" canEdit onKbCreated={vi.fn()} />
        </Theme>,
      );
      await act(async () => {});
      chooseFile(container);
      await act(async () => {});
      hubApi.getNodeChildren.mockResolvedValue({ items: [{ id: 'rec-1', name: 'a.txt' }] });
      await act(() => vi.advanceTimersByTimeAsync(2_000));

      expect(screen.getByText('a.txt')).toBeTruthy();
      const reads = hubApi.getNodeChildren.mock.calls.length;
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(hubApi.getNodeChildren).toHaveBeenCalledTimes(reads);
    } finally {
      vi.useRealTimers();
    }
  });

  it('is not read again once the card is gone', async () => {
    vi.useFakeTimers();
    try {
      upload.uploadFiles.mockResolvedValue(true);
      hubApi.getNodeChildren.mockResolvedValue({ items: [] });
      const { container, unmount } = render(
        <Theme>
          <FilesCard projectId="p1" linkedKnowledgeBaseId="kb-1" canEdit onKbCreated={vi.fn()} />
        </Theme>,
      );
      await act(async () => {});
      chooseFile(container);
      await act(async () => {});
      const reads = hubApi.getNodeChildren.mock.calls.length;
      unmount();
      await vi.advanceTimersByTimeAsync(60_000);
      expect(hubApi.getNodeChildren).toHaveBeenCalledTimes(reads);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('an editor who may not change the files', () => {
  const REASON = /editor through a team/;
  const show = (kbId: string | null, isDirectEditor: boolean) =>
    render(
      <Theme>
        <FilesCard projectId="p1" linkedKnowledgeBaseId={kbId} canEdit isDirectEditor={isDirectEditor} onKbCreated={vi.fn()} />
      </Theme>,
    );

  it('gets the reason instead of upload and remove when the collection refuses them', async () => {
    hubApi.getNodeChildren.mockResolvedValue({
      items: [{ id: 'rec-1', name: 'plan.pdf' }],
      permissions: { canUpload: false },
    });
    show('kb-1', false);

    expect(await screen.findByText(REASON)).toBeTruthy();
    expect(screen.getByText('plan.pdf')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Upload files' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Remove file' })).toBeNull();
  });

  it('keeps the upload when the collection allows it, however the role was given', async () => {
    hubApi.getNodeChildren.mockResolvedValue({ items: [], permissions: { canUpload: true } });
    show('kb-1', false);
    await act(async () => {});

    expect(screen.getByRole('button', { name: 'Upload files' })).toBeTruthy();
    expect(screen.queryByText(REASON)).toBeNull();
  });

  it('shows the reason while the project has no collection yet', () => {
    show(null, false);

    expect(screen.getByText(REASON)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Upload files' })).toBeNull();
  });
});

describe('removing a file the server refuses to remove', () => {
  it("says the removal failed and why: the delete is quiet, so this toast is the only one", async () => {
    useToastStore.getState().clearAll();
    hubApi.getNodeChildren.mockResolvedValue({ items: [{ id: 'rec-1', name: 'plan.pdf' }] });
    // What apiClient rejects with for the quiet delete.
    kbApi.deleteRecord.mockRejectedValue({
      type: 'AUTHORIZATION_ERROR',
      statusCode: 403,
      message: 'Only the project owner can remove its files',
      requestId: 'req-2',
    });
    render(
      <Theme>
        <FilesCard projectId="p1" linkedKnowledgeBaseId="kb-1" canEdit onKbCreated={vi.fn()} />
      </Theme>,
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Remove file' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }));

    await waitFor(() =>
      expect(useToastStore.getState().toasts.map((t) => [t.variant, t.title, t.description])).toEqual([
        ['error', "Couldn't remove the file", 'Only the project owner can remove its files. Reference: req-2'],
      ]),
    );
    expect(screen.getByText('plan.pdf')).toBeTruthy();
  });
});
