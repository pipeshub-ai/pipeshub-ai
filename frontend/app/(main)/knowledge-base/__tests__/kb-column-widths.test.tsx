import { afterEach, describe, expect, it } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { ColumnResizeHandle, useKbColumnWidths, type KbColumn } from '../components/kb-column-widths';

// jsdom has no PointerEvent; without it the pointer events below carry no button or clientX
if (typeof window.PointerEvent === 'undefined') {
  (window as unknown as { PointerEvent: typeof MouseEvent }).PointerEvent = class extends MouseEvent {};
}

function Harness({ left, right }: { left: KbColumn | 'name'; right: KbColumn | null }) {
  const { style, startResize, reset } = useKbColumnWidths();
  const vars = style as Record<string, string>;
  return (
    <div>
      <ColumnResizeHandle
        label="handle"
        onPointerDown={(e) => startResize(e, left, right)}
        onReset={() => reset([...(left === 'name' ? [] : [left]), ...(right ? [right] : [])])}
      />
      <output data-testid="w">{`${vars['--kb-col-size']} ${vars['--kb-col-created']} ${vars['--kb-col-updated']}`}</output>
    </div>
  );
}

const drag = (dx: number) => {
  const handle = screen.getByRole('separator', { name: 'handle', hidden: true });
  fireEvent.pointerDown(handle, { button: 0, clientX: 100 });
  act(() => {
    window.dispatchEvent(new PointerEvent('pointermove', { clientX: 100 + dx }));
    window.dispatchEvent(new PointerEvent('pointerup'));
  });
};

describe('records table column widths', () => {
  afterEach(() => {
    cleanup();
    window.localStorage.clear();
  });

  it('resizes the column left of the boundary, leaves its neighbour, and saves it', () => {
    render(<Harness left="size" right="created" />);
    drag(30);
    // Size grows by the drag; Created keeps its width and File name gives up the room
    expect(screen.getByTestId('w').textContent).toBe('110px 112px 112px');
    expect(JSON.parse(window.localStorage.getItem('pipeshub.kb.columnWidths.v2')!)).toEqual({ size: 110 });

    cleanup();
    render(<Harness left="size" right="created" />);
    expect(screen.getByTestId('w').textContent).toBe('110px 112px 112px');
  });

  it('ignores widths saved under the old key, which held every column including the old defaults', () => {
    window.localStorage.setItem('pipeshub.kb.columnWidths', JSON.stringify({ size: 96, created: 147, updated: 146 }));
    render(<Harness left="size" right="created" />);
    expect(screen.getByTestId('w').textContent).toBe('80px 112px 112px');
  });

  it("keeps each column above its own minimum, and double-click restores the defaults", () => {
    render(<Harness left="updated" right={null} />);
    drag(-500);
    // Updated stops at its 104px minimum, wide enough for "29 Oct 2026"
    expect(screen.getByTestId('w').textContent).toBe('80px 112px 104px');
    fireEvent.doubleClick(screen.getByRole('separator', { name: 'handle', hidden: true }));
    expect(screen.getByTestId('w').textContent).toBe('80px 112px 112px');
  });

  it('gives Author its own width, between Source and Size', () => {
    function AuthorHarness() {
      const { style } = useKbColumnWidths();
      return <output data-testid="a">{(style as Record<string, string>)['--kb-col-author']}</output>;
    }
    render(<AuthorHarness />);
    expect(screen.getByTestId('a').textContent).toBe('136px');
  });
});
