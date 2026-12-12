import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui', () => ({ ConnectorIcon: () => null }));
vi.mock('@/lib/branding', () => ({ useBrand: () => ({ docsHref: () => 'https://docs.example' }) }));

import { ActionTypeDetailsLayout } from '../components/action-type-details-layout';

const layout = (storedSettingsError: 'unreadable' | 'conflict' | null) =>
  render(
    <Theme>
      <ActionTypeDetailsLayout
        scope="team"
        registryRow={null}
        instances={[]}
        isLoading={false}
        onBack={() => undefined}
        onAddInstance={() => undefined}
        onAuthenticateInstance={() => undefined}
        onConfigureInstance={() => undefined}
        storedSettingsError={storedSettingsError}
      />
    </Theme>
  );

afterEach(cleanup);

describe('action type details: stored instances that cannot be read', () => {
  it('shows the banner instead of "no instances", and nothing can be added over them', () => {
    layout('unreadable');
    expect(screen.getByTestId('stored-settings-banner').textContent).toContain("settings are saved but can't be read");
    expect(screen.queryByText('No instances for this action yet.')).toBeNull();
    expect(screen.getByRole('button', { name: /Add instance/ }).hasAttribute('disabled')).toBe(true);
  });

  it('keeps the ordinary empty state when the list is simply empty', () => {
    layout(null);
    expect(screen.queryByTestId('stored-settings-banner')).toBeNull();
    expect(screen.getByText('No instances for this action yet.')).toBeTruthy();
    expect(screen.getByRole('button', { name: /Add instance/ }).hasAttribute('disabled')).toBe(false);
  });
});
