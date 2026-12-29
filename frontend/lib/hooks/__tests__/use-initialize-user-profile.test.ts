import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';

const get = vi.fn();
vi.mock('@/lib/api', () => ({ apiClient: { get: (...args: unknown[]) => get(...args) } }));
let tokenUserId: string | null = 'u1';
vi.mock('@/lib/utils/jwt', () => ({ getUserIdFromToken: () => tokenUserId }));
let avatarGate: Promise<null> | null = null;
vi.mock('@/app/(main)/workspace/profile/api', () => ({
  ProfileApi: { getAvatar: () => avatarGate ?? Promise.resolve(null) },
}));

import { useInitializeUserProfile } from '../use-initialize-user-profile';
import { selectNeedsFullName, useUserStore } from '@/lib/store/user-store';

function answer(user: unknown, groups: unknown) {
  get.mockImplementation((url: string) => {
    const value = url.startsWith('/api/v1/userGroups') ? groups : user;
    return value instanceof Error ? Promise.reject(value) : Promise.resolve({ data: value });
  });
}

async function resolvedIsAdmin() {
  const { result } = renderHook(() => useInitializeUserProfile());
  await act(async () => {
    await result.current.initialize(true);
  });
  return useUserStore.getState().profile?.isAdmin;
}

beforeEach(() => {
  get.mockReset();
  avatarGate = null;
  tokenUserId = 'u1';
  useUserStore.getState().clearProfile();
});

describe('useInitializeUserProfile isAdmin', () => {
  it('reads the role from the user record', async () => {
    answer({ role: 'admin' }, [{ type: 'everyone' }]);
    expect(await resolvedIsAdmin()).toBe(true);
    answer({ role: 'member' }, [{ type: 'everyone' }]);
    expect(await resolvedIsAdmin()).toBe(false);
  });

  it('asks for the groups only when the user record does not say the role', async () => {
    const groupsAsked = () => get.mock.calls.filter(([url]) => String(url).startsWith('/api/v1/userGroups')).length;
    answer({ role: 'Member' }, [{ type: 'admin' }]);
    expect(await resolvedIsAdmin()).toBe(false);
    expect(groupsAsked()).toBe(0);

    answer({ fullName: 'A' }, [{ type: 'admin' }]);
    expect(await resolvedIsAdmin()).toBe(true);
    expect(groupsAsked()).toBe(1);
  });

  it('leaves the role unknown when the user record fails and no admin group says otherwise', async () => {
    answer(new Error('500'), [{ type: 'everyone' }]);
    expect(await resolvedIsAdmin()).toBeNull();
  });

  it('retries an unknown role on the next call, but not a known one', async () => {
    answer(new Error('500'), [{ type: 'everyone' }]);
    const { result } = renderHook(() => useInitializeUserProfile());
    await act(async () => {
      await result.current.initialize();
    });
    expect(useUserStore.getState().profile?.isAdmin).toBeNull();

    answer({ role: 'admin' }, [{ type: 'everyone' }]);
    await act(async () => {
      await result.current.initialize();
    });
    expect(useUserStore.getState().profile?.isAdmin).toBe(true);

    const calls = get.mock.calls.length;
    await act(async () => {
      await result.current.initialize();
    });
    expect(get.mock.calls.length).toBe(calls);
  });

  it('loads the profile on the next call when the first call had no user id', async () => {
    tokenUserId = null;
    const { result } = renderHook(() => useInitializeUserProfile());
    await act(async () => {
      await result.current.initialize();
    });
    expect(useUserStore.getState().profile).toBeNull();

    tokenUserId = 'u1';
    answer({ role: 'admin' }, [{ type: 'everyone' }]);
    await act(async () => {
      await result.current.initialize();
    });
    expect(useUserStore.getState().profile?.isAdmin).toBe(true);
  });

  it('does not take an admin group for the role when the user record fails', async () => {
    answer(new Error('500'), [{ type: 'admin' }]);
    expect(await resolvedIsAdmin()).toBeNull();
  });

  it('reads an admin group when the user record loads without a role', async () => {
    answer({ fullName: 'A' }, [{ type: 'admin' }]);
    expect(await resolvedIsAdmin()).toBe(true);
  });

  it('treats a user record without a role and no admin group as a member', async () => {
    answer({ fullName: 'A' }, [{ type: 'everyone' }]);
    expect(await resolvedIsAdmin()).toBe(false);
  });
});

