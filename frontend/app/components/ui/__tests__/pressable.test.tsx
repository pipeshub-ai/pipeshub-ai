// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { pressable } from '../pressable';

afterEach(cleanup);

describe('pressable', () => {
  it('presses with a click, Enter and Space, once per key press', () => {
    const onPress = vi.fn();
    render(<div {...pressable(onPress)}>Row</div>);
    const row = screen.getByRole('button', { name: 'Row' });
    expect(row.tabIndex).toBe(0);
    fireEvent.click(row);
    fireEvent.keyDown(row, { key: 'Enter' });
    fireEvent.keyDown(row, { key: ' ' });
    fireEvent.keyDown(row, { key: 'Enter', repeat: true });
    fireEvent.keyDown(row, { key: 'a' });
    expect(onPress).toHaveBeenCalledTimes(3);
  });

  it('ignores keys typed in something inside it, and everything while disabled', () => {
    const onPress = vi.fn();
    const { rerender } = render(<div {...pressable(onPress)}><input aria-label="inner" /></div>);
    fireEvent.keyDown(screen.getByLabelText('inner'), { key: 'Enter' });
    rerender(<div {...pressable(onPress, { disabled: true })}>Row</div>);
    fireEvent.click(screen.getByText('Row'));
    fireEvent.keyDown(screen.getByText('Row'), { key: 'Enter' });
    expect(onPress).not.toHaveBeenCalled();
  });
});
