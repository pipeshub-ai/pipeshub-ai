import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook } from '@testing-library/react';

// The chat page's address: `useOpenProjectDetail` counts answers by the open it names.
const nav = vi.hoisted(() => {
  let params = new URLSearchParams();
  const subs = new Set<() => void>();
  return {
    get params() {
      return params;
    },
    go(search: string) {
      params = new URLSearchParams(search);
      subs.forEach((f) => f());
    },
    subscribe(f: () => void) {
      subs.add(f);
      return () => {
        subs.delete(f);
      };
    },
  };
});
vi.mock('next/navigation', async () => {
  const { useSyncExternalStore } = await import('react');
  return {
    usePathname: () => '/chat/',
    useSearchParams: () => useSyncExternalStore(nav.subscribe, () => nav.params),
  };
});

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

import { apiClient } from '@/lib/api';
import { ErrorType } from '@/lib/api/api-error';
import { clearSessionCache } from '@/lib/api/session-cache';
import { ProjectApi } from '@/chat/project-api';
import { useOpenProjectDetail, useProjectDetail } from '../use-project-detail';
import { projectDetailKey } from '@/chat/project-api';
import { refreshSwrKey } from '@/lib/api/swr-cache';

const api = vi.mocked(apiClient);
const PROJECT = { _id: 'p1', name: 'Launch plan', color: '#f00', role: 'owner' };
const projectGets = (id = 'p1') => api.get.mock.calls.filter(([url]) => url === `/api/v1/projects/${id}`).length;
const failure = (statusCode: number) => ({ type: ErrorType.SERVER_ERROR, message: 'x', statusCode });

async function settle(ms = 20) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

