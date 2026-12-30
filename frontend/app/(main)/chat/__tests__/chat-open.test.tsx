import { StrictMode, Suspense, useInsertionEffect } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, renderHook } from '@testing-library/react';

// A Next-like address: readers render again when it changes.
const nav = vi.hoisted(() => {
  let pathname = '/chat/';
  let params = new URLSearchParams();
  const subs = new Set<() => void>();
  return {
    get pathname() {
      return pathname;
    },
    get params() {
      return params;
    },
    /** The address only a render that is never committed sees (Next renders the next page while the last one shows). */
    seeQuietly(href: string) {
      const url = new URL(href, 'http://app.invalid');
      pathname = url.pathname;
      params = url.searchParams;
    },
    /** Next draws a navigation the person made: it pushes the address. */
    go(href: string) {
      const url = new URL(href, 'http://app.invalid');
      pathname = url.pathname;
      params = url.searchParams;
      window.history.pushState(null, '', href);
      subs.forEach((f) => f());
    },
    /** Next draws a `router.replace` (the page's own rewrite): it replaces the entry with the address. */
    draw(href: string) {
      const url = new URL(href, 'http://app.invalid');
      pathname = url.pathname;
      params = url.searchParams;
      window.history.replaceState(null, '', href);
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
    usePathname: () => useSyncExternalStore(nav.subscribe, () => nav.pathname),
    useSearchParams: () => useSyncExternalStore(nav.subscribe, () => nav.params),
  };
});

import {
  addressOf,
  continueOpenAsChat,
  currentOpen,
  expectAddress,
  openAgainIfShown,
  subscribeChatOpen,
  useChatOpen,
  useOpenEndsOnLeave,
  useRewritesDropped,
} from '../chat-open';
import { clearSessionCache } from '@/lib/api/session-cache';

afterEach(() => cleanup());

function reader() {
  return renderHook(() => useChatOpen());
}
async function go(view: ReturnType<typeof reader>, href: string) {
  act(() => nav.go(href));
  await act(async () => {});
  return view.result.current;
}
/** Next draws the page's rewrite to `href` (a replace). */
async function draw(view: ReturnType<typeof reader>, href: string) {
  act(() => nav.draw(href));
  await act(async () => {});
  return view.result.current;
}
/** The page rewrites the address itself: it registers the rewrite, then writes it (`replaceAddress`). */
function rewrite(href: string) {
  expectAddress(href);
  act(() => window.history.replaceState(null, '', href));
}
/** The chat page: it reads the open and ends it when it leaves. */
function Page() {
  useChatOpen();
  useOpenEndsOnLeave();
  return null;
}

describe('addressOf', () => {
  it.each([
    ['/chat/', '', 'new'],
    ['/chat/', 'projectId=p-1', 'home:p-1'],
    ['/chat/', 'agentId=a-1', 'agent:a-1'],
    ['/chat/', 'projectId=p-1&conversationId=c-1', 'chat:c-1'],
    ['/chat/', 'agentId=a-1&conversationId=c-1', 'chat:c-1'],
    ['/artifacts/', 'conversationId=c-1', 'route:/artifacts'],
  ])('%s?%s is %s', (path, search, target) => {
    expect(addressOf(path, new URLSearchParams(search)).target).toBe(target);
  });

  it('only the params that name what is open key the address', () => {
    const a = addressOf('/chat/', new URLSearchParams('conversationId=c-1'));
    expect(addressOf('/chat', new URLSearchParams('conversationId=c-1&orgId=o-1&job=j')).address).toBe(a.address);
    expect(addressOf('/chat/', new URLSearchParams('conversationId=c-1&messageId=m-1')).address).not.toBe(a.address);
    expect(addressOf('/chat/', new URLSearchParams('projectId=p-1&conversationId=c-1')).address).not.toBe(a.address);
  });
});

describe('an open is what the address names, from one navigation to the next', () => {
  it('another chat, a home, the new-chat view, an agent and another page each start a new open', async () => {
    const view = reader();
    let last = (await go(view, '/chat/?conversationId=c-1')).seq;
    for (const href of ['/chat/?conversationId=c-2', '/chat/?projectId=p-1', '/chat/', '/chat/?agentId=a-1', '/artifacts/', '/chat/?conversationId=c-2']) {
      const open = await go(view, href);
      expect(open.seq, href).toBeGreaterThan(last);
      expect(open.from).toBe(last);
      last = open.seq;
    }
  });

  it('a parameter that names nothing (the org, a panel) keeps the open', async () => {
    const view = reader();
    const first = await go(view, '/chat/?conversationId=c-1');
    expect((await go(view, '/chat/?conversationId=c-1&orgId=o-1')).seq).toBe(first.seq);
  });

  it('a rewrite the page made itself keeps the open; the same change made by a link does not', async () => {
    const view = reader();
    const first = await go(view, '/chat/?conversationId=c-1');
    expectAddress('/chat/?projectId=p-1&conversationId=c-1');
    expect((await draw(view, '/chat/?projectId=p-1&conversationId=c-1')).seq).toBe(first.seq);
    const other = await go(view, '/chat/?projectId=p-9&conversationId=c-1');
    expect(other.seq).toBeGreaterThan(first.seq);
  });

  it('a rewrite registered by an earlier open does not keep a later one', async () => {
    const view = reader();
    await go(view, '/chat/?conversationId=c-1');
    expectAddress('/chat/?projectId=p-1&conversationId=c-1');
    const second = await go(view, '/chat/?conversationId=c-2');
    const back = await go(view, '/chat/?projectId=p-1&conversationId=c-1');
    expect(back.seq).toBeGreaterThan(second.seq);
  });
});

describe('a rewrite keeps the open only until it is drawn', () => {
  // A stale project dropped (bare), then the chat's own project added: two rewrites of one open.
  it('once drawn, a link back to an address the page rewrote to earlier is a new open', async () => {
    const view = reader();
    const first = await go(view, '/chat/?projectId=p-9&conversationId=c-1');
    expectAddress('/chat/?conversationId=c-1');
    expect((await draw(view, '/chat/?conversationId=c-1')).seq).toBe(first.seq);
    expectAddress('/chat/?projectId=p-1&conversationId=c-1');
    expect((await draw(view, '/chat/?projectId=p-1&conversationId=c-1')).seq).toBe(first.seq);
    const link = await go(view, '/chat/?conversationId=c-1');
    expect(link.seq).toBeGreaterThan(first.seq);
    expect(link.from).toBe(first.seq);
  });

  it('two rewrites asked before either is drawn: the first drawn keeps the later one, the later one drops the first', async () => {
    const view = reader();
    const first = await go(view, '/chat/?projectId=p-9&conversationId=c-1');
    expectAddress('/chat/?conversationId=c-1');
    expectAddress('/chat/?projectId=p-1&conversationId=c-1');
    expect((await draw(view, '/chat/?conversationId=c-1')).seq).toBe(first.seq);
    expect((await draw(view, '/chat/?projectId=p-1&conversationId=c-1')).seq).toBe(first.seq);
    expect((await go(view, '/chat/?conversationId=c-1')).seq).toBeGreaterThan(first.seq);
  });

  it('only the last rewrite drawn: the earlier one asked is dropped with it', async () => {
    const view = reader();
    const first = await go(view, '/chat/?projectId=p-9&conversationId=c-1');
    expectAddress('/chat/?conversationId=c-1');
    expectAddress('/chat/?projectId=p-1&conversationId=c-1');
    expect((await draw(view, '/chat/?projectId=p-1&conversationId=c-1')).seq).toBe(first.seq);
    expect((await go(view, '/chat/?conversationId=c-1')).seq).toBeGreaterThan(first.seq);
  });

  it('a rewrite to the address already drawn is not kept', async () => {
    const view = reader();
    const first = await go(view, '/chat/?projectId=p-1&conversationId=c-1');
    expectAddress('/chat/?projectId=p-1&conversationId=c-1&orgId=o-1');
    expectAddress('/chat/?conversationId=c-1');
    expectAddress('/chat/?projectId=p-1&conversationId=c-1');
    expect((await draw(view, '/chat/?conversationId=c-1')).seq).toBe(first.seq);
    expect((await go(view, '/chat/?projectId=p-1&conversationId=c-1')).seq).toBeGreaterThan(first.seq);
  });

  it('Back or Forward to another address drops the rewrites still out: Next drawing it is a new open', async () => {
    const view = reader();
    const first = await go(view, '/chat/?conversationId=c-1');
    expectAddress('/chat/?projectId=p-1&conversationId=c-1');
    act(() => {
      window.history.replaceState(null, '', '/chat/?projectId=p-1&conversationId=c-1');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    const back = await go(view, '/chat/?projectId=p-1&conversationId=c-1');
    expect(back.seq).toBeGreaterThan(first.seq);
  });

  it('a link to the address on screen (the chat’s own row in a list) is no navigation: the same open', async () => {
    const view = reader();
    const first = await go(view, '/chat/?conversationId=c-1');
    act(() => window.history.pushState(null, '', '/chat/?conversationId=c-1'));
    expect((await go(view, '/chat/?conversationId=c-1')).seq).toBe(first.seq);
  });
});

describe('a rewrite goes on with the open only for the one navigation that draws it', () => {
  const BARE = '/chat/?conversationId=c-1';
  const IN_P = '/chat/?projectId=p-1&conversationId=c-1';

  it('a second click on the chat’s own row while the rewrite is out (Next pushes the address it shows) drops it: a link to its address later is a new open', async () => {
    const view = reader();
    const first = await go(view, BARE);
    rewrite(IN_P);
    expect((await go(view, BARE)).seq).toBe(first.seq);
    const link = await go(view, IN_P);
    expect(link.seq).toBeGreaterThan(first.seq);
    expect(link.from).toBe(first.seq);
  });

  it('the same click in the same task as the rewrite, before Next draws either', async () => {
    const view = reader();
    const first = await go(view, BARE);
    act(() => {
      expectAddress(IN_P);
      window.history.replaceState(null, '', IN_P);
      nav.go(BARE);
    });
    await act(async () => {});
    expect(view.result.current.seq).toBe(first.seq);
    expect((await go(view, IN_P)).seq).toBeGreaterThan(first.seq);
  });

  it('the same when Next writes that click as a replace of the address it shows (an org param dropped)', async () => {
    const view = reader();
    const first = await go(view, BARE);
    rewrite(IN_P);
    expect((await draw(view, `${BARE}&orgId=o-1`)).seq).toBe(first.seq);
    expect((await go(view, IN_P)).seq).toBeGreaterThan(first.seq);
  });

  it('a push of the address the rewrite goes to is the person’s link, not the rewrite: a new open', async () => {
    const view = reader();
    const first = await go(view, BARE);
    rewrite(IN_P);
    expect((await go(view, IN_P)).seq).toBeGreaterThan(first.seq);
  });

  it('Next’s own writes while drawing the rewrite keep it, and so does a param that names nothing', async () => {
    const view = reader();
    const first = await go(view, BARE);
    rewrite(IN_P);
    act(() => window.history.replaceState(null, '', `${IN_P}&panel=jobs`));
    expect((await draw(view, `${IN_P}&panel=jobs`)).seq).toBe(first.seq);
    rewrite(BARE);
    act(() => window.history.replaceState(null, '', BARE));
    expect((await draw(view, BARE)).seq).toBe(first.seq);
  });

  it('a replace of the address drawn while the rewrite is out (Next writing it again for another update) drops it: its draw is a new open, which asks again', async () => {
    const view = reader();
    const first = await go(view, BARE);
    rewrite(IN_P);
    act(() => window.history.replaceState(null, '', BARE));
    expect((await draw(view, IN_P)).seq).toBeGreaterThan(first.seq);
  });

  it('a rewrite dropped is counted once, after the write, so the page makes it again; writes with none out count nothing', async () => {
    const view = reader();
    const dropped = renderHook(() => useRewritesDropped());
    await go(view, BARE);
    const before = dropped.result.current;
    act(() => window.history.pushState(null, '', BARE));
    await act(async () => {});
    expect(dropped.result.current).toBe(before);
    rewrite(IN_P);
    expect(dropped.result.current).toBe(before);
    act(() => window.history.pushState(null, '', BARE));
    await act(async () => {});
    expect(dropped.result.current).toBe(before + 1);
    act(() => window.history.pushState(null, '', BARE));
    await act(async () => {});
    expect(dropped.result.current).toBe(before + 1);
  });
});

describe('a chat started on a project’s home goes on with that home’s open', () => {
  // The page gives the chat its address with `replaceState`, which Next then draws.
  it('on the home of the project it was started in: the same open', async () => {
    const view = reader();
    const home = await go(view, '/chat/?projectId=p-1');
    continueOpenAsChat('c-new', 'p-1');
    expect((await draw(view, '/chat/?projectId=p-1&conversationId=c-new')).seq).toBe(home.seq);
  });

  // A push is a navigation the person made: only the page's own write goes on with the home's open.
  it('the person pushes the new chat’s address (its rail row, a pasted link) before Next draws the page’s write: a new open', async () => {
    const view = reader();
    const home = await go(view, '/chat/?projectId=p-1');
    continueOpenAsChat('c-new', 'p-1');
    act(() => window.history.replaceState(null, '', '/chat/?projectId=p-1&conversationId=c-new'));
    const pushed = await go(view, '/chat/?projectId=p-1&conversationId=c-new');
    expect(pushed.seq).toBeGreaterThan(home.seq);
    expect(pushed.from).toBe(home.seq);
  });

  it('a push to the home drawn (its own link) while the page’s write is out, then a link naming the project and the new chat: a new open', async () => {
    const view = reader();
    const home = await go(view, '/chat/?projectId=p-1');
    continueOpenAsChat('c-new', 'p-1');
    act(() => window.history.replaceState(null, '', '/chat/?projectId=p-1&conversationId=c-new'));
    expect((await go(view, '/chat/?projectId=p-1')).seq).toBe(home.seq);
    expect((await go(view, '/chat/?projectId=p-1&conversationId=c-new')).seq).toBeGreaterThan(home.seq);
  });

  // Only a new chat on that project's home goes on.
  it.each([
    ['started in another project', 'p-9'],
    ['started in no project', null],
  ])('%s: a new open', async (_l, startedIn) => {
    const view = reader();
    const home = await go(view, '/chat/?projectId=p-1');
    continueOpenAsChat('c-new', startedIn);
    expect((await go(view, '/chat/?projectId=p-1&conversationId=c-new')).seq).toBeGreaterThan(home.seq);
  });

  it('a link to the new chat naming another project: a new open', async () => {
    const view = reader();
    const home = await go(view, '/chat/?projectId=p-1');
    continueOpenAsChat('c-new', 'p-1');
    expect((await go(view, '/chat/?projectId=p-9&conversationId=c-new')).seq).toBeGreaterThan(home.seq);
  });

  it('from the new-chat view (no home): a new open', async () => {
    const view = reader();
    const blank = await go(view, '/chat/');
    continueOpenAsChat('c-new', 'p-1');
    expect((await go(view, '/chat/?projectId=p-1&conversationId=c-new')).seq).toBeGreaterThan(blank.seq);
  });

  it('started in an earlier open of the home: a new open', async () => {
    const view = reader();
    await go(view, '/chat/?projectId=p-1');
    continueOpenAsChat('c-new', 'p-1');
    await go(view, '/chat/?conversationId=c-2');
    const again = await go(view, '/chat/?projectId=p-1');
    expect((await go(view, '/chat/?projectId=p-1&conversationId=c-new')).seq).toBeGreaterThan(again.seq);
  });

  // Leaving the chat page ends the home's open, so the chat's id arriving later is a new open.
  it('the page was left before the address named the chat: a new open', async () => {
    act(() => nav.go('/chat/?projectId=p-1'));
    const page = render(<Page />);
    const view = reader();
    const home = view.result.current;
    continueOpenAsChat('c-new', 'p-1');
    page.unmount();
    expect((await go(view, '/chat/?projectId=p-1&conversationId=c-new')).seq).toBeGreaterThan(home.seq);
  });
});

describe('only a committed reader starts an open', () => {
  /** Reads the open, then waits for good: React throws the render away and commits nothing of it. */
  function NeverCommits(): null {
    useChatOpen();
    throw new Promise(() => {});
  }

  it('a render of another address that is never committed changes nothing, and nothing loops', async () => {
    const view = reader();
    const first = await go(view, '/chat/?projectId=p-1');
    const rendered = vi.fn();
    function Counted() {
      rendered();
      return <>{useChatOpen().seq}</>;
    }
    render(<Counted />);
    act(() => nav.seeQuietly('/chat/?projectId=p-1&conversationId=c-1'));
    render(
      <Suspense fallback={null}>
        <NeverCommits />
      </Suspense>,
    );
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(currentOpen().seq).toBe(first.seq);
    expect(rendered.mock.calls.length).toBeLessThan(5);
  });
});

describe('the same address opened again is a new open', () => {
  it('leaving the page and coming back to the same address', async () => {
    act(() => nav.go('/chat/?conversationId=c-1'));
    const page = render(<Page />);
    const view = reader();
    const first = view.result.current;
    page.unmount();
    view.rerender();
    expect(view.result.current.seq).toBeGreaterThan(first.seq);
  });

  it('a page mounting twice (StrictMode) keeps one open', async () => {
    act(() => nav.go('/chat/?conversationId=c-3'));
    const view = reader();
    const first = view.result.current;
    // StrictMode runs the effects twice: the second mount clears what the first cleanup marked.
    render(
      <StrictMode>
        <Page />
      </StrictMode>,
    );
    view.rerender();
    expect(view.result.current.seq).toBe(first.seq);
  });

  it('a notice for the chat on screen (openAgainIfShown), not one for another chat', async () => {
    const view = reader();
    const first = await go(view, '/chat/?conversationId=c-1&messageId=m-1');
    act(() => openAgainIfShown('/chat/?conversationId=c-2&messageId=m-1'));
    expect(view.result.current.seq).toBe(first.seq);
    act(() => openAgainIfShown('/chat/?conversationId=c-1&messageId=m-1&orgId=o-1'));
    view.rerender();
    expect(view.result.current.seq).toBeGreaterThan(first.seq);
  });

  it('Back or Forward to an entry with the same address', async () => {
    const view = reader();
    const first = await go(view, '/chat/?conversationId=c-1');
    act(() => {
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    view.rerender();
    expect(view.result.current.seq).toBeGreaterThan(first.seq);
  });

  it('Back to another address waits for Next to draw it (no open from the event alone)', async () => {
    const view = reader();
    const first = await go(view, '/chat/?conversationId=c-1');
    act(() => {
      window.history.replaceState(null, '', '/chat/?conversationId=c-2');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    view.rerender();
    expect(view.result.current.seq).toBe(first.seq);
    expect((await go(view, '/chat/?conversationId=c-2')).seq).toBeGreaterThan(first.seq);
  });

  it('a session end', async () => {
    const view = reader();
    const first = await go(view, '/chat/?conversationId=c-1');
    act(() => clearSessionCache());
    view.rerender();
    expect(view.result.current.seq).toBeGreaterThan(first.seq);
  });
});

// Last: it loads a second copy of the module.
describe('the history watch', () => {
  const BARE = '/chat/?conversationId=c-1';
  const IN_P = '/chat/?projectId=p-1&conversationId=c-1';

  // Next writes history from an insertion effect, where an update must not be scheduled.
  it('tells its readers after the write, never inside it: no update scheduled from Next’s insertion effect', async () => {
    const view = reader();
    await go(view, BARE);
    rewrite(IN_P);
    const told = vi.fn();
    const unsubscribe = subscribeChatOpen(told);
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {});
    let toldInside: number | null = null;
    function NextHistoryUpdater() {
      useInsertionEffect(() => {
        window.history.pushState(null, '', BARE);
        toldInside = told.mock.calls.length;
      });
      return null;
    }
    render(<NextHistoryUpdater />);
    await act(async () => {});
    const warned = errors.mock.calls.some((c) => String(c[0]).includes('useInsertionEffect must not schedule updates'));
    errors.mockRestore();
    unsubscribe();
    expect(toldInside).toBe(0);
    expect(told).toHaveBeenCalled();
    expect(warned).toBe(false);
  });

  it('a replace of the address drawn that drops the rewrite out counts it, so the page makes it again', async () => {
    const view = reader();
    const dropped = renderHook(() => useRewritesDropped());
    await go(view, BARE);
    const before = dropped.result.current;
    rewrite(IN_P);
    act(() => window.history.replaceState(null, '', BARE));
    await act(async () => {});
    expect(dropped.result.current).toBe(before + 1);
  });

  // Next draws that entry as a new open, which makes its own rewrite: none is made again into another chat's address.
  it('Back or Forward to another address drops the rewrites out without counting a drop', async () => {
    const view = reader();
    const dropped = renderHook(() => useRewritesDropped());
    await go(view, '/chat/?conversationId=c-2');
    await go(view, BARE);
    const before = dropped.result.current;
    rewrite(IN_P);
    act(() => {
      window.history.replaceState(null, '', '/chat/?conversationId=c-2');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    await act(async () => {});
    expect(dropped.result.current).toBe(before);
    expect((currentOpen() as unknown as { writes: string[] }).writes).toEqual([]);
  });

  it('wraps the history once per window; a module loaded again only swaps the handler', async () => {
    const slot = (window as unknown as { __chatOpenHistoryWatch?: { handler: unknown } }).__chatOpenHistoryWatch;
    expect(slot).toBeDefined();
    const { pushState, replaceState } = window.history;
    const handler = slot!.handler;
    vi.resetModules();
    await import('../chat-open');
    expect(window.history.pushState).toBe(pushState);
    expect(window.history.replaceState).toBe(replaceState);
    expect(slot!.handler).not.toBe(handler);
    slot!.handler = handler;
  });
});
