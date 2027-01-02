/**
 * Unit tests for `useKbStreamUpload` — per-file SSE event mapping onto
 * `useUploadStore`, the pre-fail path when `getKbId` rejects, and the
 * `finalizeSession` safety net on a mid-stream error.
 *
 * Renders through a bare `react-dom/client` root rather than
 * `@testing-library/react`'s `renderHook` — `@testing-library/dom` (a
 * transitive dep of `@testing-library/react`) is missing from this
 * environment's `node_modules` (pre-existing gap, unrelated to this hook).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import React from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { act } from 'react-dom/test-utils';
import { useUploadStore } from '@/lib/store/upload-store';
import { clearSessionCache } from '@/lib/api/session-cache';
import { refusedPictures } from '@/lib/api/upload-readiness';

vi.mock('@/lib/store/auth-store', () => ({
  useAuthStore: { getState: () => ({ isHydrated: true }) },
  hydrateAuthStore: vi.fn(),
  LOGIN_NAVIGATION_EVENT: 'pipeshub:request-login-navigation',
}));

interface FakeEvent {
  event: string;
  data: Record<string, unknown>;
}

let scriptedEvents: FakeEvent[] = [];
let scriptedError: Error | null = null;

vi.mock('@/knowledge-base/api', () => ({
  KnowledgeBaseApi: {
    streamUpload: vi.fn(
      async (
        _kbId: string,
        _folderId: string | null,
        _files: File[],
        _filesMetadata: unknown,
        options: { onEvent: (e: FakeEvent) => void; onError: (e: Error) => void },
      ) => {
        for (const evt of scriptedEvents) options.onEvent(evt);
        if (scriptedError) {
          options.onError(scriptedError);
          throw scriptedError;
        }
      },
    ),
  },
}));

import { useKbStreamUpload } from '../use-kb-stream-upload';

function makeFile(name: string): File {
  return new File(['content'], name, { type: 'text/plain' });
}

/** Minimal `renderHook` replacement — mounts a bare component and captures the hook's return value. */
function mountHook<T>(useHook: () => T): { current: T } {
  const resultRef: { current: T | undefined } = { current: undefined };
  function Harness() {
    const value = useHook();
    // eslint-disable-next-line react-hooks/immutability -- test-only `renderHook` stand-in (see file docblock); writes the hook's value out for assertions, not a real render-time mutation.
    resultRef.current = value;
    return null;
  }
  const container = document.createElement('div');
  document.body.appendChild(container);
  act(() => {
    const root: Root = createRoot(container);
    root.render(React.createElement(Harness));
  });
  return resultRef as { current: T };
}

beforeEach(() => {
  useUploadStore.getState().clearAll();
  scriptedEvents = [];
  scriptedError = null;
  vi.clearAllMocks();
});

afterEach(() => {
  document.body.innerHTML = '';
});

