/** Choosing the workspace option for a Notion connector warns at the field, before anything is saved. */
import React from 'react';
import { Theme } from '@radix-ui/themes';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { CustomSyncFieldsSection } from '../custom-sync-fields-section';
import { installDomShims, renderInTheme } from '../../../__tests__/fixtures';
import type { SyncCustomField } from '../../../types';

const FIELD: SyncCustomField = {
  name: 'accessMode',
  displayName: 'Who can see synced pages',
  fieldType: 'SELECT',
  options: ['per_user', 'workspace'],
  defaultValue: 'per_user',
};

const section = (mode: string | undefined, connectorType = 'Notion') => (
  <CustomSyncFieldsSection
    fields={[FIELD]}
    values={mode ? { accessMode: mode } : {}}
    errors={{}}
    onChange={() => {}}
    connectorConfig={null}
    connectorType={connectorType}
  />
);

const scrollIntoView = vi.fn();
beforeEach(() => {
  installDomShims();
  Element.prototype.scrollIntoView = scrollIntoView;
  scrollIntoView.mockReset();
});
afterEach(() => cleanup());

describe('Notion access choice in the settings form', () => {
  it('warns in red as soon as the workspace option is chosen, brings it into view, and drops it for the safe one', () => {
    const view = renderInTheme(section('per_user'));
    expect(screen.queryByRole('alert')).toBeNull();

    view.rerender(<Theme>{section('workspace')}</Theme>);
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toBe(
      "Everyone whose email matches a member of this Notion workspace will be able to search every page this connector syncs, including pages they can't open in Notion. To avoid this, choose Only people who connect their Notion account."
    );
    expect(alert.getAttribute('data-accent-color')).toBe('red');
    expect(scrollIntoView).toHaveBeenCalledWith({ block: 'nearest' });

    view.rerender(<Theme>{section('per_user')}</Theme>);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('does not warn for a new connector on the default', () => {
    renderInTheme(section(undefined));
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('leaves other connectors alone', () => {
    renderInTheme(section('workspace', 'Jira'));
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
