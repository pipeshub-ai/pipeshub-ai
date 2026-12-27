import React from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import i18n from 'i18next';
import { I18nextProvider } from 'react-i18next';
import enUS from '@/lib/i18n/locales/en-US.json';
import deDE from '@/lib/i18n/locales/de-DE.json';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/navigation', () => ({
  Link: ({ href, children }: React.AnchorHTMLAttributes<HTMLAnchorElement>) => <a href={href}>{children}</a>,
}));

import { NotificationRow } from '../notification-row';

const noop = () => {};

function renderIn(lng: 'en-US' | 'de-DE', payload: Record<string, unknown>) {
  const instance = i18n.createInstance();
  void instance.init({
    lng,
    resources: { 'en-US': { translation: enUS }, 'de-DE': { translation: deDE } },
    interpolation: { escapeValue: false },
    initAsync: false,
  });
  render(
    <I18nextProvider i18n={instance}>
      <Theme>
        <NotificationRow
          notification={{
            _id: 'n1',
            type: 'projectAdded',
            title: 'Stored title',
            message: 'Stored message',
            redirectLink: '/chat/?projectId=p1&orgId=o1',
            status: 'unread',
            payload,
          }}
          onMarkRead={noop}
          onMarkUnread={noop}
          onArchive={noop}
          onUnarchive={noop}
          onDismiss={noop}
          markReadLabel="read"
          markUnreadLabel="unread"
          archiveLabel="archive"
          unarchiveLabel="unarchive"
          dismissLabel="dismiss"
        />
      </Theme>
    </I18nextProvider>,
  );
}

const link = () => screen.getByRole('link');

describe('NotificationRow: someone added you to a project', () => {
  beforeEach(() => vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} }));
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('names who and which project in the viewer\'s language, and opens the project', () => {
    renderIn('en-US', { projectName: 'Q4 Launch', adderName: 'Asha' });
    expect(link().textContent).toBe('Asha added you to the project Q4 Launch');
    expect(link().getAttribute('href')).toBe('/chat/?projectId=p1&orgId=o1');
    cleanup();
    renderIn('de-DE', { projectName: 'Q4 Launch' });
    expect(link().textContent).toBe('Ein Kollege hat Sie zum Projekt Q4 Launch hinzugefügt');
  });

  it('keeps the stored text when its payload names no project', () => {
    renderIn('de-DE', {});
    expect(link().textContent).toBe('Stored title');
  });
});
