import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, screen, cleanup, fireEvent } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { useChatStore } from '../../../store';
import { CardAccessUncheckedLine } from '../card-access-unchecked-line';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('CardAccessUncheckedLine', () => {
  it('says choices are hidden while access cannot be checked, and nothing about which', () => {
    render(<CardAccessUncheckedLine slotId="s-1" />);
    const line = screen.getByTestId('card-access-unchecked');
    expect(line.textContent).toContain("Some choices are hidden because access can't be checked right now");
  });

  it('trying again reads the chat again', () => {
    const updateSlot = vi.fn();
    vi.spyOn(useChatStore, 'getState').mockReturnValue({ updateSlot } as never);
    render(<CardAccessUncheckedLine slotId="s-1" />);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(updateSlot).toHaveBeenCalledWith('s-1', { isInitialized: false });
  });
});
