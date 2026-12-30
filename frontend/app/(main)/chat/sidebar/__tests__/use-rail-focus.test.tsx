/**
 * `useRailFocus`: keyboard focus through the rail's neutral state. A rail stand-in draws either the neutral state or a
 * list; the list's rows can arrive later than the list itself (as a rail's rows load after it mounts), through a
 * store only the rows read, so the rail itself does not draw again when they arrive.
 */
import React, { useSyncExternalStore } from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { act, cleanup, render } from '@testing-library/react';
import { useRailFocus } from '../use-rail-focus';

const rowsStore = (() => {
  let rows: string[] = [];
  const subs = new Set<() => void>();
  return {
    get: () => rows,
    set(next: string[]) {
      rows = next;
      subs.forEach((f) => f());
    },
    subscribe(f: () => void) {
      subs.add(f);
      return () => {
        subs.delete(f);
      };
    },
  };
})();

function Rows({ withControl }: { withControl: boolean }) {
  const rows = useSyncExternalStore(rowsStore.subscribe, rowsStore.get);
  return (
    <>
      {withControl ? <button type="button">Back</button> : null}
      {rows.map((id) => (
        <a key={id} href={`/chat/?projectId=p-1&conversationId=${id}`}>
          {id}
        </a>
      ))}
    </>
  );
}

function Rail({ view, conversationId, withControl = true }: { view: 'list' | 'neutral'; conversationId: string; withControl?: boolean }) {
  const { listRef, neutralRef } = useRailFocus(conversationId);
  return (
    <nav>
      <div ref={listRef} data-chat-rail-list="">
        {view === 'neutral' ? <div ref={neutralRef} tabIndex={-1} data-testid="neutral" /> : <Rows withControl={withControl} />}
      </div>
    </nav>
  );
}

/** The rows arrive in a draw of their own (the rail does not draw again); the list's observer runs after it. */
async function rowsArrive(ids: string[]) {
  await act(async () => {
    rowsStore.set(ids);
    await Promise.resolve();
  });
}

const row = (id: string) => document.querySelector<HTMLElement>(`a[href*="conversationId=${id}"]`);
const neutral = () => document.querySelector<HTMLElement>('[data-testid="neutral"]');

/** P's rail with c-1 and c-2, focus on c-2's row; then the click's open: the neutral state for c-2. */
function clickedIntoNeutral(withControl = true) {
  rowsStore.set(['c-1', 'c-2']);
  const view = render(<Rail view="list" conversationId="c-1" withControl={withControl} />);
  act(() => row('c-2')!.focus());
  view.rerender(<Rail view="neutral" conversationId="c-2" withControl={withControl} />);
  return view;
}

afterEach(() => {
  cleanup();
  rowsStore.set([]);
});

describe('useRailFocus', () => {
  it('a focused row taken away by the neutral state: the neutral state gets focus, then the chat’s row', () => {
    const view = clickedIntoNeutral();
    expect(document.activeElement).toBe(neutral());
    view.rerender(<Rail view="list" conversationId="c-2" />);
    expect(document.activeElement).toBe(row('c-2'));
  });

  it('the row drawn after its list: focus waits on the list’s first control, then goes to the row', async () => {
    const view = clickedIntoNeutral();
    rowsStore.set([]);
    view.rerender(<Rail view="list" conversationId="c-2" />);
    expect(document.activeElement?.textContent).toBe('Back');
    await rowsArrive(['c-1', 'c-2']);
    expect(document.activeElement).toBe(row('c-2'));
  });

  it('a list with nothing to focus: the list holds focus until the row is drawn', async () => {
    const view = clickedIntoNeutral(false);
    rowsStore.set([]);
    view.rerender(<Rail view="list" conversationId="c-2" withControl={false} />);
    expect(document.activeElement).toBe(document.querySelector('[data-chat-rail-list]'));
    await rowsArrive(['c-2']);
    expect(document.activeElement).toBe(row('c-2'));
  });

  it('focus the person moved elsewhere while the row was not drawn is left there', async () => {
    const outside = document.createElement('button');
    document.body.appendChild(outside);
    try {
      const view = clickedIntoNeutral();
      rowsStore.set([]);
      view.rerender(<Rail view="list" conversationId="c-2" />);
      act(() => outside.focus());
      await rowsArrive(['c-1', 'c-2']);
      expect(document.activeElement).toBe(outside);
    } finally {
      outside.remove();
    }
  });

  it('the address names another chat before the row is drawn: the earlier chat’s row is not given focus', async () => {
    const view = clickedIntoNeutral();
    rowsStore.set([]);
    view.rerender(<Rail view="list" conversationId="c-2" />);
    view.rerender(<Rail view="list" conversationId="c-3" />);
    await rowsArrive(['c-1', 'c-2']);
    expect(document.activeElement).not.toBe(row('c-2'));
  });

  it('focus that was not in the rail is not moved into the neutral state', () => {
    rowsStore.set(['c-1', 'c-2']);
    const view = render(<Rail view="list" conversationId="c-1" />);
    expect(document.activeElement).toBe(document.body);
    view.rerender(<Rail view="neutral" conversationId="c-2" />);
    expect(document.activeElement).toBe(document.body);
    view.rerender(<Rail view="list" conversationId="c-2" />);
    expect(document.activeElement).toBe(document.body);
  });

  it('a row taken away, reported as a blur (as some browsers do), still counts as focus in the rail', async () => {
    rowsStore.set(['c-1', 'c-2']);
    const view = render(<Rail view="list" conversationId="c-1" />);
    const focused = row('c-2')!;
    act(() => focused.focus());
    // The browser reports the row's removal as a blur while the row is still in the page, then takes it away; the
    // neutral state comes in a later draw.
    focused.dispatchEvent(new FocusEvent('focusout', { bubbles: true, relatedTarget: null }));
    act(() => rowsStore.set(['c-1']));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 10));
    });
    view.rerender(<Rail view="neutral" conversationId="c-2" />);
    expect(document.activeElement).toBe(neutral());
  });

  it('a click on the page’s background leaves the rail: a later neutral state takes no focus', async () => {
    rowsStore.set(['c-1', 'c-2']);
    const view = render(<Rail view="list" conversationId="c-1" />);
    const focused = row('c-2')!;
    act(() => focused.focus());
    act(() => focused.blur());
    await act(async () => {
      await new Promise((r) => setTimeout(r, 10));
    });
    act(() => rowsStore.set(['c-1']));
    view.rerender(<Rail view="neutral" conversationId="c-2" />);
    expect(document.activeElement).toBe(document.body);
  });
});
