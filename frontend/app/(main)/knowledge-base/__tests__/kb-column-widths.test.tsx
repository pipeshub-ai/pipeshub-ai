import { afterEach, describe, expect, it } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { ColumnResizeHandle, useKbColumnWidths, type KbColumn } from '../components/kb-column-widths';

// jsdom has no PointerEvent; without it the pointer events below carry no button or clientX
if (typeof window.PointerEvent === 'undefined') {
  (window as unknown as { PointerEvent: typeof MouseEvent }).PointerEvent = class extends MouseEvent {};
}

// jsdom lays nothing out, so widths on screen are given
const sized = (px: number) => (el: HTMLElement | null) => {
  if (el) el.getBoundingClientRect = () => ({ width: px }) as DOMRect;
};

function Harness({ column, onScreen, spare = 1000 }: { column: KbColumn | 'name'; onScreen?: number; spare?: number }) {
  const { style, startResize, reset } = useKbColumnWidths();
  const vars = style as Record<string, string>;
  return (
    <div role="row">
      {/* The blank room after the last column */}
      <div data-kb-fill ref={sized(spare)} />
      {/* The header cell the handle follows */}
      <div ref={onScreen ? sized(onScreen) : undefined} />
      <ColumnResizeHandle label="handle" onPointerDown={(e) => startResize(e, column)} onReset={() => reset([column])} />
      <output data-testid="w">{`${vars['--kb-col-size']} ${vars['--kb-col-created']} ${vars['--kb-col-updated']}`}</output>
      <output data-testid="name">{vars['--kb-col-name'] ?? 'fills'}</output>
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
    render(<Harness column="size" />);
    drag(30);
    // Size grows by the drag; Created keeps its width and File name gives up the room
    expect(screen.getByTestId('w').textContent).toBe('114px 112px 116px');
    expect(JSON.parse(window.localStorage.getItem('pipeshub.kb.columnWidths.v2')!)).toEqual({ size: 114 });

    cleanup();
    render(<Harness column="size" />);
    expect(screen.getByTestId('w').textContent).toBe('114px 112px 116px');
  });

  it('ignores widths saved under the old key, which held every column including the old defaults', () => {
    window.localStorage.setItem('pipeshub.kb.columnWidths', JSON.stringify({ size: 96, created: 147, updated: 146 }));
    render(<Harness column="size" />);
    expect(screen.getByTestId('w').textContent).toBe('84px 112px 116px');
  });

  it("keeps each column above its own minimum, and double-click restores the defaults", () => {
    render(<Harness column="updated" />);
    drag(-500);
    // Updated stops at its 114px minimum, wide enough for its header
    expect(screen.getByTestId('w').textContent).toBe('84px 112px 114px');
    fireEvent.doubleClick(screen.getByRole('separator', { name: 'handle', hidden: true }));
    expect(screen.getByTestId('w').textContent).toBe('84px 112px 116px');
  });

  it('starts the drag from the width on screen, not the saved one', () => {
    // A column the frame squeezed to 90px follows the pointer from 90px
    render(<Harness column="size" onScreen={90} />);
    drag(10);
    expect(screen.getByTestId('w').textContent).toBe('100px 112px 116px');
  });

  it('gives File name a width of its own when its edge is dragged, and back to filling on double-click', () => {
    render(<Harness column="name" onScreen={300} />);
    expect(screen.getByTestId('name').textContent).toBe('fills');
    drag(50);
    expect(screen.getByTestId('name').textContent).toBe('350px');
    drag(-400);
    // Never below its 160px floor
    expect(screen.getByTestId('name').textContent).toBe('160px');
    fireEvent.doubleClick(screen.getByRole('separator', { name: 'handle', hidden: true }));
    expect(screen.getByTestId('name').textContent).toBe('fills');
  });

  it('sizing another column fixes File name at its width on screen, so the spare room moves after the last column', () => {
    function RowHarness() {
      const { style, startResize } = useKbColumnWidths();
      const vars = style as Record<string, string | number>;
      return (
        <div role="row">
          <div ref={sized(420)} />
          <ColumnResizeHandle column="name" label="name edge" onPointerDown={(e) => startResize(e, 'name')} onReset={() => {}} />
          <div ref={sized(84)} />
          <ColumnResizeHandle column="size" label="handle" onPointerDown={(e) => startResize(e, 'size')} onReset={() => {}} />
          <div data-kb-fill ref={sized(50)} />
          <output data-testid="v">{`${vars['--kb-col-name']} ${vars['--kb-col-size']} ${vars['--kb-name-grow']} ${vars['--kb-fill-grow']}`}</output>
        </div>
      );
    }
    render(<RowHarness />);
    expect(screen.getByTestId('v').textContent).toBe('undefined 84px 1 0');
    drag(20);
    expect(screen.getByTestId('v').textContent).toBe('420px 104px 0 1');
  });

  it('never runs past the frame: a column grows into the blank room, then narrows the columns to its right, then stops', () => {
    function FullRow() {
      const { style, startResize } = useKbColumnWidths();
      const vars = style as Record<string, string>;
      return (
        <div role="row">
          <div ref={sized(84)} />
          <ColumnResizeHandle column="size" label="handle" onPointerDown={(e) => startResize(e, 'size')} onReset={() => {}} />
          <div ref={sized(112)} />
          <ColumnResizeHandle column="created" label="created edge" onPointerDown={(e) => startResize(e, 'created')} onReset={() => {}} />
          <div ref={sized(116)} />
          <ColumnResizeHandle column="updated" label="updated edge" onPointerDown={(e) => startResize(e, 'updated')} onReset={() => {}} />
          <div data-kb-fill ref={sized(10)} />
          <output data-testid="w">{`${vars['--kb-col-size']} ${vars['--kb-col-created']} ${vars['--kb-col-updated']}`}</output>
        </div>
      );
    }
    render(<FullRow />);
    // 10px of blank room, then Created gives 8px (down to 104) and Updated 2px (down to 114)
    drag(20);
    expect(screen.getByTestId('w').textContent).toBe('104px 104px 114px');
    cleanup();
    window.localStorage.clear();
    render(<FullRow />);
    // Past that there is no room left: Size stops at 84 + 10 + 8 + 2
    drag(200);
    expect(screen.getByTestId('w').textContent).toBe('104px 104px 114px');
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