describe('useKbStreamUpload', () => {
  it('maps file:succeeded + done onto a completed store row', async () => {
    scriptedEvents = [
      { event: 'file:succeeded', data: { filePath: 'a.txt' } },
      { event: 'done', data: {} },
    ];
    const getKbId = vi.fn().mockResolvedValue('kb1');
    const onUploaded = vi.fn();
    const hook = mountHook(() => useKbStreamUpload({ getKbId, onUploaded }));

    await act(async () => {
      await hook.current.uploadFiles([makeFile('a.txt')]);
    });

    const items = useUploadStore.getState().items;
    expect(items).toHaveLength(1);
    expect(items[0]!.status).toBe('completed');
    expect(onUploaded).toHaveBeenCalledTimes(1);
  });

  it('maps file:failed with server errors onto a failed store row', async () => {
    scriptedEvents = [
      { event: 'file:failed', data: { filePath: 'bad.txt', errors: ['Unsupported file type'] } },
      { event: 'done', data: {} },
    ];
    const getKbId = vi.fn().mockResolvedValue('kb1');
    const hook = mountHook(() => useKbStreamUpload({ getKbId }));

    await act(async () => {
      await hook.current.uploadFiles([makeFile('bad.txt')]);
    });

    const items = useUploadStore.getState().items;
    expect(items[0]!.status).toBe('failed');
    expect(items[0]!.errors).toEqual(['Unsupported file type']);
  });

  it('takes out a picture no model can read yet, sends the rest, and sends nothing when only pictures were chosen', async () => {
    const { KnowledgeBaseApi } = await import('@/knowledge-base/api');
    vi.mocked(refusedPictures).mockImplementation(async (entries) => entries.filter((e) => e.file.name === 'photo.png'));
    scriptedEvents = [
      { event: 'file:succeeded', data: { filePath: 'a.txt' } },
      { event: 'done', data: {} },
    ];
    const hook = mountHook(() => useKbStreamUpload({ getKbId: async () => 'kb1' }));
    const send = (...names: string[]) => act(async () => void (await hook.current.uploadFiles(names.map(makeFile))));

    await send('photo.png');
    expect(KnowledgeBaseApi.streamUpload).not.toHaveBeenCalled();
    expect(useUploadStore.getState().items.map((i) => i.status)).toEqual(['failed']);

    useUploadStore.getState().clearAll();
    await send('a.txt', 'photo.png');
    vi.mocked(refusedPictures).mockImplementation(async () => []);
    expect(vi.mocked(KnowledgeBaseApi.streamUpload).mock.calls.map((c) => (c[2] as File[]).map((f) => f.name))).toEqual([['a.txt']]);
    expect(Object.fromEntries(useUploadStore.getState().items.map((i) => [i.name, i.status]))).toEqual({
      'a.txt': 'completed',
      'photo.png': 'failed',
    });
  });

  it('sends nothing when the person signs out while a picture is being asked about', async () => {
    const { KnowledgeBaseApi } = await import('@/knowledge-base/api');
    vi.mocked(refusedPictures).mockImplementationOnce(async () => {
      clearSessionCache();
      return [];
    });
    const hook = mountHook(() => useKbStreamUpload({ getKbId: async () => 'kb1' }));
    let finished: boolean | undefined;
    await act(async () => {
      finished = await hook.current.uploadFiles([makeFile('a.txt'), makeFile('photo.png')]);
    });
    expect(finished).toBe(false);
    expect(KnowledgeBaseApi.streamUpload).not.toHaveBeenCalled();
  });

  it('fails every file immediately, without calling streamUpload, when getKbId rejects', async () => {
    const { KnowledgeBaseApi } = await import('@/knowledge-base/api');
    const getKbId = vi.fn().mockRejectedValue(new Error('ensure failed'));
    const hook = mountHook(() => useKbStreamUpload({ getKbId }));

    await act(async () => {
      await hook.current.uploadFiles([makeFile('a.txt'), makeFile('b.txt')]);
    });

    const items = useUploadStore.getState().items;
    expect(items).toHaveLength(2);
    expect(items.every((i) => i.status === 'failed')).toBe(true);
    expect(KnowledgeBaseApi.streamUpload).not.toHaveBeenCalled();
  });

  it('fails rows still in flight when the stream throws mid-batch (finalizeSession safety net)', async () => {
    // No terminal event scripted for this row — only a stream-level error.
    scriptedEvents = [];
    scriptedError = new Error('connection dropped');
    const getKbId = vi.fn().mockResolvedValue('kb1');
    const hook = mountHook(() => useKbStreamUpload({ getKbId }));

    await act(async () => {
      await hook.current.uploadFiles([makeFile('a.txt')]);
    });

    const items = useUploadStore.getState().items;
    expect(items[0]!.status).toBe('failed');
    expect(items[0]!.errors?.[0]).toContain('connection dropped');
  });

  it('keeps a finished upload completed when the connection drops after `done`', async () => {
    // The server finished the batch, then the response closed uncleanly.
    scriptedEvents = [{ event: 'done', data: {} }];
    scriptedError = new Error('The connection to PipesHub dropped before this finished. Please try again.');
    const getKbId = vi.fn().mockResolvedValue('kb1');
    const onUploaded = vi.fn();
    const hook = mountHook(() => useKbStreamUpload({ getKbId, onUploaded }));

    await act(async () => {
      await hook.current.uploadFiles([makeFile('a.txt')]);
    });

    const items = useUploadStore.getState().items;
    expect(items[0]!.status).toBe('completed');
    expect(onUploaded).toHaveBeenCalledTimes(1);
  });

  it('never fails a row the server already reported as succeeded', async () => {
    scriptedEvents = [{ event: 'file:succeeded', data: { filePath: 'a.txt' } }];
    scriptedError = new Error('connection dropped');
    const getKbId = vi.fn().mockResolvedValue('kb1');
    const hook = mountHook(() => useKbStreamUpload({ getKbId }));

    await act(async () => {
      await hook.current.uploadFiles([makeFile('a.txt')]);
    });

    expect(useUploadStore.getState().items[0]!.status).toBe('completed');
  });

  it('matches a succeeded event whose path the server prefixed', async () => {
    scriptedEvents = [
      { event: 'file:succeeded', data: { filePath: '/a.txt' } },
      { event: 'file:failed', data: { filePath: 'dir/b.txt', errors: ['Too big'] } },
    ];
    scriptedError = new Error('connection dropped');
    const getKbId = vi.fn().mockResolvedValue('kb1');
    const hook = mountHook(() => useKbStreamUpload({ getKbId }));

    await act(async () => {
      await hook.current.uploadFiles([makeFile('a.txt'), makeFile('b.txt')]);
    });

    const byName = Object.fromEntries(useUploadStore.getState().items.map((i) => [i.name, i]));
    expect(byName['a.txt']!.status).toBe('completed');
    expect(byName['b.txt']!.errors).toEqual(['Too big']);
  });

  it('is a no-op for an empty file list', async () => {
    const getKbId = vi.fn();
    const hook = mountHook(() => useKbStreamUpload({ getKbId }));

    await act(async () => {
      await hook.current.uploadFiles([]);
    });

    expect(getKbId).not.toHaveBeenCalled();
    expect(useUploadStore.getState().items).toHaveLength(0);
  });

  it('cancels the upload at sign-out and writes no result for the next person', async () => {
    const { KnowledgeBaseApi } = await import('@/knowledge-base/api');
    let signal: AbortSignal | undefined;
    vi.mocked(KnowledgeBaseApi.streamUpload).mockImplementationOnce(
      (_kb, _folder, _files, _meta, options) =>
        new Promise<void>((_resolve, reject) => {
          signal = options.signal;
          options.signal?.addEventListener('abort', () => reject(new Error('aborted')));
        }),
    );
    const onUploaded = vi.fn();
    const hook = mountHook(() => useKbStreamUpload({ getKbId: vi.fn().mockResolvedValue('kb1'), onUploaded }));

    let upload!: Promise<boolean>;
    await act(async () => {
      upload = hook.current.uploadFiles([makeFile('a.txt')]);
    });
    clearSessionCache();
    let finished: boolean | undefined;
    await act(async () => {
      finished = await upload;
    });

    // Tells the caller, so it sends nothing more for this upload.
    expect(finished).toBe(false);
    expect(signal?.aborted).toBe(true);
    expect(useUploadStore.getState().items).toEqual([]);
    expect(onUploaded).not.toHaveBeenCalled();
  });

  it('keeps working after an upload that finished within the session', async () => {
    scriptedEvents = [
      { event: 'file:succeeded', data: { filePath: 'a.txt' } },
      { event: 'done', data: {} },
    ];
    const hook = mountHook(() => useKbStreamUpload({ getKbId: vi.fn().mockResolvedValue('kb1') }));
    let finished: boolean | undefined;
    await act(async () => {
      finished = await hook.current.uploadFiles([makeFile('a.txt')]);
    });
    expect(finished).toBe(true);

    // The finished upload no longer listens for the session end.
    clearSessionCache();
    expect(useUploadStore.getState().items).toEqual([]);
    const { KnowledgeBaseApi } = await import('@/knowledge-base/api');
    expect(vi.mocked(KnowledgeBaseApi.streamUpload).mock.calls[0][4].signal?.aborted).toBe(false);
  });
});
