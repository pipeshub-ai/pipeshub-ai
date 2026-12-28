/** Sequences of notices, as the reader sees and hears them: the real store, container and card, the clock stepped by hand. */
import React, { act } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, fireEvent } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));
import { ToastContainer } from '../toast-container';
import { toast, useToastStore } from '@/lib/store/toast-store';
const regions = () => Array.from(document.querySelectorAll<HTMLElement>('[data-ph-toast-region]'));
const seen = (t: string) => regions().filter((r) => r.textContent?.includes(t)).length;
const go = (ms: number) => act(() => { vi.advanceTimersByTime(ms); });
const store = () => useToastStore.getState();
const outage = () => toast.error('Outage', { duration: null, action: { label: 'Services', onClick: () => {} } });
/** Every time a text is put into a live region: what a screen reader is given to read. */
let heard: string[] = []; let watch: MutationObserver | null = null;
const listen = () => { heard = []; watch = new MutationObserver((ms) => ms.forEach((m) => m.addedNodes.forEach((n) => { const r = (m.target as Element).closest?.('[data-ph-toast-region]'); if (r && n.textContent) heard.push(n.textContent); }))); watch.observe(document.body, { childList: true, subtree: true }); };
const count = (t: string) => { (watch?.takeRecords() ?? []).forEach((m) => m.addedNodes.forEach((n) => n.textContent && heard.push(n.textContent))); return heard.filter((h) => h.includes(t)).length; };
beforeEach(() => { vi.useFakeTimers(); store().clearAll(); render(<ToastContainer />); listen(); });
afterEach(() => { watch?.disconnect(); cleanup(); store().clearAll(); vi.useRealTimers(); });
const again = () => ({ label: 'Try Again', onClick: vi.fn() });

