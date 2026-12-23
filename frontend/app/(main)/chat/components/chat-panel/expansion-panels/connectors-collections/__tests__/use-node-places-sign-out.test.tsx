/**
 * A place lookup still out when one person signs out, or when another person signs in, belongs to the first person.
 * The next person asks for themselves, at once, and sees their own answer: never "Loading sources…" with nothing to
 * press, and never the first person's answer. A chat alone (no Collections page opened) is enough. The real API
 * client runs; only its transport is replaced, so each answer is released by hand.
 */
import React from 'react';
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, renderHook, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import type { AxiosAdapter, InternalAxiosRequestConfig } from 'axios';
import '@/lib/__tests__/test-i18n';
import { useChatStore } from '@/chat/store';
import { useAuthStore } from '@/config';
import { apiClient } from '@/lib/api';
import { clearSessionCache } from '@/lib/api/session-cache';
import { KnowledgeHubApi } from '@/app/(main)/knowledge-base/api';
import { MentionMenu, type MentionSourcesOptions } from '@/chat/components/mention-menu';
import { useNodePlaces } from '../knowledge-tree';

type Pending = { url: string; token: string; answer: (status: number, data: unknown) => void };
const pending: Pending[] = [];
let originalAdapter: InternalAxiosRequestConfig['adapter'];
const adapter: AxiosAdapter = (config) =>
  new Promise((resolve, reject) => {
    const answer = (status: number, data: unknown) => {
      const response = { data, status, statusText: String(status), headers: {}, config, request: {} };
      if (status >= 400) reject(Object.assign(new Error(`HTTP ${status}`), { response, config, isAxiosError: true }));
      else resolve(response);
    };
    const auth = config.headers?.Authorization;
    pending.push({ url: config.url ?? '', token: typeof auth === 'string' ? auth : '', answer });
  });
const lookups = () => pending.filter((p) => p.url.includes('/knowledge-hub/nodes/'));
const asked = (id: string) => pending.filter((p) => p.url.includes(`/${id}`));
const crumbs = (id: string, name: string) => ({
  items: [],
  pagination: { nextCursor: null },
  breadcrumbs: [
    { id: 'root-app', name: 'Root', nodeType: 'app' },
    { id, name, nodeType: 'recordGroup' },
  ],
});
const signIn = (id: string) => useAuthStore.setState({ user: { id } as never, accessToken: `t-${id}`, isAuthenticated: true } as never);
/** As the app signs out: the person first, then the session's caches. */
const signOut = () => {
  useAuthStore.setState({ user: null, accessToken: null, isAuthenticated: false } as never);
  clearSessionCache();
};
const wait = (ms: number) => act(() => new Promise((resolve) => setTimeout(resolve, ms)));

function Menu({ sources }: { sources: MentionSourcesOptions }) {
  return (
    <Theme>
      <MentionMenu query="" onPick={vi.fn()} onClearQuery={vi.fn()} maxHeight={400} listId="menu" onActiveChange={vi.fn()} footer={null} sources={sources} />
    </Theme>
  );
}

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.scrollTo = vi.fn() as unknown as typeof Element.prototype.scrollTo;
  originalAdapter = apiClient.defaults.adapter;
  apiClient.defaults.adapter = adapter;
});
afterAll(() => {
  apiClient.defaults.adapter = originalAdapter;
});

let n = 0;
beforeEach(() => {
  n += 1;
  pending.length = 0;
  clearSessionCache();
  useChatStore.setState({ collectionMetaCache: {}, collectionNamesCache: {}, projectScope: null });
});
afterEach(() => {
  cleanup();
  useAuthStore.setState({ user: null, accessToken: null, isAuthenticated: false } as never);
});

