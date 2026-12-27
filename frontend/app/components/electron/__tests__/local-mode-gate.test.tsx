/** A first start can take minutes, longer than the session check asks for. */
import { act, cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { afterEach, expect, it, vi } from 'vitest';
import '@/lib/i18n';

const restoreSession = vi.hoisted(() => vi.fn(async () => {}));
vi.mock('@/lib/store/auth-store', async (original) => ({
  ...(await original<typeof import('@/lib/store/auth-store')>()),
  restoreSession,
}));

type State = { mode: 'local'; localAvailable: boolean; keepRunningInTray: boolean; local: { state: string; url?: string } };
const state = (local: State['local']): State => ({ mode: 'local', localAvailable: true, keepRunningInTray: false, local });
let changed: (next: State) => void = () => {};
(window as unknown as { electronAPI?: unknown }).electronAPI = {
  isElectron: true,
  desktop: {
    getState: async () => state({ state: 'starting' }),
    onStateChanged: (listener: (next: State) => void) => {
      changed = listener;
      return () => {};
    },
  },
};

// After electronAPI is set, and outside the test: loading the app can take longer than one test may.
const { ServerUrlGuard } = await import('../server-url-setup');
const { useAuthStore } = await import('@/config');

afterEach(cleanup);

it('asks for the session again once the local server is up, when the check had stopped', async () => {
  render(<Theme><ServerUrlGuard><p>signed-in app</p></ServerUrlGuard></Theme>);
  await act(async () => {});
  expect(screen.queryByText('signed-in app')).toBeNull();
  useAuthStore.setState({ sessionCheck: 'stopped' });
  expect(restoreSession).not.toHaveBeenCalled();
  await act(async () => changed(state({ state: 'running', url: 'http://127.0.0.1:41000' })));
  expect(screen.getByText('signed-in app')).toBeTruthy();
  expect(restoreSession).toHaveBeenCalledTimes(1);
});
