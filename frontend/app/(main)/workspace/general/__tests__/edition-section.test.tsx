import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import en from '@/lib/i18n/locales/en-US.json';

vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({
    t: (key: string) => {
      let cur: unknown = en;
      for (const part of key.split('.')) {
        if (typeof cur !== 'object' || cur === null || !(part in cur)) return key;
        cur = (cur as Record<string, unknown>)[part];
      }
      return typeof cur === 'string' ? cur : key;
    },
  }),
}));

let isAdmin: boolean | null = true;
vi.mock('@/lib/hooks/use-enterprise-prompt', () => ({ useEnterprisePrompt: () => isAdmin === true }));

let plan: CurrentPlan | undefined = 'community';
vi.mock('@/app/(main)/workspace/license/use-current-plan', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/workspace/license/use-current-plan')>()),
  useCurrentPlan: () => plan,
}));

import { WorkspaceEditionSection } from '../edition-section';
import type { CurrentPlan } from '@/app/(main)/workspace/license/use-current-plan';

afterEach(() => {
  cleanup();
  isAdmin = true;
  plan = 'community';
});

function renderSection() {
  return render(
    <Theme>
      <WorkspaceEditionSection />
    </Theme>,
  );
}

describe('WorkspaceEditionSection', () => {
  it('tells an admin this is the Community Edition and links to the plans', () => {
    renderSection();

    expect(screen.getByText(en.workspace.general.edition.title)).toBeTruthy();
    expect(screen.getByText(en.workspace.enterprise.overview.plans.community.name)).toBeTruthy();
    expect(screen.getByText(en.workspace.general.edition.description)).toBeTruthy();
    expect(screen.getByRole('link', { name: en.workspace.enterprise.seePlans })).toBeTruthy();
  });

  it('names no plan, Community included, until the license status is read', () => {
    plan = undefined;
    const { container } = renderSection();

    expect(container.textContent).toBe('');
  });

  it.each([
    ['pro', en.workspace.license.type.pro],
    ['proTrial', en.workspace.license.type.trial],
    ['proDevelopment', en.workspace.license.type.development],
  ] as const)('names Pro, not Community, with a %s key in force', (current, name) => {
    plan = current;
    renderSection();

    expect(screen.getByText(name)).toBeTruthy();
    expect(screen.getByText(en.workspace.general.edition.descriptionPro)).toBeTruthy();
    expect(screen.queryByText(en.workspace.enterprise.overview.plans.community.name)).toBeNull();
  });

  it('links to the plans page', () => {
    renderSection();

    const link = screen.getByRole('link', { name: en.workspace.enterprise.seePlans });
    // next/link adds the app's trailing slash only under its own config, which tests don't load.
    expect(link.getAttribute('href')?.replace(/\/$/, '')).toBe('/workspace/enterprise');
  });

  it.each([false, null])('shows nothing to someone who is not an admin (%s)', (role) => {
    isAdmin = role;
    const { container } = renderSection();

    expect(container.textContent).toBe('');
  });
});
