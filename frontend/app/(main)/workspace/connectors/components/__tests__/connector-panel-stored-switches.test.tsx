/** The panel with its real API client calls: what it reads for a stored on/off indexing filter, and what a save sends. */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
vi.mock('@/lib/hooks/use-secret-reveal-available', () => ({
  REVEAL_PARAMS: { reveal: 'true' },
  useSecretRevealAvailable: () => false,
  useRevealScope: () => () => () => true,
}));
vi.mock('@/config', () => ({
  OAuthAppSelector: () => null,
  PermissionLockIcon: () => null,
  ConnectorConfigureExtras: () => null,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/ConnectorIcon', () => ({ ConnectorIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({
  LottieLoader: ({ label }: { label?: string }) => <div role="status">{label}</div>,
}));

import { ConnectorPanel } from '../connector-panel';
import { useConnectorsStore } from '../../store';
import { clearToasts, installDomShims, makeConfig, makeInstance, makeSchema, renderInTheme, signInAs } from '../../__tests__/fixtures';

const onOff = (name: string, displayName: string, defaultValue: boolean) => ({
  name, displayName, filterType: 'boolean', operators: ['is'], defaultOperator: 'is', defaultValue,
});

async function open(stored: Record<string, unknown>) {
  const schema = {
    ...makeSchema(),
    filters: {
      indexing: {
        schema: { fields: [onOff('enable_manual_sync', 'Manual indexing', false), onOff('pages', 'Index pages', true)] },
      },
    },
  };
  const config = makeConfig({
    config: { auth: {}, sync: {}, filters: { indexing: { values: stored } } } as never,
  });
  http.get.mockImplementation(async (url: string) =>
    url.endsWith('/schema') ? { data: { success: true, schema } } : { data: { success: true, config } });
  const instance = makeInstance();
  useConnectorsStore.getState().openPanel(instance, instance._key, 'team');
  renderInTheme(<ConnectorPanel />);
  await waitFor(() => expect(screen.queryByText('Loading configuration…')).toBeNull());
}

const pages = () => screen.findByRole('checkbox', { name: 'Index pages' });

/** Saves without touching a filter and answers the indexing rows the request carried. */
async function save(): Promise<Record<string, unknown>> {
  fireEvent.click(screen.getByRole('button', { name: 'Save configuration' }));
  const dialog = await screen.findByRole('alertdialog');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
  await waitFor(() => expect(http.put).toHaveBeenCalledTimes(1));
  const [url, body] = http.put.mock.calls[0];
  expect(url).toBe('/api/v1/connectors/conn-1/config/filters-sync');
  return body.filters.indexing.values;
}

beforeEach(() => {
  installDomShims();
  useConnectorsStore.getState().reset();
  clearToasts();
  signInAs('admin');
  for (const fn of Object.values(http)) fn.mockReset();
  http.put.mockResolvedValue({ data: {} });
});
afterEach(cleanup);

const OFF = { operator: 'is', type: 'boolean', value: false };

describe('ConnectorPanel: a stored on/off indexing filter', () => {
  it.each([
    ['no operator', { type: 'boolean', value: false }],
    ['an empty operator', { operator: '', type: 'boolean', value: false }],
    ['no type', { operator: 'is', value: false }],
    ['neither', { value: false }],
    ['both', OFF],
  ])('stored off with %s: shown off, and a save sends the complete row, still off', async (_what, row) => {
    await open({ pages: row });
    expect((await pages()).getAttribute('aria-checked')).toBe('false');
    expect((await save()).pages).toEqual(OFF);
  });

  it('keeps manual indexing on when it was stored without an operator', async () => {
    await open({ enable_manual_sync: { type: 'boolean', value: true } });
    expect((await save()).enable_manual_sync).toEqual({ operator: 'is', type: 'boolean', value: true });
  });

  it('a connector without the row starts from the default, as before', async () => {
    await open({});
    expect((await pages()).getAttribute('aria-checked')).toBe('true');
    expect((await save()).pages).toEqual({ operator: 'is', type: 'boolean', value: true });
  });
});
