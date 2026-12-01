/**
 * The rail footer's button is named by its content, never by an aria-label: axe's label-content-name-mismatch compares an aria-label with the drawn
 * text (the avatar's initials and the org name run together), so a label could not satisfy it. By content, the name is the org's name followed by
 * the words that say what the button is, and the avatar's repeated initials are not in it.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const h = vi.hoisted(() => ({ getOrg: vi.fn(), getLogoUrl: vi.fn() }));

vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({
    t: (key: string, vars?: { name?: string }) => (key === 'workspaceMenu.triggerLabel' ? `${vars?.name ?? ''} workspace and account menu` : 'Workspace and account menu'),
    i18n: { language: 'en-US' },
  }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
// The real avatar draws the initials of the name as text when there is no logo.
vi.mock('@/app/components/ui/user-avatar', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/app/components/ui/user-avatar')>();
  return { ...real, UserAvatar: ({ fullName }: { fullName?: string }) => <span>{real.getInitials({ fullName })}</span> };
});
vi.mock('@/config', () => ({ WorkspaceMenu: ({ trigger }: { trigger: React.ReactNode }) => <>{trigger}</> }));
vi.mock('@/app/(main)/workspace/general/api', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  OrgApi: { getOrg: h.getOrg, getLogoUrl: h.getLogoUrl },
}));

const { ChatSidebarFooter } = await import('../footer');

afterEach(() => cleanup());

describe('the rail footer button', () => {
  it('is named by its content: the org name and what the button is, not the avatar initials', async () => {
    h.getLogoUrl.mockResolvedValue(null);
    h.getOrg.mockResolvedValue({ _id: 'o1', registeredName: 'E2E Inc', shortName: 'E2E', domain: 'x', accountType: 'business' });
    render(
      <Theme>
        <ChatSidebarFooter />
      </Theme>,
    );
    const button = await screen.findByRole('button', { name: 'E2E workspace and account menu' });
    expect(button.hasAttribute('aria-label'), 'an aria-label is what axe compares with the drawn text').toBe(false);
  });
});
