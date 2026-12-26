import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { Fold } from '../fold';

describe('Fold', () => {
  it('draws its content while open and removes it once closed where nothing animates', () => {
    const { rerender } = render(<Fold open={false}><span>inside</span></Fold>);
    expect(screen.queryByText('inside')).toBeNull();
    rerender(<Fold open><span>inside</span></Fold>);
    expect(screen.getByText('inside').closest('.fold')?.getAttribute('data-state')).toBe('open');
    rerender(<Fold open={false}><span>inside</span></Fold>);
    expect(screen.queryByText('inside')).toBeNull();
  });

  it('does not unfold on its first render when it starts open, and moves (clipped) once toggled', () => {
    const { rerender } = render(<Fold open><span>inside</span></Fold>);
    const fold = () => screen.getByText('inside').closest('.fold');
    expect(fold()?.hasAttribute('data-settled')).toBe(true);
    expect(fold()?.hasAttribute('data-moving')).toBe(false);
    rerender(<Fold open={false}><span>inside</span></Fold>);
    rerender(<Fold open><span>inside</span></Fold>);
    expect(fold()?.hasAttribute('data-settled')).toBe(false);
    expect(fold()?.hasAttribute('data-moving')).toBe(true);
  });

  it('hides closed content but keeps it mounted when asked to', () => {
    const { rerender } = render(<Fold open={false} keepMounted><span>inside</span></Fold>);
    const fold = () => screen.getByText('inside').closest<HTMLElement>('.fold');
    expect(fold()?.style.display).toBe('none');
    rerender(<Fold open keepMounted><span>inside</span></Fold>);
    expect(fold()?.style.display).toBe('');
    rerender(<Fold open={false} keepMounted><span>inside</span></Fold>);
    expect(fold()?.style.display).toBe('none');
  });
});