describe('place lookups across a sign-out', () => {
  it('a lookup the last person left pending: the next person asks again and sees their own refusal, not "Loading sources…"', async () => {
    const x = `x-${n}`;
    const sources: MentionSourcesOptions = { onlyUnder: [{ id: x, name: '', nodeType: 'recordGroup', connector: '' }], projectFiles: null };
    signIn('user-a');
    const a = render(<Menu sources={sources} />);
    await waitFor(() => expect(asked(x)).toHaveLength(1));
    const fromA = asked(x)[0];
    expect(screen.getByTestId('mention-group-loading-sources')).toBeTruthy();

    act(() => signOut());
    a.unmount();
    signIn('user-b');
    render(<Menu sources={sources} />);
    await waitFor(() => expect(asked(x)).toHaveLength(2));
    const fromB = asked(x)[1];
    expect(fromB.token).toBe('Bearer t-user-b');
    act(() => fromB.answer(403, { detail: 'Node not found' }));
    await waitFor(() => expect(useChatStore.getState().collectionMetaCache[x]).toMatchObject({ name: '', unavailable: true }));
    expect(screen.queryByTestId('mention-group-loading-sources')).toBeNull();

    // The first person's answer arrives after all: it changes nothing for the next person.
    act(() => fromA.answer(200, crumbs(x, 'Secret of A')));
    await wait(50);
    expect(JSON.stringify(useChatStore.getState().collectionMetaCache)).not.toContain('Secret of A');
    expect(document.body.textContent).not.toContain('Secret of A');
  });

  it('a failing lookup waiting for its retry at sign-out is not asked again for the next person by the old timer', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const x = `t-${n}`;
      signIn('user-a');
      const a = renderHook(() => useNodePlaces([{ id: x, nodeType: 'recordGroup' }]));
      await waitFor(() => expect(asked(x)).toHaveLength(1));
      act(() => asked(x)[0].answer(500, {}));
      await waitFor(() => expect(a.result.current.failing).toEqual([x]));
      act(() => signOut());
      a.unmount();
      signIn('user-b');
      // The old retry is due at 3 s: with no one showing the source, nothing is asked.
      await act(() => vi.advanceTimersByTimeAsync(10_000));
      expect(asked(x)).toHaveLength(1);
      const b = renderHook(() => useNodePlaces([{ id: x, nodeType: 'recordGroup' }]));
      await waitFor(() => expect(asked(x)).toHaveLength(2));
      expect(asked(x)[1].token).toBe('Bearer t-user-b');
      // A fresh start: no failure is carried over.
      expect(b.result.current.failing).toEqual([]);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('place lookups across a switch to another org with the menu open', () => {
  it('asks again at once in the new session, with nothing left waiting on the last one', async () => {
    const x = `o-${n}`;
    const sources: MentionSourcesOptions = { onlyUnder: [{ id: x, name: '', nodeType: 'recordGroup', connector: '' }], projectFiles: null };
    signIn('user-a');
    render(<Menu sources={sources} />);
    await waitFor(() => expect(asked(x)).toHaveLength(1));
    const before = asked(x)[0];
    act(() => clearSessionCache({ refetch: true }));
    await waitFor(() => expect(asked(x)).toHaveLength(2));
    act(() => before.answer(200, crumbs(x, 'Answered for the last session')));
    act(() => asked(x)[1].answer(200, crumbs(x, 'Team plan')));
    await waitFor(() => expect(screen.getByText('Team plan')).toBeTruthy());
    expect(document.body.textContent).not.toContain('Answered for the last session');
    expect(screen.queryByTestId('mention-group-loading-sources')).toBeNull();
  });
});

describe('place lookups of many sources across a switch to another org with the menu open', () => {
  it('asks the first 20 again at once: the lookups left out in the last session take no room', async () => {
    const nodes = Array.from({ length: 25 }, (_, i) => ({ id: `m-${n}-${i}`, nodeType: 'recordGroup' }));
    signIn('user-a');
    renderHook(() => useNodePlaces(nodes));
    // At most 20 out at once.
    await waitFor(() => expect(lookups()).toHaveLength(20));
    act(() => clearSessionCache({ refetch: true }));
    await waitFor(() => expect(lookups()).toHaveLength(40));
    await wait(50);
    expect(lookups()).toHaveLength(40);
    expect(new Set(lookups().slice(20).map((p) => p.url)).size).toBe(20);
  });
});

describe('place lookups when another person signs in without a session end', () => {
  it("asks again for the new person, and never writes the last person's late answer", async () => {
    const x = `u-${n}`;
    signIn('user-a');
    const a = renderHook(() => useNodePlaces([{ id: x, nodeType: 'recordGroup' }]));
    await waitFor(() => expect(asked(x)).toHaveLength(1));
    const fromA = asked(x)[0];
    a.unmount();

    signIn('user-b');
    renderHook(() => useNodePlaces([{ id: x, nodeType: 'recordGroup' }]));
    await waitFor(() => expect(asked(x)).toHaveLength(2));
    expect(asked(x)[1].token).toBe('Bearer t-user-b');

    act(() => fromA.answer(200, crumbs(x, 'Secret of A')));
    await wait(50);
    expect(JSON.stringify(useChatStore.getState().collectionMetaCache)).not.toContain('Secret of A');
    act(() => asked(x)[1].answer(403, {}));
    await waitFor(() => expect(useChatStore.getState().collectionMetaCache[x]).toMatchObject({ name: '', unavailable: true }));
  });
});

describe("the last person's lookups that settle after another person signs in", () => {
  it("a late refusal does not mark the next person's source, and a late failure is not counted for them", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const [x, y] = [`lx-${n}`, `ly-${n}`];
      const nodes = [x, y].map((id) => ({ id, nodeType: 'recordGroup' }));
      signIn('user-a');
      const hook = renderHook(() => useNodePlaces(nodes));
      await waitFor(() => expect(lookups()).toHaveLength(2));
      const [ax, ay] = [asked(x)[0], asked(y)[0]];

      signIn('user-b');
      await waitFor(() => expect(lookups()).toHaveLength(4));
      act(() => asked(x)[1].answer(200, crumbs(x, 'Plan of B')));
      await waitFor(() => expect(useChatStore.getState().collectionMetaCache[x]).toMatchObject({ name: 'Plan of B', ancestorIds: ['root-app'] }));

      act(() => ax.answer(403, {}));
      act(() => ay.answer(500, {}));
      await wait(50);
      expect(useChatStore.getState().collectionMetaCache[x].unavailable).toBeUndefined();
      // The next person's own lookup of y is still out: nothing has failed for them, and no retry is due.
      expect(hook.result.current.failing).toEqual([]);
      await act(() => vi.advanceTimersByTimeAsync(10_000));
      expect(asked(y)).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('the last 20 answers make no room: the next person still has at most 20 out', async () => {
    const nodes = Array.from({ length: 25 }, (_, i) => ({ id: `r-${n}-${i}`, nodeType: 'recordGroup' }));
    signIn('user-a');
    renderHook(() => useNodePlaces(nodes));
    await waitFor(() => expect(lookups()).toHaveLength(20));
    const fromA = lookups().slice();
    signIn('user-b');
    await waitFor(() => expect(lookups()).toHaveLength(40));
    act(() => fromA.forEach((p) => p.answer(500, {})));
    await wait(50);
    expect(lookups()).toHaveLength(40);
  });

  it('a retry due after sign-out is not sent while no one is signed in; the next person asks when they sign in', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const x = `w-${n}`;
      signIn('user-a');
      const hook = renderHook(() => useNodePlaces([{ id: x, nodeType: 'recordGroup' }]));
      await waitFor(() => expect(asked(x)).toHaveLength(1));
      act(() => asked(x)[0].answer(500, {}));
      await waitFor(() => expect(hook.result.current.failing).toEqual([x]));
      // Signed out with the source still on screen: the retry due at 3 s is dropped.
      act(() => signOut());
      await act(() => vi.advanceTimersByTimeAsync(10_000));
      expect(asked(x)).toHaveLength(1);
      signIn('user-b');
      await waitFor(() => expect(asked(x)).toHaveLength(2));
      expect(asked(x)[1].token).toBe('Bearer t-user-b');
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('the node children request shared by callers', () => {
  it('is not shared across a session end: the next caller sends its own', async () => {
    const id = `s-${n}`;
    signIn('user-a');
    void KnowledgeHubApi.getNodeChildren('recordGroup', id, { limit: 1, include: 'breadcrumbs', quiet: true });
    void KnowledgeHubApi.getNodeChildren('recordGroup', id, { limit: 1, include: 'breadcrumbs', quiet: true });
    await waitFor(() => expect(asked(id)).toHaveLength(1));
    clearSessionCache();
    signIn('user-b');
    void KnowledgeHubApi.getNodeChildren('recordGroup', id, { limit: 1, include: 'breadcrumbs', quiet: true });
    await waitFor(() => expect(asked(id)).toHaveLength(2));
    expect(asked(id)[1].token).toBe('Bearer t-user-b');
  });
});
