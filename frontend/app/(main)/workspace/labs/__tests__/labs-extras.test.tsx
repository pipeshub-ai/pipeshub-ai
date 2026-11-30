/**
 * The Labs page tells an admin about a capability the other edition has: a notice with the capability's name
 * and what it does, shown to admins only.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { EnterpriseFeatureNotice } from '@/app/components/ui/enterprise-badge';
import { LabsExtras } from '../components/labs-extras';

let isAdmin = true;
vi.mock('@/lib/hooks/use-enterprise-prompt', () => ({ useEnterprisePrompt: () => isAdmin }));
// The notice as this edition's slot would render it when it is not the other edition's.
vi.mock('@/config', async () => ({ EnterpriseFeatureNotice }));
vi.mock('@/lib/navigation', () => ({ Link: ({ children, href }: { children: React.ReactNode; href: string }) => <a href={href}>{children}</a> }));

afterEach(() => {
  cleanup();
  isAdmin = true;
});

const view = () =>
  render(
    <Theme>
      <LabsExtras />
    </Theme>
  );

describe('Labs extras', () => {
  it('shows an admin the semantic caching notice, in capability words', () => {
    view();
    const notice = screen.getByTestId('enterprise-feature-notice');
    expect(notice.textContent).toContain('Consistent answers with semantic caching');
    expect(notice.textContent).toContain('faster repeat searches');
    expect(notice.textContent).toContain('Available in');
  });

  it('shows a member nothing', () => {
    isAdmin = false;
    view();
    expect(screen.queryByTestId('enterprise-feature-notice')).toBeNull();
  });
});
