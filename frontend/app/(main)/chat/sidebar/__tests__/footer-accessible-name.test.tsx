/**
 * The rail footer's button is named by its aria-label, and every word a person sees on it is part of that name
 * (WCAG 2.5.3, axe `label-content-name-mismatch`): the avatar's initials and the org's name lead the name.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const h = vi.hoisted(() => ({ getOrg: vi.fn(), getLogoUrl: vi.fn() }));

vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({
    t: (key: string, vars?: { name?: string }) => (vars?.name ? `${vars.name} workspace and account menu` : key),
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

/** The text drawn on the element (aria-hidden or not), as axe's label-content-name-mismatch reads it. */
function visibleText(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) return node.textContent ?? '';
  if (!(node instanceof HTMLElement)) return '';
  return Array.from(node.childNodes).map(visibleText).join(' ');
}

afterEach(() => cleanup());

describe('the rail footer button', () => {
  it('has every visible word in its accessible name', async () => {
    h.getLogoUrl.mockResolvedValue(null);
    h.getOrg.mockResolvedValue({ _id: 'o1', registeredName: 'E2E Inc', shortName: 'E2E', domain: 'x', accountType: 'business' });
    render(
      <Theme>
        <ChatSidebarFooter />
      </Theme>,
    );
    const button = await screen.findByRole('button');
    await waitFor(() => expect(button.getAttribute('aria-label')).toContain('E2E'));
    // axe compares the whole visible string, not its words one by one.
    const name = (button.getAttribute('aria-label') ?? '').toLowerCase().replace(/\s+/g, ' ');
    const shown = visibleText(button).toLowerCase().replace(/\s+/g, ' ').trim();
    expect(shown.length).toBeGreaterThan(0);
    expect(name, `"${shown}" is on the button but not in its name`).toContain(shown);
  });
});
