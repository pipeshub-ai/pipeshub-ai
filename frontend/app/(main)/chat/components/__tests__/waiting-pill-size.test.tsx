/**
 * The "N waiting for you · Go to first" pill above the message box is a small chip: Radix size 1, no fixed
 * 44 px height. It grows to a 44 px target only on touch screens (`touch-size`, a `pointer: coarse` rule).
 */
import React from 'react';
import { act } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { InteractionWaitingBar } from '../interaction-waiting-bar';
import { useChatStore } from '@/chat/store';

const initialChat = useChatStore.getState();
let report: ((visible: boolean, top: number) => void) | null = null;
class FakeObserver {
  constructor(private readonly cb: IntersectionObserverCallback) {
    report = (visible, top) =>
      this.cb([{ isIntersecting: visible, boundingClientRect: { top } } as IntersectionObserverEntry], this as unknown as IntersectionObserver);
  }
  observe() {}
  disconnect() {}
}

beforeEach(() => {
  useChatStore.setState(initialChat, true);
  vi.useFakeTimers();
  vi.stubGlobal('IntersectionObserver', FakeObserver);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.innerHTML = '';
});

describe('the waiting pill', () => {
  it('PILL-1: is a small chip, with a 44 px target only on touch screens', () => {
    const store = useChatStore.getState();
    const id = store.createSlot('conv-1');
    const questions = [{ id: 'q', question: 'Which topic?', options: [] }];
    store.updateSlot(id, {
      isInitialized: true,
      isOwner: true,
      isStreaming: true,
      pendingAskUserQuestion: { assistantMessageId: 'r', payload: { name: 'ask_user_question', questions }, answers: {}, status: 'pending' },
    });
    store.setActiveSlot(id);
    const card = document.createElement('div');
    card.setAttribute('data-interaction-active', 'true');
    document.body.appendChild(card);
    render(<Theme><InteractionWaitingBar /></Theme>);
    act(() => {
      vi.advanceTimersByTime(60);
    });
    act(() => report?.(false, -400));

    const pill = screen.getByTestId('interaction-pill');
    expect(pill.textContent).toContain('1 waiting for you · Go to first');
    expect(pill.classList.contains('rt-r-size-1')).toBe(true);
    expect(pill.classList.contains('touch-size')).toBe(true);
    expect(pill.style.minHeight).toBe('');
  });

  it('PILL-2: the touch-size rule applies only to coarse pointers', async () => {
    const { readFileSync } = await import('node:fs');
    const { resolve } = await import('node:path');
    const css = readFileSync(resolve(__dirname, '../../../../globals.css'), 'utf8');
    const rule = /@media \(pointer: coarse\) \{\s*\.touch-size \{([^}]*)\}/.exec(css);
    expect(rule?.[1]).toMatch(/min-height: 44px/);
  });
});
