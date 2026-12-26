import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';

vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/config', () => ({ PermissionLockIcon: () => null, KbSelectionActions: () => null }));

import { SelectionActionBar } from '../selection-action-bar';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const tray = (count: number, onDeselectAll = () => {}) => (
  <Theme>
    <SelectionActionBar selectedCount={count} onDeselectAll={onDeselectAll} onChat={() => {}} />
  </Theme>
);

describe('SelectionActionBar tray', () => {
  it('rolls the number on its own, up as the count grows and down as it shrinks', () => {
    const { container, rerender } = render(tray(2));
    const number = () => container.querySelector('.selection-tray-number > span')!;
    expect(number().textContent).toBe('2');
    rerender(tray(5));
    expect(number().getAttribute('data-roll')).toBe('up');
    rerender(tray(3));
    expect(number().getAttribute('data-roll')).toBe('down');
    expect(screen.getByText('3 selected')).toBeTruthy();
  });

  it('stays drawn, closing, with the last count until its exit has played', () => {
    vi.useFakeTimers();
    const { container, rerender } = render(tray(4));
    rerender(tray(0));
    const el = container.querySelector('.selection-tray')!;
    expect(el.getAttribute('data-state')).toBe('closed');
    expect(screen.getByText('4 selected')).toBeTruthy();
    act(() => vi.advanceTimersByTime(200));
    expect(container.querySelector('.selection-tray')).toBeNull();
  });

  it('clears on Escape, but not when Escape belongs to a field', () => {
    const onDeselectAll = vi.fn();
    render(
      <>
        <input aria-label="search" />
        {tray(2, onDeselectAll)}
      </>,
    );
    fireEvent.keyDown(screen.getByLabelText('search'), { key: 'Escape' });
    expect(onDeselectAll).not.toHaveBeenCalled();
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(onDeselectAll).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Clear selection' }));
    expect(onDeselectAll).toHaveBeenCalledTimes(2);
  });
});
