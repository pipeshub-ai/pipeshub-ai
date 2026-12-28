import React from 'react';
import { render } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { SWRConfig, type Cache } from 'swr';
import '@/lib/__tests__/test-i18n';

/** A fresh SWR cache for each render, returned so that a test can look through what was kept. */
export function renderWithCache(ui: React.ReactElement) {
  const cache = new Map<string, unknown>();
  const view = render(
    <SWRConfig value={{ provider: () => cache as unknown as Cache }}>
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
