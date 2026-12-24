/** What the share panel says after an action; a failure in the server's words when they were written for a reader. */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { ErrorType, type ProcessedError } from '@/lib/api/api-error';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/app/components/team', () => ({ CreateTeamForm: () => null }));
const toastMock = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }));
vi.mock('@/lib/store/toast-store', () => ({ toast: toastMock }));
vi.mock('@/config', async () => ({ useAuthStore: (sel: (s: unknown) => unknown) => sel({ user: { id: 'me' } }) }));

import { ShareSidebar } from '../share-sidebar';
import type { ShareAdapter, SharedMember } from '../types';

// As the API client's interceptor rejects them: a plain object, not an Error.
const processed = (statusCode: number, message: string, type = ErrorType.SERVER_ERROR): ProcessedError => ({
  type,
  statusCode,
  message,
});

const USERS = [{ id: 'u1', name: 'Walter Writer', email: 'w@x.com', isInOrg: true }];
const MEMBERS: SharedMember[] = [
  { id: 'me', type: 'user', name: 'Me Owner', role: 'OWNER', isOwner: true, isCurrentUser: true },
  { id: 'u2', type: 'user', name: 'Rita Reader', role: 'READER', isOwner: false, isCurrentUser: false },
];

const adapter = (overrides: Partial<ShareAdapter>): ShareAdapter => ({
  entityType: 'collection',
  entityId: 'kb1',
  sidebarTitle: 'Share',
  supportsRoles: false,
  supportsTeams: false,
  getSharedMembers: vi.fn().mockResolvedValue([]),
  share: vi.fn().mockResolvedValue(undefined),
  removeMember: vi.fn(),
  getSharingUsersPaginated: vi.fn().mockResolvedValue({ users: USERS, totalCount: 1 }),
  ...overrides,
});

beforeEach(() => {
  installBrowserShims();
  toastMock.error.mockReset();
  toastMock.success.mockReset();
});
afterEach(cleanup);

describe('share panel: who has access did not load', () => {
  it("says the list failed, with the server's reason, instead of showing an empty list", async () => {
    const getSharedMembers = vi
      .fn()
      .mockRejectedValue(processed(403, 'You need owner access to see who this collection is shared with.', ErrorType.AUTHORIZATION_ERROR));
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={adapter({ getSharedMembers })} />);

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain("Couldn't load who has access.");
    expect(alert.textContent).toContain('You need owner access to see who this collection is shared with.');
    expect(screen.queryByText('No users or teams found')).toBeNull();
  });

  it('keeps technical text out and loads the list again on Try again', async () => {
    const getSharedMembers = vi
      .fn()
      .mockRejectedValueOnce(processed(500, 'Traceback (most recent call last): KeyError'))
      .mockResolvedValueOnce(MEMBERS);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={adapter({ getSharedMembers })} />);

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe("Couldn't load who has access.Try again");

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('Rita Reader')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(getSharedMembers).toHaveBeenCalledTimes(2);
  });

  it('loads the list once more however quickly Try again is clicked', async () => {
    const getSharedMembers = vi
      .fn()
      .mockRejectedValueOnce(processed(503, 'Sharing is busy right now.'))
      .mockResolvedValue(MEMBERS);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={adapter({ getSharedMembers })} />);

    const retry = await screen.findByRole('button', { name: 'Try again' });
    // Both clicks land before React renders again, as a double click on a slow machine does.
    act(() => {
      retry.click();
      retry.click();
    });
    fireEvent.click(retry);
    expect(await screen.findByText('Rita Reader')).toBeTruthy();
    expect(getSharedMembers).toHaveBeenCalledTimes(2);
  });

  it('still shows who has access when only the suggestions failed to load', async () => {
    const getSharedMembers = vi.fn().mockResolvedValue(MEMBERS);
    const getSharingUsers = vi.fn().mockRejectedValue(processed(500, 'The user directory is unavailable.'));
    const a = adapter({ getSharedMembers, getSharingUsers, getSharingUsersPaginated: undefined });
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);

    expect(await screen.findByText('Rita Reader')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('share panel: a failed action', () => {
  it("toasts a failed share with the server's reason", async () => {
    const share = vi.fn().mockRejectedValue(processed(409, 'Walter Writer already has access to this collection.', ErrorType.CONFLICT));
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={adapter({ share })} />);

    fireEvent.click(await screen.findByText('Walter Writer'));
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));

    await waitFor(() =>
      expect(toastMock.error).toHaveBeenCalledWith('Failed to share', {
        description: 'Walter Writer already has access to this collection.',
      }),
    );
  });

  it('falls back to our own line when the server text is technical', async () => {
    const share = vi.fn().mockRejectedValue(processed(500, 'TypeError: Cannot read properties of undefined'));
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={adapter({ share })} />);

    fireEvent.click(await screen.findByText('Walter Writer'));
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));

    await waitFor(() =>
      expect(toastMock.error).toHaveBeenCalledWith('Failed to share', {
        description: 'Could not share access. Please try again.',
      }),
    );
  });

  it("shows why the pre-share check failed, in the server's words", async () => {
    const checkSelection = vi.fn().mockRejectedValue(processed(429, 'Too many access checks. Wait a minute and try again.'));
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={adapter({ checkSelection })} />);

    fireEvent.click(await screen.findByText('Walter Writer'));

    expect(await screen.findByText('Too many access checks. Wait a minute and try again.')).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Share' }) as HTMLButtonElement).disabled).toBe(true);
  });
});

describe('share panel: a share that went through', () => {
  it.each([
    ['access given outright', undefined, 'Access shared', 'Shared with Walter Writer'],
    ['access that can depend on more', 'They may not be able to open it.', 'Shared with Walter Writer', 'They may not be able to open it.'],
  ])('toasts %s', async (_label, sharedHint, title, description) => {
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={adapter({ sharedHint })} />);

    fireEvent.click(await screen.findByText('Walter Writer'));
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));

    await waitFor(() => expect(toastMock.success).toHaveBeenCalledWith(title, { description }));
  });
});
