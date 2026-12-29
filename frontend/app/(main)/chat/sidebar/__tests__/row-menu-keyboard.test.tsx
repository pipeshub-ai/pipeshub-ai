/**
 * A chat row's menu shows on hover and also when keyboard focus is inside the row, so Rename,
 * Archive and Delete can be reached without a mouse; on a touch screen it is always there.
 */
import React, { useState } from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { SidebarItem } from '../sidebar-item';
import { ChatItemMenu } from '../chat-item-menu';

function ChatRow({ onArchive }: { onArchive: () => void }) {
  const [hovered, setHovered] = useState(false);
  return (
    <>
      <SidebarItem
        label="Q3 plan"
        href="/chat/?conversationId=c1"
        onHoverChange={setHovered}
        rightSlot={
          <ChatItemMenu title="Q3 plan" isParentHovered={hovered} onRename={() => {}} onArchive={onArchive} onDelete={() => {}} />
        }
      />
      <button type="button">Elsewhere</button>
    </>
  );
}

const menuButton = () => screen.queryByRole('button', { name: 'Actions for Q3 plan' });
/** The trigger keeps its place in the row and fades; shown means fully opaque. */
const isShown = () => menuButton()?.style.opacity === '1';

const pointerMatchMedia = window.matchMedia;

// A mouse and a hover; the touch case below swaps in its own.
beforeEach(() => {
  window.matchMedia = vi.fn((query: string) => ({
    matches: query === '(hover: hover) and (pointer: fine)',
    media: query,
    addEventListener() {},
    removeEventListener() {},
  })) as unknown as typeof window.matchMedia;
});

afterEach(() => {
  cleanup();
  window.matchMedia = pointerMatchMedia;
});

describe('a chat row menu from the keyboard', () => {
  it('shows when focus enters the row, and opens and acts from the keyboard', async () => {
    installBrowserShims();
    const onArchive = vi.fn();
    renderInTheme(<ChatRow onArchive={onArchive} />);
    expect(isShown()).toBe(false);

    act(() => screen.getByRole('link', { name: 'Q3 plan' }).focus());
    const trigger = menuButton();
    expect(isShown()).toBe(true);

    act(() => trigger!.focus());
    fireEvent.keyDown(trigger!, { key: 'Enter' });
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Archive' }));

    expect(onArchive).toHaveBeenCalledTimes(1);
  });

  it('hides again once focus leaves the row (after focus has landed)', async () => {
    renderInTheme(<ChatRow onArchive={() => {}} />);

    act(() => screen.getByRole('link', { name: 'Q3 plan' }).focus());
    expect(isShown()).toBe(true);
    act(() => screen.getByRole('button', { name: 'Elsewhere' }).focus());
    // The row does not redraw while focus is between controls.
    expect(isShown()).toBe(true);

    await waitFor(() => expect(isShown()).toBe(false));
  });

  it('still shows on hover and hides when the pointer leaves', () => {
    renderInTheme(<ChatRow onArchive={() => {}} />);
    const row = screen.getByRole('link', { name: 'Q3 plan' }).parentElement!;

    fireEvent.mouseEnter(row);
    expect(isShown()).toBe(true);
    fireEvent.mouseLeave(row);

    expect(isShown()).toBe(false);
  });

  it('on a screen with no hover (touch) it is always there, so a tap can reach it', async () => {
    const matchMedia = window.matchMedia;
    window.matchMedia = vi.fn((query: string) => ({ matches: query === '(hover: none)', media: query, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia;
    try {
      const onArchive = vi.fn();
      renderInTheme(<ChatRow onArchive={onArchive} />);
      const trigger = menuButton();
      expect(isShown()).toBe(true);
      // design-system.css grows every kit button's tap area to 44 px on a coarse pointer.
      expect(trigger!.classList.contains('rt-BaseButton')).toBe(true);
      fireEvent.keyDown(trigger!, { key: 'Enter' });
      fireEvent.click(await screen.findByRole('menuitem', { name: 'Archive' }));
      expect(onArchive).toHaveBeenCalledTimes(1);
    } finally {
      window.matchMedia = matchMedia;
    }
  });
});
