/**
 * The rail's footer mounted again (the next page's rail) shows the org from its first frame: no blank name.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const h = vi.hoisted(() => ({ getOrg: vi.fn(), getLogoUrl: vi.fn() }));

// The setup list has its own tests; here only the org button is under test.
vi.mock('@/app/(main)/components/setup-list/setup-list', () => ({ SetupList: () => null }));
vi.mock('@/app/(main)/components/getting-started/getting-started-card', () => ({ GettingStartedCard: () => null }));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({
    t: (key: string, vars?: { name?: string }) => (vars?.name ? `${key}:${vars.name}` : key),
    i18n: { language: 'en-US' },
  }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/user-avatar', async (importOriginal) => ({ ...(await importOriginal<object>()), UserAvatar: () => null }));
vi.mock('@/config', () => ({ WorkspaceMenu: ({ trigger }: { trigger: React.ReactNode }) => <>{trigger}</> }));
vi.mock('@/app/(main)/workspace/general/api', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  OrgApi: { getOrg: h.getOrg, getLogoUrl: h.getLogoUrl },
}));

const { ChatSidebarFooter } = await import('../footer');

const renderFooter = () =>
  render(
    <Theme>
      <ChatSidebarFooter />
    </Theme>,
  );
const label = () => screen.getByRole('button').textContent;

afterEach(() => cleanup());

describe('the rail footer keeps the org', () => {
  it('mounted again, it names the org from its first frame', async () => {
    let answer: (value: unknown) => void = () => {};
    h.getLogoUrl.mockResolvedValue(null);
    h.getOrg.mockReturnValueOnce(
      Promise.resolve({ _id: 'o1', registeredName: 'Acme Inc', shortName: 'Acme', domain: 'x', accountType: 'business' }),
    );
    const first = renderFooter();
    await waitFor(() => expect(label()).toBe('Acme workspaceMenu.triggerLabelNoName'));
    first.unmount();
    h.getOrg.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));

    renderFooter();

    expect(label()).toBe('Acme workspaceMenu.triggerLabelNoName');
    answer(null);
  });
});