describe('sequences of notices', () => {
  it('A1 two failed reindexes, each with Try Again: both can be seen', () => {
    act(() => { toast.error('First failed', { action: again() }); }); go(500); act(() => { toast.error('Second failed', { action: again() }); });
    expect([seen('First failed'), seen('Second failed')]).toEqual([1, 1]);
  });
  it('A2 the same, one after the other: the first is seen at some time after the second closes', () => {
    act(() => { toast.error('First failed', { action: again() }); }); go(100); act(() => { toast.error('Second failed', { action: again() }); });
    let ms = 0; for (let i = 0; i < 140; i++) { go(100); if (seen('First failed')) ms += 100; } expect(ms).toBeGreaterThan(3000);
  });
  it('B1 two plain errors at once: both can be read', () => { act(() => { toast.error('One failed'); toast.error('Two failed'); }); expect([seen('One failed'), seen('Two failed')]).toEqual([1, 1]); });
  it('B2 a plain error, then a success in the same moment: the error stays', () => { act(() => { toast.error('One failed'); }); go(50); act(() => { toast.success('Saved'); }); expect(seen('One failed')).toBe(1); });
  it('B3 a plain error, then progress of something else: the error stays', () => { act(() => { toast.error('One failed'); }); go(50); act(() => { toast.loading('Uploading'); }); expect(seen('One failed')).toBe(1); });
  it('B4 an error beside an Undo, then a second error: which are seen', () => { act(() => { toast.success('Archived', { action: { label: 'Undo', onClick: () => {} } }); toast.error('One failed'); }); go(50); act(() => { toast.error('Two failed'); }); expect([seen('Archived'), seen('One failed'), seen('Two failed')]).toEqual([1, 1, 1]); });
  it('C1 Undo works among an outage and 30 errors, which come up in turn, and the page stays free', () => {
    const undo = vi.fn(); act(() => { outage(); toast.success('Archived', { action: { label: 'Undo', onClick: undo } }); for (let i = 0; i < 30; i++) toast.error(`Failed ${i};`); });
    expect(regions().filter((r) => r.textContent).length).toBeLessThanOrEqual(4); expect(regions().every((r) => r.style.pointerEvents === 'none')).toBe(true);
    fireEvent.click(screen.getByText('Undo')); expect(undo).toHaveBeenCalledTimes(1); expect(seen('Outage')).toBe(1);
    const read = new Set<number>(); for (let i = 0; i < 200; i++) { for (let n = 0; n < 30; n++) if (seen(`Failed ${n};`)) read.add(n); go(500); }
    expect(read.size).toBe(30); expect(store().toasts.map((t) => t.title)).toEqual(['Outage']);
  });
  it('C2 each notice is given to a screen reader once', () => {
    act(() => { outage(); }); go(100); act(() => { toast.success('Archived', { action: { label: 'Undo', onClick: () => {} } }); }); go(100); act(() => { toast.info('Copied'); }); go(100); act(() => { toast.error('Refused'); }); go(100);
    for (let i = 0; i < 150; i++) go(100); expect(['Outage', 'Archived', 'Refused', 'Copied'].map(count)).toEqual([1, 1, 1, 1]);
  });
  it('C3 pointing at Undo keeps it there while errors come', () => {
    act(() => { toast.success('Archived', { action: { label: 'Undo', onClick: () => {} } }); }); fireEvent.mouseEnter(regions().find((r) => r.textContent?.includes('Archived'))!);
    act(() => { toast.error('One failed'); }); go(1000); act(() => { toast.error('Two failed'); }); go(20_000); expect(seen('Archived')).toBe(1);
  });
  it('D1 sign-out clears every kind, tells each once, and the next notice runs its clock', () => {
    const told: string[] = []; const on = (n: string) => (r: string) => { told.push(`${n}:${r}`); };
    act(() => { toast.error('Outage', { duration: null, action: again(), onClose: on('outage') }); toast.success('Archived', { action: again(), onClose: on('undo') }); toast.info('Later', { onClose: on('later') }); toast.error('Refused', { onClose: on('refused') }); store().hold('pointer', store().toasts[0]!.id); store().clearAll(); });
    expect(told.sort()).toEqual(['later:cleared', 'outage:cleared', 'refused:cleared', 'undo:cleared']); expect(regions().every((r) => !r.textContent)).toBe(true);
    act(() => { toast.info('Signed out'); }); expect(seen('Signed out')).toBe(1); go(4300); expect(store().toasts).toHaveLength(0);
  });
  it('E1 an upload under an outage: progress, an error of something else, then its own result', () => {
    act(() => { outage(); }); let id = ''; act(() => { id = toast.loading('Uploading'); }); expect(seen('Uploading')).toBe(1);
    act(() => { toast.error('Refused'); }); expect(seen('Refused')).toBe(1); act(() => { toast.update(id, { variant: 'success', title: 'Uploaded' }); }); expect(seen('Refused')).toBe(1); expect(seen('Uploaded')).toBe(1); go(8000); expect(store().toasts.map((t) => t.title)).toEqual(['Outage']);
  });
  it('E2 an upload that ends behind an Undo shows its result after it', () => {
    let id = ''; act(() => { toast.success('Archived', { action: again() }); id = toast.loading('Uploading'); }); act(() => { toast.update(id, { variant: 'success', title: 'Uploaded' }); }); expect(seen('Archived')).toBe(1); go(4400); expect(seen('Uploaded')).toBe(1); go(4400); expect(store().toasts).toHaveLength(0);
  });
  it('F1 generated: every error is on screen for its whole time and no button is lost', { timeout: 600_000 }, () => {
    const seed = Number(process.env.TOAST_SEED ?? 4242);
    const runs = Number(process.env.TOAST_RUNS ?? 40);
    let s = seed; const rnd = (n: number) => { s = (s * 1103515245 + 12345) % 2147483648; return Math.floor((s / 2147483648) * n); };
    const lost: string[] = [];
    for (let run = 0; run < runs; run++) {
      act(() => store().clearAll());
      /** Title to the time it is owed, and the time it has been on screen. */
      const due = new Map<string, { owed: number; on: number }>();
      const log: string[] = [];
      const step = () => {
        const text = regions().map((r) => r.textContent ?? '');
        for (const [title, t] of due) if (text.some((x) => x.includes(title))) t.on += 500;
        go(500);
      };
      for (let i = 0; i < 7; i++) {
        const k = rnd(6); const n = `N${run}-${i};`;
        act(() => {
          if (k === 0) { toast.error(n); due.set(n, { owed: 6000, on: 0 }); }
          else if (k === 1) { toast.error(n, { action: again() }); due.set(n, { owed: 6000, on: 0 }); }
          else if (k === 2) { toast.success(n, { action: again() }); due.set(n, { owed: 4000, on: 0 }); }
          else if (k === 3) toast.info(n);
          else if (k === 4) toast.loading(n, { duration: 3000 });
          else { const id = toast.loading(n); toast.update(id, { variant: 'error', title: `${n}failed` }); due.set(`${n}failed`, { owed: 6000, on: 0 }); }
        });
        log.push('eauilf'[k]!);
        for (let j = rnd(6); j > 0; j--) step();
      }
      for (let j = 0; j < 200 && store().toasts.length; j++) step();
      for (const [title, t] of due) if (t.on < t.owed) lost.push(`${log.join('')} ${title} ${t.on} of ${t.owed}ms`);
      if (store().toasts.length) lost.push(`left over ${log.join('')}`);
    }
    expect(lost, `TOAST_SEED=${seed} TOAST_RUNS=${runs}`).toEqual([]);
  });
});
