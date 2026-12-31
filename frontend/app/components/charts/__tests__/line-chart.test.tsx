import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { LineChart } from '../line-chart';

const POINTS = ['Jun', 'Jul', 'Aug'].map((label, i) => ({ key: label, label, count: [0, 12, 2][i] }));

afterEach(cleanup);

describe('reading a line', () => {
  it('month by month with the arrow keys, and not after the focus left', () => {
    render(<Theme><LineChart points={POINTS} summary="Created" format={(n) => `${n} records`} /></Theme>);
    const plot = screen.getByRole('img', { name: 'Created' });
    expect(plot.tabIndex).toBe(0);
    fireEvent.focus(plot);
    expect(screen.getByTestId('chart-reading').textContent).toBe('2 recordsAug');
    fireEvent.keyDown(plot, { key: 'ArrowLeft' });
    expect(screen.getByTestId('chart-reading').textContent).toBe('12 recordsJul');
    fireEvent.keyDown(plot, { key: 'Home' });
    fireEvent.keyDown(plot, { key: 'ArrowLeft' });
    expect(screen.getByTestId('chart-reading').textContent).toBe('0 recordsJun');
    fireEvent.keyDown(plot, { key: 'End' });
    expect(screen.getByTestId('chart-reading').textContent).toBe('2 recordsAug');
    fireEvent.blur(plot);
    expect(screen.queryByTestId('chart-reading')).toBeNull();
  });

  it('says aloud what the arrow keys read, outside the picture, and nothing of the pointer or once the focus left', () => {
    const { container } = render(<Theme><LineChart points={POINTS} summary="Created" format={(n) => `${n} records`} /></Theme>);
    const plot = screen.getByRole('img', { name: 'Created' });
    const spoken = container.querySelector('[aria-live="polite"]')!;
    expect(plot.contains(spoken)).toBe(false);
    fireEvent.focus(plot);
    expect(spoken.textContent).toBe('');
    fireEvent.keyDown(plot, { key: 'ArrowLeft' });
    expect(spoken.textContent).toBe('Jul: 12 records');
    fireEvent.keyDown(plot, { key: 'Home' });
    expect(spoken.textContent).toBe('Jun: 0 records');
    // jsdom has no PointerEvent, so `fireEvent.pointerMove` would carry no position.
    fireEvent(plot, new MouseEvent('pointermove', { bubbles: true, clientX: 1 }));
    expect(screen.getByTestId('chart-reading')).toBeTruthy();
    expect(spoken.textContent).toBe('');
    fireEvent.keyDown(plot, { key: 'End' });
    expect(spoken.textContent).toBe('Aug: 2 records');
    fireEvent.blur(plot);
    expect(spoken.textContent).toBe('');
  });

  it('stays inside the plot when a refresh brings fewer months, and goes on from there', () => {
    const chart = (points: typeof POINTS) => <Theme><LineChart points={points} summary="Created" format={String} /></Theme>;
    const { rerender } = render(chart(POINTS));
    const plot = screen.getByRole('img');
    fireEvent.focus(plot);
    rerender(chart(POINTS.slice(0, 2)));
    const reading = screen.getByTestId('chart-reading');
    expect([reading.textContent, reading.style.left]).toEqual(['12Jul', '100%']);
    fireEvent.keyDown(plot, { key: 'ArrowLeft' });
    expect(screen.getByTestId('chart-reading').textContent).toBe('0Jun');
  });
});
