/** The Settings tab says who can search a Notion team connector's pages. */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import deDE from '@/lib/i18n/locales/de-DE.json';

vi.mock('../../../api', () => ({ ConnectorsApi: {} }));

import { SettingsTab } from '../settings-tab';
import { installDomShims, renderInTheme, makeConfig, makeInstance, signInAs, signOut } from '../../../__tests__/fixtures';
import type { ConnectorConfig } from '../../../types';

const notion = makeInstance({ type: 'Notion', scope: 'team' });
const config = (accessMode: string) =>
  makeConfig({ config: { auth: {}, sync: { customValues: { accessMode } }, filters: {} } } as unknown as Partial<ConnectorConfig>);

beforeEach(() => {
  installDomShims();
  signInAs('admin');
});
afterEach(() => {
  cleanup();
  signOut();
});

describe('SettingsTab: who can see synced pages', () => {
  it.each([
    ['workspace', 'Notion workspace members in your organization'],
    ['per_user', 'Only people who connect their Notion account'],
  ])('%s', (mode, expected) => {
    renderInTheme(<SettingsTab instance={notion} config={config(mode)} />);

    expect(screen.getByText('Access')).toBeTruthy();
    expect(screen.getByText('Who can see synced pages')).toBeTruthy();
    expect(screen.getByText(expected)).toBeTruthy();
  });

  it('has no access section for a connector without the setting', () => {
    renderInTheme(<SettingsTab instance={makeInstance({ scope: 'team' })} config={makeConfig()} />);

    expect(screen.queryByText('Who can see synced pages')).toBeNull();
  });
});

describe('German access help', () => {
  it('says Konnektor, like the rest of the German interface', () => {
    const { help } = deDE.workspace.connectors.fields.notion.accessMode;
    expect(help).toContain('dieser Konnektor');
    expect(help).not.toContain('Connector');
  });
});
