import React from 'react';
import { describe, it, expect, beforeEach } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';
import {
  PaletteResizeHandle,
  usePaletteWidth,
  PALETTE_DEFAULT_WIDTH,
  PALETTE_MAX_WIDTH,
  PALETTE_MIN_WIDTH,
} from '../components/palette-resize-handle';

function Palette() {
  const [width, setWidth] = usePaletteWidth();
  return (
    <div style={{ width }}>
      <PaletteResizeHandle width={width} onResize={setWidth} onDraggingChange={() => {}} />
    </div>
  );
}

const edge = () => screen.getByRole('separator');

describe('resizing the palette', () => {
  beforeEach(() => window.localStorage.clear());

  it('widens and narrows with the arrow keys, within its limits, and keeps the width for next time', () => {
    const { unmount } = render(<Palette />);
    expect(edge().getAttribute('aria-valuenow')).toBe(String(PALETTE_DEFAULT_WIDTH));
    fireEvent.keyDown(edge(), { key: 'ArrowRight' });
    expect(edge().getAttribute('aria-valuenow')).toBe(String(PALETTE_DEFAULT_WIDTH + 16));
    fireEvent.keyDown(edge(), { key: 'End' });
    fireEvent.keyDown(edge(), { key: 'ArrowRight' });
    expect(edge().getAttribute('aria-valuenow')).toBe(String(PALETTE_MAX_WIDTH));
    fireEvent.keyDown(edge(), { key: 'Home' });
    fireEvent.keyDown(edge(), { key: 'ArrowLeft' });
    expect(edge().getAttribute('aria-valuenow')).toBe(String(PALETTE_MIN_WIDTH));
    unmount();

    render(<Palette />);
    expect(edge().getAttribute('aria-valuenow')).toBe(String(PALETTE_MIN_WIDTH));
  });

  it('follows the pointer while its edge is dragged, and resets on double-click', () => {
    render(<Palette />);
    act(() => {
      fireEvent.pointerDown(edge(), { clientX: PALETTE_DEFAULT_WIDTH });
      // jsdom has no PointerEvent: a MouseEvent of the same type carries clientX.
      document.dispatchEvent(new MouseEvent('pointermove', { clientX: 400 }));
      document.dispatchEvent(new MouseEvent('pointerup'));
    });
    expect(edge().getAttribute('aria-valuenow')).toBe('400');
    fireEvent.doubleClick(edge());
    expect(edge().getAttribute('aria-valuenow')).toBe(String(PALETTE_DEFAULT_WIDTH));
  });
});
