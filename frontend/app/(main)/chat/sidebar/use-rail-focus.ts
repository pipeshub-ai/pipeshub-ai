'use client';

import { useEffect, useLayoutEffect, useState } from 'react';

/** Marks the rail's list, whatever it shows (the main lists, a project's or an agent's chats, or the neutral state). */
const RAIL_LIST_ATTR = 'data-chat-rail-list';

const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])';

const focusLost = () => !document.activeElement || document.activeElement === document.body;

/** The link of `conversationId`'s row in the rail's list. */
function rowOf(list: HTMLElement, conversationId: string): HTMLElement | null {
  for (const link of list.querySelectorAll<HTMLAnchorElement>('a[href]')) {
    const href = link.getAttribute('href') ?? '';
    const query = href.indexOf('?');
    if (query >= 0 && new URLSearchParams(href.slice(query + 1)).get('conversationId') === conversationId) return link;
  }
  return null;
}

/** One rail's focus keeping (see `useRailFocus`). Its two ref callbacks keep their identity for the rail's life. */
class RailFocus {
  /** The chat the address names. */
  conversationId: string | null = null;
  /** Whether the last element to get focus was in the rail's list (taking that element away does not change it). */
  private focusInRail = false;
  private list: HTMLElement | null = null;
  private neutral: HTMLElement | null = null;
  /** The chat whose row gets focus once it is drawn, while focus waits for it. */
  private restore: string | null = null;
  /** Where focus waits for that row. */
  private waitingOn: HTMLElement | null = null;
  private watcher: MutationObserver | null = null;

  stop = () => {
    this.restore = null;
    this.waitingOn = null;
    this.watcher?.disconnect();
    this.watcher = null;
  };

  /** The address now names another chat: a row still owed focus is no longer the one on screen. */
  conversationChanged(conversationId: string | null) {
    if (this.restore && this.restore !== conversationId) this.stop();
    this.conversationId = conversationId;
  }

  onFocusIn = (e: FocusEvent) => {
    const target = e.target instanceof Element ? e.target : null;
    this.focusInRail = Boolean(target?.closest(`[${RAIL_LIST_ATTR}]`));
    if (this.restore && target !== this.waitingOn && target !== this.neutral) this.stop();
  };

  /** A blur to nothing (a click on the page's background) leaves the rail; a focused row taken away does not. */
  onFocusOut = (e: FocusEvent) => {
    const target = e.target instanceof Element ? e.target : null;
    if (e.relatedTarget || !target) return;
    window.setTimeout(() => {
      if (target.isConnected && focusLost()) this.focusInRail = false;
    }, 0);
  };

  tryRestore = () => {
    const id = this.restore;
    const list = this.list;
    if (!id || !list || this.neutral) return;
    // The person moved focus on: theirs to keep.
    if (!focusLost() && document.activeElement !== this.waitingOn) {
      this.stop();
      return;
    }
    const row = rowOf(list, id);
    if (row) {
      this.stop();
      row.focus();
      return;
    }
    if (focusLost()) {
      const first = list.querySelector<HTMLElement>(FOCUSABLE);
      const target = first ?? list;
      if (!first) list.tabIndex = -1;
      this.waitingOn = target;
      target.focus({ preventScroll: true });
    }
    if (!this.watcher && typeof MutationObserver !== 'undefined') {
      this.watcher = new MutationObserver(this.tryRestore);
      this.watcher.observe(list, { childList: true, subtree: true });
    }
  };

  listRef = (el: HTMLElement | null) => {
    if (this.list !== el) {
      this.watcher?.disconnect();
      this.watcher = null;
    }
    this.list = el;
    if (el) this.tryRestore();
  };

  /**
   * The rail's list swapped for another (a kept project rail giving way to the main lists on a refusal): focus taken
   * away with the old one goes to the open chat's row in the new one, or its first control, as after the neutral state.
   */
  contentSwapped() {
    if (!this.focusInRail || !focusLost() || this.neutral) return;
    this.restore = this.conversationId;
    this.waitingOn = null;
    this.tryRestore();
  }

  neutralRef = (el: HTMLElement | null) => {
    if (el) {
      this.neutral = el;
      if (this.focusInRail && focusLost()) el.focus({ preventScroll: true });
      return;
    }
    // Detached while still in the page: whether it holds focus decides whether its successor gets it.
    const was = this.neutral;
    this.neutral = null;
    if (was && document.activeElement === was) {
      this.restore = this.conversationId;
      this.waitingOn = was;
    }
  };
}

/**
 * Keyboard focus through the rail's neutral state. Following a row's link (Enter, or a click) can swap the rail for
 * the neutral state while the open asks where the chat is, which takes the focused row away; the browser would then
 * leave focus on the page's body, and the next Tab would start again at the top of the rail. Instead:
 * - focus lost from the rail as the neutral state appears goes to the neutral state itself;
 * - when the neutral state gives way, focus goes to the open chat's row in the list that replaces it, as soon as that
 *   row is drawn, and meanwhile to the list's first control (or the list);
 * - focus the person has moved elsewhere since, and focus that was never in the rail, are left where they are.
 *
 * `listRef` goes on an element around the rail's list, `neutralRef` on the neutral state's own element, which must be
 * focusable (`tabIndex={-1}`). `contentKey` names what the list shows; when it changes, focus lost with the old list
 * goes to the new one's open chat row, as above.
 */
export function useRailFocus(conversationId: string | null, contentKey?: string): {
  listRef: (el: HTMLElement | null) => void;
  neutralRef: (el: HTMLElement | null) => void;
} {
  const [focus] = useState(() => new RailFocus());

  useLayoutEffect(() => {
    focus.conversationChanged(conversationId);
  }, [focus, conversationId]);

  useEffect(() => {
    document.addEventListener('focusin', focus.onFocusIn);
    document.addEventListener('focusout', focus.onFocusOut);
    return () => {
      document.removeEventListener('focusin', focus.onFocusIn);
      document.removeEventListener('focusout', focus.onFocusOut);
      focus.stop();
    };
  }, [focus]);

  useLayoutEffect(() => {
    focus.contentSwapped();
  }, [focus, contentKey]);

  // Every draw of the rail: the neutral state may have given way to the list that holds the row.
  useLayoutEffect(() => {
    focus.tryRestore();
  });

  return { listRef: focus.listRef, neutralRef: focus.neutralRef };
}
