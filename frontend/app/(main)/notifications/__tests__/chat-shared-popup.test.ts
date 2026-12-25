/**
 * A chat shared with you pops up on its live push, plain and agent chats alike, with a button that opens it.
 */
import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import '@/lib/__tests__/test-i18n';
import { useToastStore } from '@/lib/store/toast-store';
import { popUpChatShared, resetChatSharedPopUpsForTests } from '../chat-shared';
import type { NotificationListItem } from '../api';

const toasts = () => useToastStore.getState().toasts.filter((t) => !t.isExiting);

function open(path: string) {
  window.history.replaceState(null, '', path);
}

const share = (over: Partial<NotificationListItem> = {}, payload: Record<string, unknown> = {}): NotificationListItem =>
  ({
    _id: 'n1',
    type: 'chatShared',
    status: 'unread',
    title: 'Ann shared a chat with you',
    message: 'You can now open "Q3 plan".',
    redirectLink: '/chat/?conversationId=c1&orgId=o1',
    payload: { conversationId: 'c1', sharerName: 'Ann', chatTitle: 'Q3 plan', ...payload },
    createdAt: '2026-12-14T10:00:00.000Z',
    ...over,
  }) as NotificationListItem;

beforeEach(() => {
  resetChatSharedPopUpsForTests();
  useToastStore.getState().clearAll();
  open('/knowledge-base');
});

afterEach(() => open('/'));

describe('a chat shared with you', () => {
  it('pops up with the sharer, the chat and a button that opens it', () => {
    popUpChatShared(share());
    expect(toasts()).toHaveLength(1);
    const [t] = toasts();
    expect(t.variant).toBe('info');
    expect(t.title).toBe('Ann shared a chat with you');
    expect(t.description).toBe('You can now open "Q3 plan".');
    expect(t.action?.label).toBe('Open chat');
    expect(t.action?.href).toBe('/chat/?conversationId=c1&orgId=o1');
  });

  it('sits clear of the page\'s own buttons: the reader did not ask for it', () => {
    popUpChatShared(share());
    expect(toasts()[0].placement).toBe('clear');
  });

  it('says so for an agent chat, and opens it under its agent', () => {
    popUpChatShared(
      share({ redirectLink: '/chat/?agentId=a1&conversationId=c1' }, { agentKey: 'a1' }),
    );
    const [t] = toasts();
    expect(t.title).toBe('Ann shared an agent chat with you');
    expect(t.action?.href).toBe('/chat/?agentId=a1&conversationId=c1');
  });

  it('opens a project chat inside its project, as the link names it', () => {
    popUpChatShared(share({ redirectLink: '/chat/?projectId=p1&conversationId=c1&orgId=o1' }));
    const [t] = toasts();
    expect(t.action?.href).toBe('/chat/?projectId=p1&conversationId=c1&orgId=o1');
  });

  it('stays quiet while that chat is open inside its project', () => {
    open('/chat/?projectId=p1&conversationId=c1');
    popUpChatShared(share({ redirectLink: '/chat/?projectId=p1&conversationId=c1' }));
    expect(toasts()).toHaveLength(0);
  });

  it('names "A colleague" and points at Shared when the sharer and title are unknown', () => {
    popUpChatShared(share({}, { sharerName: '', chatTitle: '' }));
    const [t] = toasts();
    expect(t.title).toBe('A colleague shared a chat with you');
    expect(t.description).toMatch(/^You can now open it from "/);
  });

  it('pops up each notice once', () => {
    popUpChatShared(share());
    useToastStore.getState().clearAll();
    popUpChatShared(share());
    expect(toasts()).toHaveLength(0);
  });

  it('stays quiet while that chat is already open', () => {
    open('/chat/?conversationId=c1');
    popUpChatShared(share());
    expect(toasts()).toHaveLength(0);
  });

  it('still pops up while another chat is open', () => {
    open('/chat/?conversationId=other');
    popUpChatShared(share());
    expect(toasts()).toHaveLength(1);
  });

  it.each([
    ['another type of notice', share({ type: 'chat.shared' })],
    ['a notice already read', share({ status: 'read' })],
    ['a link out of the app', share({ redirectLink: 'https://evil.example/chat' })],
    ['a notice with no link', share({ redirectLink: '' })],
    ['a notice with no chat id', share({}, { conversationId: undefined })],
  ])('does not pop up for %s', (_name, n) => {
    popUpChatShared(n);
    expect(toasts()).toHaveLength(0);
  });
});
