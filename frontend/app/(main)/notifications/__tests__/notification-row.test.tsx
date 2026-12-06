import React from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, fireEvent, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (k: string) => k, i18n: { language: 'en' } }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/navigation', () => ({
  Link: ({ href, children, onClick, ...rest }: React.AnchorHTMLAttributes<HTMLAnchorElement>) => (
    <a
      href={href}
      {...rest}
      onClick={(e) => {
        e.preventDefault();
        onClick?.(e);
      }}
    >
      {children}
    </a>
  ),
}));

const connect = vi.hoisted(() => ({ onConnected: null as null | (() => void) }));
vi.mock('@/app/(main)/workspace/connectors/components/user-access/connect-account', () => ({
  ConnectAccountAction: ({ connectorId, onConnected }: { connectorId: string; onConnected?: () => void }) => {
    connect.onConnected = onConnected ?? null;
    return <button type="button">connect {connectorId}</button>;
  },
}));

import { NotificationRow, chatConversationIdFromHref } from '../notification-row';
import { isExternalNotificationHref } from '../notification-href';
import type { NotificationListItem } from '../api';

function renderRow(redirectLink: string, onOpenLink = vi.fn(), onMarkRead = vi.fn()) {
  const notification: NotificationListItem = {
    _id: 'n1',
    type: 'conversation_shared',
    title: 'Alice shared a conversation',
    redirectLink,
    status: 'unread',
  };
  render(
    <Theme>
      <NotificationRow
        notification={notification}
        onOpenLink={onOpenLink}
        onMarkRead={onMarkRead}
        onMarkUnread={vi.fn()}
        onArchive={vi.fn()}
        onUnarchive={vi.fn()}
        onDismiss={vi.fn()}
        markReadLabel="read"
        markUnreadLabel="unread"
        archiveLabel="archive"
        unarchiveLabel="unarchive"
        dismissLabel="dismiss"
      />
    </Theme>,
  );
  fireEvent.click(screen.getByText('Alice shared a conversation'));
  return { onOpenLink, onMarkRead };
}

class NoopResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

beforeEach(() => vi.stubGlobal('ResizeObserver', NoopResizeObserver));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('NotificationRow link', () => {
  it('reports an in-app link it opens, so the page can refresh even when it is the current one', () => {
    const { onOpenLink, onMarkRead } = renderRow('chat/?conversationId=abc');
    expect(onOpenLink).toHaveBeenCalledWith('/chat/?conversationId=abc');
    expect(onMarkRead).toHaveBeenCalledTimes(1);
  });

  it('does not report an external link, which opens in a new tab', () => {
    const { onOpenLink } = renderRow('https://example.com/report');
    expect(onOpenLink).not.toHaveBeenCalled();
  });

  it.each(['//other.example/chat/?conversationId=abc', '/\\other.example/chat/?conversationId=abc'])(
    'treats the protocol-relative link %s as external: new tab, not reported',
    (redirectLink) => {
      const { onOpenLink } = renderRow(redirectLink);
      expect(onOpenLink).not.toHaveBeenCalled();
      const link = screen.getByText('Alice shared a conversation').closest('a');
      expect(link?.getAttribute('target')).toBe('_blank');
      expect(link?.getAttribute('rel')).toBe('noopener noreferrer');
    },
  );
});

describe('isExternalNotificationHref', () => {
  it.each([
    ['https://example.com/x', true],
    ['HTTP://example.com/x', true],
    ['//example.com/x', true],
    ['/\\example.com/x', true],
    ['/chat/?conversationId=abc', false],
    ['chat/?conversationId=abc', false],
  ])('%s is external: %s', (href, expected) => {
    expect(isExternalNotificationHref(href)).toBe(expected);
  });
});

describe('chatConversationIdFromHref', () => {
  it.each([
    ['/chat/?conversationId=abc', 'abc'],
    ['/chat?conversationId=abc', 'abc'],
    ['/chat/?agentId=a1&conversationId=abc', 'abc'],
  ])('reads the conversation from %s', (href, expected) => {
    expect(chatConversationIdFromHref(href)).toBe(expected);
  });

  it.each([
    '/chat/',
    '/knowledge-base?conversationId=abc',
    '/chatroom?conversationId=abc',
    'https://demo.example.com/chat/?conversationId=abc',
    '//demo.example.com/chat/?conversationId=abc',
    '/\\demo.example.com/chat/?conversationId=abc',
  ])('finds no conversation in %s', (href) => {
    expect(chatConversationIdFromHref(href)).toBeNull();
  });
});

