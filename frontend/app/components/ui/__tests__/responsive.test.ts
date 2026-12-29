import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, it, expect } from 'vitest';
import { overlayWidth, touchTarget, PAGE_INSET } from '../responsive';

describe('responsive helpers', () => {
  it('overlayWidth caps at the viewport minus gutters', () => {
    expect(overlayWidth(600)).toBe('min(600px, calc(100vw - 32px))');
  });

  it('touchTarget is undefined when disabled and 44px when enabled', () => {
    expect(touchTarget(false)).toBeUndefined();
    expect(touchTarget(true)).toEqual({ minWidth: 44, minHeight: 44, boxSizing: 'border-box' });
  });

  it('every page takes one inset: the gutter, or what centres the content once the window is wider than it', () => {
    expect(PAGE_INSET).toBe('var(--page-inset)');
    const css = readFileSync(path.resolve(__dirname, '../../../design-system.css'), 'utf8');
    expect(css).toMatch(/--page-inset: max\(var\(--page-gutter\), calc\(\(100% - var\(--page-max\)\) \/ 2\)\);/);
  });
});
