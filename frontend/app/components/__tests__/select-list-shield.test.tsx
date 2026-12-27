import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { useSelectListKeepsDialogOpen } from '../theme-provider';

function Page() {
  useSelectListKeepsDialogOpen();
  return (
    <>
      <select>
        {/* A real option takes focus only while the list is open; tabIndex lets jsdom focus it */}
        <option tabIndex={0}>One</option>
      </select>
      <button>Outside</button>
    </>
  );
}

describe('an open native select list', () => {
  const onKey = vi.fn();
  const onPress = vi.fn();
  afterEach(() => {
    cleanup();
    document.removeEventListener('keydown', onKey);
    document.removeEventListener('pointerdown', onPress);
    vi.clearAllMocks();
  });

  it('keeps Escape and outside presses from the dialog behind it, and nothing else', () => {
    document.addEventListener('keydown', onKey);
    document.addEventListener('pointerdown', onPress);
    render(<Page />);
    const option = screen.getByText('One');
    const outside = screen.getByText('Outside');

    option.focus();
    expect(document.activeElement).toBe(option);
    fireEvent.keyDown(option, { key: 'Escape' });
    fireEvent.pointerDown(outside);
    expect(onKey).not.toHaveBeenCalled();
    expect(onPress).not.toHaveBeenCalled();

    fireEvent.keyDown(option, { key: 'ArrowDown' });
    fireEvent.pointerDown(option);
    expect(onKey).toHaveBeenCalledTimes(1);
    expect(onPress).toHaveBeenCalledTimes(1);

    outside.focus();
    fireEvent.keyDown(outside, { key: 'Escape' });
    expect(onKey).toHaveBeenCalledTimes(2);
  });
});