describe('NotificationRow long message', () => {
  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', NoopResizeObserver);
    // jsdom has no layout: report a message taller than the two-line clamp.
    vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(200);
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('expands and collapses with real buttons named from i18n keys', () => {
    render(
      <Theme>
        <NotificationRow
          notification={{ _id: 'n2', type: 'x', title: 'Title', message: 'A long message', status: 'unread' }}
          onMarkRead={vi.fn()}
          onMarkUnread={vi.fn()}
          onArchive={vi.fn()}
          onUnarchive={vi.fn()}
          onDismiss={vi.fn()}
          markReadLabel="read"
          markUnreadLabel="unread"
          archiveLabel="archive"
          unarchiveLabel="unarchive"
          dismissLabel="dismiss"
        />
      </Theme>,
    );
    const more = screen.getByRole('button', { name: 'notifications.showMore' });
    expect(more.tagName).toBe('BUTTON');
    fireEvent.click(more);
    const less = screen.getByRole('button', { name: 'notifications.showLess' });
    expect(less.tagName).toBe('BUTTON');
    fireEvent.click(less);
    expect(screen.getByRole('button', { name: 'notifications.showMore' })).toBeTruthy();
  });
});

describe('NotificationRow connect request', () => {
  const base: NotificationListItem = { _id: 'n2', type: 'CONNECTOR_INFO', title: 'Connect your Notion account', status: 'unread' };
  const renderNotice = (n: NotificationListItem, onMarkRead = vi.fn()) => {
    render(
      <Theme>
        <NotificationRow
          notification={n}
          onMarkRead={onMarkRead}
          onMarkUnread={vi.fn()}
          onArchive={vi.fn()}
          onUnarchive={vi.fn()}
          onDismiss={vi.fn()}
          markReadLabel="read"
          markUnreadLabel="unread"
          archiveLabel="archive"
          unarchiveLabel="unarchive"
          dismissLabel="dismiss"
        />
      </Theme>,
    );
    return onMarkRead;
  };

  it('carries the Connect button, and connecting marks the notification read', () => {
    const onMarkRead = renderNotice({ ...base, payload: { action: 'connect_account', connectorId: 'c-1' } });
    expect(screen.getByRole('button', { name: 'connect c-1' })).toBeTruthy();
    connect.onConnected?.();
    expect(onMarkRead).toHaveBeenCalledTimes(1);
  });

  it('has no Connect button on any other notification', () => {
    renderNotice({ ...base, payload: { connectorId: 'c-1' } });
    expect(screen.queryByRole('button', { name: /^connect / })).toBeNull();
  });
});

describe('NotificationRow footer', () => {
  const notice: NotificationListItem = { _id: 'n3', type: 'any', title: 'A notice', message: 'Its message', status: 'unread' };
  const renderWith = (decoration: React.ComponentProps<typeof NotificationRow>['decoration']) =>
    render(
      <Theme>
        <NotificationRow
          notification={notice}
          decoration={decoration}
          onMarkRead={vi.fn()}
          onMarkUnread={vi.fn()}
          onArchive={vi.fn()}
          onUnarchive={vi.fn()}
          onDismiss={vi.fn()}
          markReadLabel="read"
          markUnreadLabel="unread"
          archiveLabel="archive"
          unarchiveLabel="unarchive"
          dismissLabel="dismiss"
        />
      </Theme>,
    );

  it('draws what the decoration puts under the message', () => {
    renderWith({ footer: <button type="button">Do it</button> });
    const footer = document.querySelector('[data-ph-notification-footer]');
    expect(footer?.textContent).toBe('Do it');
    expect(screen.getByRole('button', { name: 'Do it' })).toBeTruthy();
  });

  it('draws nothing there without one', () => {
    renderWith({ title: 'Decorated' });
    expect(document.querySelector('[data-ph-notification-footer]')).toBeNull();
  });

  it('draws a footer of 0, and nothing for null or false', () => {
    const { unmount } = renderWith({ footer: 0 });
    expect(document.querySelector('[data-ph-notification-footer]')?.textContent).toBe('0');
    unmount();
    for (const footer of [null, false]) {
      const view = renderWith({ footer });
      expect(document.querySelector('[data-ph-notification-footer]')).toBeNull();
      view.unmount();
    }
  });
});
