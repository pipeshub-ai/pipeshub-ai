import React from 'react';
import { render } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { SWRConfig, type Cache } from 'swr';
import '@/lib/__tests__/test-i18n';

/** A fresh SWR cache for each render unless one is given, returned so that a test can look through what was kept. */
export function renderWithCache(ui: React.ReactElement, kept?: Map<string, unknown>) {
  const cache = kept ?? new Map<string, unknown>();
  // A kept cache is read again at once, not after the time SWR takes two reads for one.
  const again = kept ? { dedupingInterval: 0 } : {};
  const view = render(
    <SWRConfig value={{ provider: () => cache as unknown as Cache, ...again }}>
      <Theme>{ui}</Theme>
    </SWRConfig>,
  );
  return { ...view, cache };
}

/** A refusal as `processError` hands it to a caller. */
export const refused = (statusCode: number, reasonCode?: string, message = 'Refused') => ({
  statusCode,
  reasonCode,
  message,
});

export const source = (over: Record<string, unknown> = {}) => ({
  _key: 'src-1',
  name: 'CRM notes',
  type: 'Custom Source',
  scope: 'team',
  isActive: true,
  isConfigured: true,
  ...over,
});