const mountReader = (projectId: string | null = 'p1') => renderHook(() => ({ ...useProjectDetail(projectId) }));

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  clearSessionCache();
  api.get.mockResolvedValue({ data: { project: PROJECT } });
  api.post.mockResolvedValue({ data: { project: PROJECT } });
  api.delete.mockResolvedValue({ data: { removed: true } });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('useProjectDetail', () => {
  it('makes one quiet request for the chat page and the project sidebar together', async () => {
    const page = mountReader();
    const sidebar = mountReader();
    await settle();

    expect(projectGets()).toBe(1);
    expect(api.get).toHaveBeenCalledWith('/api/v1/projects/p1', { suppressErrorToast: true });
    expect(page.result.current.project?.name).toBe('Launch plan');
    expect(sidebar.result.current.project?.name).toBe('Launch plan');
  });

  it('reuses the project for a remount within 60 s', async () => {
    mountReader().unmount();
    await settle(30_000);
    mountReader();
    await settle();

    expect(projectGets()).toBe(1);
  });

  it('makes no request without a project', async () => {
    const view = mountReader(null);
    await settle();

    expect(api.get).not.toHaveBeenCalled();
    expect(view.result.current).toEqual({ project: null, unavailable: false, gone: false });
  });

  it.each(['pin', 'unpin', 'archive', 'unarchive'] as const)('refetches that project only after %s', async (action) => {
    mountReader('p1');
    mountReader('p2');
    await settle();

    await act(async () => {
      await ProjectApi[action]('p1');
    });
    await settle();

    expect(projectGets('p1')).toBe(2);
    expect(projectGets('p2')).toBe(1);
  });

  it('does not refetch after a failed pin', async () => {
    mountReader();
    await settle();
    api.post.mockRejectedValueOnce(new Error('500'));

    await act(async () => {
      await expect(ProjectApi.pin('p1')).rejects.toThrow('500');
    });
    await settle();

    expect(projectGets()).toBe(1);
  });

  it('does not refetch after an update: the workspace writes its own copy', async () => {
    mountReader();
    await settle();
    api.patch.mockResolvedValue({ data: { project: PROJECT } });

    await act(async () => {
      await ProjectApi.update('p1', { name: 'Renamed' });
    });
    await settle();

    expect(projectGets()).toBe(1);
  });

  it.each([
    ['deleting it', () => ProjectApi.remove('p1')],
    ['leaving it', () => ProjectApi.leave('p1', 'me')],
  ])('shows the project as gone after %s, with no request, now and on the next mount', async (_name, write) => {
    const open = mountReader();
    await settle();

    await act(async () => {
      await write();
    });
    await settle();
    expect(open.result.current).toMatchObject({ project: null, unavailable: true, gone: true });
    open.unmount();

    const back = mountReader();
    await settle();
    expect(back.result.current.gone).toBe(true);
    expect(projectGets()).toBe(1);
  });

  it('keeps the project after removing someone else from it', async () => {
    const open = mountReader();
    await settle();

    await act(async () => {
      await ProjectApi.removeMember('p1', 'someone-else');
    });
    await settle();

    expect(open.result.current.project?.name).toBe('Launch plan');
  });

  it('keeps the project when leaving was refused (membership through a team)', async () => {
    const open = mountReader();
    await settle();
    api.delete.mockResolvedValueOnce({ data: { removed: false } });

    await act(async () => {
      await ProjectApi.leave('p1', 'me');
    });
    await settle();

    expect(open.result.current.project?.name).toBe('Launch plan');
  });

  it('keeps the project shown when a later refresh fails, and drops it on a 404', async () => {
    mountReader().unmount();
    await settle(61_000);

    api.get.mockRejectedValueOnce(failure(500));
    const afterServerError = mountReader();
    await settle();
    expect(afterServerError.result.current).toMatchObject({ unavailable: false, gone: false });
    expect(afterServerError.result.current.project?.name).toBe('Launch plan');
    afterServerError.unmount();

    api.get.mockRejectedValueOnce(failure(404));
    const afterNotFound = mountReader();
    await settle();
    expect(afterNotFound.result.current).toMatchObject({ project: null, unavailable: true, gone: true });
  });

  it('reports a failure before anything loaded as unavailable but not gone', async () => {
    api.get.mockRejectedValueOnce(new Error('network'));
    const view = mountReader();
    await settle();

    expect(view.result.current).toEqual({ project: null, unavailable: true, gone: false });
  });

  it('starts over after sign-out', async () => {
    mountReader().unmount();
    await settle();

    clearSessionCache();
    mountReader();
    await settle();

    expect(projectGets()).toBe(2);
  });
});

