import { describe, expect, it } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { LineChart } from '../line-chart';

const POINTS = ['Jun', 'Jul', 'Aug'].map((label, i) => ({ key: label, label, count: [0, 12, 2][i] }));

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
});
