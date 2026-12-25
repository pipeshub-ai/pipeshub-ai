/** Cards that show together: each in a live region of its own, so none covers another or is read twice. */
import React from 'react';
import { act } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render } from '@testing-library/react';

const mobile = vi.hoisted(() => ({ is: false }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => mobile.is }));
vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));
vi.mock('../toast', () => ({
  TOAST_WIDTH: '360px',
  Toast: ({ toast }: { toast: { title: string } }) => <span>{toast.title}</span>,
}));

import { ToastContainer } from '../toast-container';
import { toast, useToastStore } from '@/lib/store/toast-store';

const action = { label: 'View', onClick: () => {} };
const regions = () => Array.from(document.querySelectorAll<HTMLElement>('[data-ph-toast-region]'));
const filled = () => regions().filter((r) => r.textContent);
const regionOf = (title: string) => filled().find((r) => r.textContent === title) as HTMLElement;

beforeEach(() => {
  mobile.is = false;
  useToastStore.getState().clearAll();
});
afterEach(() => {
  cleanup();
  useToastStore.getState().clearAll();
});

describe('cards that show together', () => {
  it('has each region, live and atomic, before any toast, and one alert role', () => {
    render(<ToastContainer />);
    expect(regions()).toHaveLength(5);
    expect(regions().every((r) => r.getAttribute('aria-live') && r.getAttribute('aria-atomic') === 'true')).toBe(true);
    expect(document.querySelectorAll('[role="alert"]')).toHaveLength(1);
  });

  it.each([false, true])('stacks them from their edge, oldest nearest (phone: %s), leaving the others as they were', (phone) => {
    mobile.is = phone;
    const edge = (r: HTMLElement) => (phone ? r.style.top : r.style.bottom);
    render(<ToastContainer />);
    act(() => {
      toast.error('Services unavailable', { duration: null, action });
    });
    const outage = regionOf('Services unavailable');
    const outageAt = edge(outage);
    act(() => {
      toast.success('Archived', { action });
    });
    const archivedNode = regionOf('Archived').firstChild;
    act(() => {
      toast.error('Refused');
    });
    expect(filled().map((r) => r.textContent).sort()).toEqual(['Archived', 'Refused', 'Services unavailable']);
    expect(edge(outage)).toBe(outageAt);
    expect(edge(regionOf('Archived'))).toContain('1 * var(--space-3)');
    expect(edge(regionOf('Refused'))).toContain('2 * var(--space-3)');
    // The same node in the same region: nothing for a screen reader to read again.
    expect(regionOf('Archived').firstChild).toBe(archivedNode);
    expect(regionOf('Refused').getAttribute('role')).toBe('alert');
  });

  it('moves the others down when the one under them closes', () => {
    render(<ToastContainer />);
    let standing = '';
    act(() => {
      standing = toast.error('Services unavailable', { duration: null, action });
      toast.error('Refused');
    });
    act(() => {
      toast.dismiss(standing);
    });
    expect(filled().map((r) => r.textContent)).toEqual(['Refused']);
    expect(regionOf('Refused').style.bottom).not.toContain('var(--space-3)');
  });
});