describe('useOpenProjectDetail: only what this open was told counts', () => {
  /** The next GET of the project answers after `ms`: the project, or a failure with `status`. */
  function answer(ms: number, status?: number) {
    api.get.mockImplementationOnce(
      () =>
        new Promise((resolve, reject) => {
          setTimeout(() => (status ? reject(failure(status)) : resolve({ data: { project: PROJECT } })), ms);
        }),
    );
  }
  /** The chat page's reader of p1, with every state it rendered. */
  function openReader() {
    const seen: ReturnType<typeof useOpenProjectDetail>[] = [];
    const view = renderHook(() => {
      const state = useOpenProjectDetail('p1');
      seen.push(state);
      return state;
    });
    return { view, seen };
  }
  async function navigate(search: string) {
    act(() => nav.go(search));
    await settle(0);
  }

  beforeEach(() => {
    act(() => nav.go('conversationId=c-0'));
  });

  it('asks once per open, a project home too: an earlier open’s yes is not this one’s', async () => {
    await navigate('projectId=p1');
    const { view } = openReader();
    await settle();
    expect(view.result.current.project?.name).toBe('Launch plan');
    answer(100);
    await navigate('projectId=p1&conversationId=c-1');
    // Nothing the open before was told stands in while this one's answer is out.
    expect(view.result.current).toEqual({ project: null, unavailable: false, gone: false });
    await settle(100);
    expect(view.result.current.project?.name).toBe('Launch plan');
    await navigate('projectId=p1');
    await settle();
    expect(projectGets()).toBe(3);
  });

  // This open's own no, or its failure, decides: the yes the open before was told offers nothing.
  it.each([
    ['refused', 403, true],
    ['failed', 500, false],
  ] as const)('this open was %s: nothing of the open before is offered', async (_l, status, gone) => {
    await navigate('projectId=p1');
    const { view } = openReader();
    await settle();
    answer(10, status);
    await navigate('projectId=p1&conversationId=c-1');
    await settle(10);
    expect(view.result.current).toEqual({ project: null, unavailable: true, gone });
  });

  it('the newest read asked holds: an older yes landing after a newer no is not shown', async () => {
    await navigate('projectId=p1&conversationId=c-1');
    answer(300);
    const { view, seen } = openReader();
    await settle(50);
    // Another screen refreshes the project while this open's read is out; this person was removed meanwhile.
    answer(10, 403);
    act(() => refreshSwrKey(projectDetailKey('p1')));
    await settle(400);
    expect(view.result.current).toMatchObject({ project: null, gone: true });
    expect(seen.filter((s) => s.project)).toEqual([]);
  });

  it.each([
    ['deleting it', () => ProjectApi.remove('p1')],
    ['leaving it', () => ProjectApi.leave('p1', 'me')],
  ])('a yes asked before %s in this tab lands after it: the project stays gone', async (_name, write) => {
    await navigate('projectId=p1&conversationId=c-1');
    answer(300);
    const { view } = openReader();
    await settle(50);
    await act(async () => {
      await write();
    });
    await settle(400);
    expect(view.result.current).toMatchObject({ project: null, gone: true });
    expect(mountReader().result.current).toMatchObject({ project: null, gone: true });
  });

  it('an older yes landing while a newer read is out waits for it, and the newer no holds', async () => {
    await navigate('projectId=p1&conversationId=c-1');
    answer(300);
    const { view, seen } = openReader();
    await settle(50);
    // The refresh is asked after the removal and answers after the older yes.
    answer(600, 403);
    act(() => refreshSwrKey(projectDetailKey('p1')));
    await settle(400);
    expect(seen.filter((s) => s.project)).toEqual([]);
    await settle(400);
    expect(view.result.current).toMatchObject({ project: null, gone: true });
    expect(seen.filter((s) => s.project)).toEqual([]);
  });

  it('a failure after this open was told yes does not take the yes back', async () => {
    await navigate('projectId=p1&conversationId=c-1');
    const { view } = openReader();
    await settle();
    answer(10, 500);
    act(() => refreshSwrKey(projectDetailKey('p1')));
    await settle(20);
    expect(view.result.current.project?.name).toBe('Launch plan');
  });

  // A failure is never handed to another screen's reader.
  it('after this open’s read failed, another screen’s reader asks again and shows the project', async () => {
    await navigate('projectId=p1&conversationId=c-1');
    answer(10, 500);
    openReader();
    await settle(20);
    const other = mountReader();
    await settle();
    expect(projectGets()).toBe(2);
    expect(other.result.current.project?.name).toBe('Launch plan');
  });

  it('another screen’s reader mounting while this open’s read is out waits for it', async () => {
    await navigate('projectId=p1&conversationId=c-1');
    answer(100);
    openReader();
    await settle(10);
    const other = mountReader();
    await settle(100);
    expect(projectGets()).toBe(1);
    expect(other.result.current.project?.name).toBe('Launch plan');
  });

  // An older read's dedupe window ending does not end a newer one's.
  it('an older yes’s minute ending leaves a newer yes shared', async () => {
    await navigate('projectId=p1&conversationId=c-1');
    openReader();
    await settle();
    await settle(30_000);
    await navigate('projectId=p1&conversationId=c-2');
    await settle();
    expect(projectGets()).toBe(2);
    // The first read's minute is over; the second's is not.
    await settle(40_000);
    const other = mountReader();
    await settle();
    expect(projectGets()).toBe(2);
    expect(other.result.current.project?.name).toBe('Launch plan');
  });
});
