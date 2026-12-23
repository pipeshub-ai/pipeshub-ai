import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import { en } from '@/lib/__tests__/test-i18n';

vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => true }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { WorkspaceRightPanel } from '../workspace-right-panel';

afterEach(() => cleanup());

describe('WorkspaceRightPanel stacked', () => {
  it('lets Escape close only the panel on top', () => {
    const under = vi.fn();
    const top = vi.fn();
    const panels = (second: boolean) => (
      <Theme>
        <WorkspaceRightPanel open onOpenChange={under} title="Under">
          <span>under</span>
        </WorkspaceRightPanel>
        <WorkspaceRightPanel open={second} onOpenChange={top} title="Top">
          <span>top</span>
        </WorkspaceRightPanel>
      </Theme>
    );
    const view = render(panels(false));
    view.rerender(panels(true));
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(top).toHaveBeenCalledWith(false);
    expect(under).not.toHaveBeenCalled();
  });
});

describe('WorkspaceRightPanel and the keyboard', () => {
  const panelWith = (open: boolean) => (
    <Theme>
      <button type="button">behind</button>
      <WorkspaceRightPanel open={open} onOpenChange={vi.fn()} title="Panel" hideFooter>
        <button type="button">inside</button>
      </WorkspaceRightPanel>
    </Theme>
  );
  const tab = (shiftKey = false) => fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Tab', shiftKey });

  it('keeps Tab in the panel, brings a focus behind it back in, and returns it on close', () => {
    const view = render(panelWith(false));
    const behind = screen.getByText('behind');
    behind.focus();
    view.rerender(panelWith(true));
    const close = screen.getByRole('button', { name: en.common.close });
    const inside = screen.getByText('inside');

    inside.focus();
    tab();
    expect(document.activeElement).toBe(close);
    tab(true);
    expect(document.activeElement).toBe(inside);
    behind.focus();
    tab();
    expect(document.activeElement).toBe(close);

    view.rerender(panelWith(false));
    expect(document.activeElement).toBe(behind);
  });

  it('leaves Tab alone in a dialog or menu opened over the panel', () => {
    render(panelWith(true));
    const over = document.createElement('div');
    over.setAttribute('role', 'alertdialog');
    over.innerHTML = '<button type="button">over</button>';
    document.body.appendChild(over);
    const button = over.querySelector('button')!;
    button.focus();
    tab();
    expect(document.activeElement).toBe(button);
    over.remove();
  });
});

describe('WorkspaceRightPanel on mobile', () => {
  it('covers the whole screen and labels its close button', () => {
    render(
      <Theme>
        <WorkspaceRightPanel open onOpenChange={vi.fn()} title="Panel">
          <span>body</span>
        </WorkspaceRightPanel>
      </Theme>,
    );
    const panel = screen.getByRole('dialog');
    expect(panel.style.inset).toMatch(/^0(px)?( 0(px)?){0,3}$/);
    expect(panel.style.width).toBe('100%');
    expect(screen.getByRole('button', { name: en.common.close })).toBeTruthy();
  });
});
