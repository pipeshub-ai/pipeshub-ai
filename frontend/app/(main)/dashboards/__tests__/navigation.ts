import { useSyncExternalStore } from 'react';
import { vi } from 'vitest';

const listeners = new Set<() => void>();
/** The address of the page; a test sets it and the page follows. */
export const address = { params: new URLSearchParams() };
export function go(query: string) {
  address.params = new URLSearchParams(query);
  window.history.replaceState(null, '', query ? `/dashboards/?${query}` : '/dashboards/');
  listeners.forEach((l) => l());
}
export const router = { push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() };

export const navigation = {
  useRouter: () => router,
  usePathname: () => '/dashboards/',
  useSearchParams: () =>
    useSyncExternalStore(
      (l) => {
        listeners.add(l);
        return () => listeners.delete(l);
      },
      () => address.params,
    ),
};