describe('useInitializeUserProfile name', () => {
  const needsName = () => selectNeedsFullName(useUserStore.getState());

  it('asks for a name only when the server answered without one', async () => {
    answer(new Error('timeout'), new Error('timeout'));
    await resolvedIsAdmin();
    expect(needsName()).toBe(false);

    answer({ role: 'member' }, []);
    await resolvedIsAdmin();
    expect(needsName()).toBe(true);

    answer({ role: 'member', fullName: 'Ada' }, []);
    await resolvedIsAdmin();
    expect(needsName()).toBe(false);
  });

  it('keeps the known name and email when a later request fails, but not another person\'s', async () => {
    answer({ role: 'member', fullName: 'Ada', email: 'ada@example.com' }, []);
    await resolvedIsAdmin();
    answer(new Error('timeout'), new Error('timeout'));
    await resolvedIsAdmin();
    expect(useUserStore.getState().profile).toMatchObject({ fullName: 'Ada', email: 'ada@example.com', isAdmin: null });

    tokenUserId = 'u2';
    await resolvedIsAdmin();
    expect(useUserStore.getState().profile).toMatchObject({ userId: 'u2', email: null });
    expect(useUserStore.getState().profile?.fullName).toBeUndefined();
  });
});

describe('useInitializeUserProfile designation', () => {
  it('stores the designation from the user record, and null when none is set', async () => {
    answer({ fullName: 'A', designation: 'Engineer' }, []);
    await resolvedIsAdmin();
    expect(useUserStore.getState().profile?.designation).toBe('Engineer');

    answer({ fullName: 'A' }, []);
    await resolvedIsAdmin();
    expect(useUserStore.getState().profile?.designation).toBeNull();
  });

  it('leaves the designation unknown when the user record fails', async () => {
    answer(new Error('500'), []);
    await resolvedIsAdmin();
    expect(useUserStore.getState().profile).not.toBeNull();
    expect(useUserStore.getState().profile?.designation).toBeUndefined();
  });

  it('keeps a known designation across a reload', async () => {
    answer({ fullName: 'A', designation: 'Engineer' }, []);
    await resolvedIsAdmin();
    const saved = JSON.parse(localStorage.getItem('user-profile-storage') ?? '{}');
    expect(saved.state?.profile?.designation).toBe('Engineer');
  });
});

describe('useInitializeUserProfile personal instructions', () => {
  it('keeps the instructions saved while the read was on its way, not the older answer', async () => {
    useUserStore.getState().setProfile({
      userId: 'u1', firstName: null, lastName: null, fullName: 'A', email: 'a@example.com', isAdmin: null,
      avatarUrl: null, hasLoggedIn: true, personalInstructions: 'Old text',
    } as never);
    answer({ role: 'member', personalInstructions: 'Old text' }, [{ type: 'everyone' }]);
    let release: (value: null) => void = () => {};
    avatarGate = new Promise<null>((resolve) => { release = resolve; });
    const { result } = renderHook(() => useInitializeUserProfile());
    let done: Promise<void> = Promise.resolve();
    await act(async () => {
      done = result.current.initialize(true);
      await Promise.resolve();
    });
    // The person saves new instructions while the avatar is still loading.
    act(() => useUserStore.getState().updateProfile({ personalInstructions: 'New text' }));
    await act(async () => {
      release(null);
      await done;
    });
    expect(useUserStore.getState().profile?.personalInstructions).toBe('New text');
  });

  it('takes the account\'s text when nothing was saved meanwhile', async () => {
    answer({ role: 'member', personalInstructions: 'From the account' }, [{ type: 'everyone' }]);
    expect(await resolvedIsAdmin()).toBe(false);
    expect(useUserStore.getState().profile?.personalInstructions).toBe('From the account');
    answer({ role: 'member' }, [{ type: 'everyone' }]);
    await resolvedIsAdmin();
    expect(useUserStore.getState().profile?.personalInstructions).toBeNull();
  });
});
