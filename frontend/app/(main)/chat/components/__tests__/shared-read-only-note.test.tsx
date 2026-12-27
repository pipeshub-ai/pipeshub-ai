import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { SharedReadOnlyNote, sharerName } from '../shared-read-only-note';

afterEach(cleanup);

const draw = (ownerName: string | null, onNewChat = vi.fn()) =>
  render(
    <Theme>
      <SharedReadOnlyNote ownerName={ownerName} onNewChat={onNewChat} />
    </Theme>,
  );

describe('SharedReadOnlyNote', () => {
  it('names who shared the chat, and New chat opens a new chat', () => {
    const onNewChat = vi.fn();
    draw('Ada Admin', onNewChat);
    expect(screen.getByRole('status').textContent).toBe('Ada Admin shared this chat with you. You can read it, but not reply.');
    const button = screen.getByRole('button', { name: 'New chat' });
    fireEvent.click(button);
    expect(onNewChat).toHaveBeenCalledOnce();
  });

  it('New chat keeps its small size on a desktop and gets a 44px target on a touch screen (`touch-size`)', () => {
    draw('Ada Admin');
    expect(screen.getByRole('button', { name: 'New chat' }).classList.contains('touch-size')).toBe(true);
  });

  it('says it plainly when the sharer has no name', () => {
    draw(null);
    expect(screen.getByRole('status').textContent).toBe('This chat was shared with you. You can read it, but not reply.');
  });
});

describe('sharerName', () => {
  it('takes the display name, never the id the server sends in its place', () => {
    expect(sharerName({ userId: 'u1', name: ' Ada Admin ' })).toBe('Ada Admin');
    expect(sharerName({ userId: 'u1', name: 'u1' })).toBeNull();
    expect(sharerName({ userId: 'u1', name: '  ' })).toBeNull();
    expect(sharerName(undefined)).toBeNull();
  });
});
