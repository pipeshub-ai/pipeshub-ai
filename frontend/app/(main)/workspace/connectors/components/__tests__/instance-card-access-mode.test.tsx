/**
 * The instance card says who can search a Notion team connector's pages, and says nothing when that is not known.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

vi.mock('../../api', () => ({ ConnectorsApi: {} }));
vi.mock('@/config', () => ({ PermissionLockIcon: () => null, useUserPermission: () => true }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/ConnectorIcon', () => ({ ConnectorIcon: () => null }));
vi.mock('@/lib/hooks/use-user-directory-entry', () => ({ useUserDirectoryEntry: () => null }));

import { InstanceCard } from '../instance-card';
import { shownAccessMode } from '../../utils/user-access-mode';
import { installDomShims, makeConfig, makeInstance, renderInTheme } from '../../__tests__/fixtures';
import type { ConnectorConfig } from '../../types';

const EVERYONE = 'Notion workspace members in your organization';
const CONNECTED_ONLY = 'Only people who connect their Notion account';
const notion = makeInstance({ type: 'Notion', scope: 'team' });
const withSync = (sync: Record<string, unknown>) =>
  makeConfig({ config: { auth: {}, sync, filters: {} } } as unknown as Partial<ConnectorConfig>);

beforeEach(() => installDomShims());
afterEach(() => cleanup());

describe('InstanceCard: who can see synced pages', () => {
  it.each([
    ['nothing saved', {}, EVERYONE],
    ['workspace', { customValues: { accessMode: 'workspace' } }, EVERYONE],
    ['per user in customValues', { customValues: { accessMode: 'per_user' } }, CONNECTED_ONLY],
    ['per user in values', { values: { accessMode: 'per_user' } }, CONNECTED_ONLY],
    ['per user, flat', { accessMode: 'per_user' }, CONNECTED_ONLY],
    // Read in the connectors service's order: flat first.
    ['flat and customValues disagree', { accessMode: 'workspace', customValues: { accessMode: 'per_user' } }, EVERYONE],
    ['an empty value', { accessMode: '' }, EVERYONE],
    ['a value the service does not know', { accessMode: 'team' }, EVERYONE],
  ])('%s', (_name, sync, expected) => {
    renderInTheme(<InstanceCard instance={notion} config={withSync(sync)} />);

    expect(screen.getByText('Who can see synced pages')).toBeTruthy();
    expect(screen.getByText(expected)).toBeTruthy();
    expect(screen.queryByText(expected === EVERYONE ? CONNECTED_ONLY : EVERYONE)).toBeNull();
  });

  it('shows the workspace option as a warning, and the other one as plain text', () => {
    renderInTheme(<InstanceCard instance={notion} config={withSync({})} />);
    expect(screen.getByText(EVERYONE).closest('[data-accent-color="red"]')).toBeTruthy();
    cleanup();

    renderInTheme(<InstanceCard instance={notion} config={withSync({ accessMode: 'per_user' })} />);
    expect(screen.getByText(CONNECTED_ONLY).closest('[data-accent-color="red"]')).toBeNull();
  });

  it('shows no row until the config is loaded', () => {
    renderInTheme(<InstanceCard instance={notion} />);

    expect(screen.queryByText('Who can see synced pages')).toBeNull();
  });

  it.each([
    { type: 'Notion', scope: 'personal' as const },
    { type: 'Notion Personal', scope: 'personal' as const },
    { type: 'Jira', scope: 'team' as const },
  ])('has no access mode for $type ($scope)', (overrides) => {
    expect(shownAccessMode(makeInstance(overrides), withSync({}))).toBeNull();
  });
});
