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

// The real strings of the locale under test, interpolated the way i18next does ({{name}}); an unknown key reads as itself.
const locale = vi.hoisted(() => ({ strings: {} as Record<string, string> }));
// The setup list has its own tests; here only the org button is under test.
vi.mock('@/app/(main)/components/setup-list/setup-list', () => ({ SetupList: () => null }));
vi.mock('@/app/(main)/components/getting-started/getting-started-card', () => ({ GettingStartedCard: () => null }));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({
    t: (key: string, vars?: Record<string, string>) =>
      (locale.strings[key] ?? key).replace(/\{\{(\w+)\}\}/g, (_m, name: string) => vars?.[name] ?? ''),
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

const LOCALES = ['cs-CZ', 'de-DE', 'en-IN', 'en-US', 'es-ES', 'hi-IN', 'ko-KR', 'zh-CN', 'zh-SG', 'zh-TW'];

describe('the rail footer button', () => {
  it.each(LOCALES)('is named by the org name and then the locale\'s own words for the button, with nothing dangling (%s)', async (code) => {
    const json = (await import(`@/lib/i18n/locales/${code}.json`)).default as { workspaceMenu: Record<string, string> };
    locale.strings = { 'workspaceMenu.triggerLabelNoName': json.workspaceMenu.triggerLabelNoName, 'workspaceMenu.triggerLabel': json.workspaceMenu.triggerLabel };
    h.getLogoUrl.mockResolvedValue(null);
    h.getOrg.mockResolvedValue({ _id: 'o1', registeredName: 'Acme Inc', shortName: 'Acme', domain: 'x', accountType: 'business' });
    render(
      <Theme>
        <ChatSidebarFooter />
      </Theme>,
    );
    const words = json.workspaceMenu.triggerLabelNoName;
    expect(words, 'the words that follow the name must not need one').not.toContain('{{');
    const button = await screen.findByRole('button', { name: `Acme ${words}` });
    expect(button.hasAttribute('aria-label'), 'an aria-label is what axe compares with the drawn text').toBe(false);
  });
});
