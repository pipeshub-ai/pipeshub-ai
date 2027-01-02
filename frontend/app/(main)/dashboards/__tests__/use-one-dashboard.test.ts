import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { clearSessionCache } from '@/lib/api/session-cache';
import { useOneDashboard } from '../use-one-dashboard';

const { open } = vi.hoisted(() => ({ open: vi.fn() }));
vi.mock('../api', () => ({ DashboardsApi: { open } }));

const own = (title: string) => ({ relation: 'owner', title });
/** The next question is answered when it is told to. */
const waiting = () => {
  let give!: (value: unknown) => void;
  open.mockReturnValueOnce(new Promise((resolve) => { give = resolve; }));
  return give;
};
afterEach(() => { cleanup(); open.mockReset(); });

describe('the dashboard a chat is about', () => {
  it('is not kept once the person signed out, nor is one that arrives after', async () => {
    open.mockResolvedValueOnce(own('Payroll'));
    const shown = renderHook(() => useOneDashboard('a'));
    await act(async () => {});
    expect(JSON.stringify(shown.result.current.one)).toContain('Payroll');
    await act(async () => clearSessionCache());
    expect(JSON.stringify(shown.result.current.one)).not.toContain('Payroll');

    const give = waiting();
    const late = renderHook(() => useOneDashboard('b'));
    await act(async () => clearSessionCache());
    await act(async () => give(own('Payroll')));
    expect(JSON.stringify(late.result.current.one)).not.toContain('Payroll');
  });

  it('is the one asked for last, whichever answer comes last', async () => {
    const [first, second] = [waiting(), waiting()];
    const shown = renderHook(({ id }) => useOneDashboard(id), { initialProps: { id: 'a' } });
    shown.rerender({ id: 'b' });
    await act(async () => second(own('B')));
    await act(async () => first(own('A')));
    expect(shown.result.current.one).toEqual({ phase: 'open', dashboard: own('B') });
  });
});
