import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { User } from '@/app/(main)/workspace/users/types';
import type { ProjectDetail, ProjectMember } from '@/chat/project-types';
import type { SharedAvatarMember } from '@/app/components/share/types';

const stack = vi.hoisted(() => ({ members: [] as SharedAvatarMember[] }));
vi.mock('@/app/components/share/shared-avatar-stack', () => ({
  SharedAvatarStack: ({ members }: { members: SharedAvatarMember[] }) => {
    stack.members = members;
    return null;
  },
}));
const directory = vi.hoisted(() => ({ users: new Map<string, User>() }));
vi.mock('@/lib/hooks/use-user-directory-entry', () => ({
  useUserDirectoryEntry: (id: string | null) => (id ? directory.users.get(id) ?? null : null),
}));

import { AboutCard } from '../components/about-card';

const OWNER = '507f1f77bcf86cd799439011';
const ADA = '507f1f77bcf86cd799439012';
const GONE = '507f1f77bcf86cd799439013';
const TEAM = 'team-1';

function member(principalId: string, principalType: 'user' | 'team' = 'user'): ProjectMember {
  return { principalType, principalId, role: 'viewer', addedBy: OWNER, addedAt: '2026-12-01T00:00:00Z' };
}

function renderCard(members: ProjectMember[]) {
  const project = { _id: 'p1', userId: OWNER, name: 'Q4', visibility: 'private', members } as unknown as ProjectDetail;
  return render(
    <Theme>
      <AboutCard project={project} isOwner />
    </Theme>,
  );
}

beforeEach(() => {
  stack.members = [];
  directory.users = new Map([
    [ADA, { id: 'u2', userId: ADA, name: 'Ada Lovelace', email: 'ada@acme.test', hasLoggedIn: true, isActive: true,
      profilePicture: 'data:image/png;base64,AAAA' }],
  ]);
});
afterEach(() => cleanup());

describe('AboutCard: members row', () => {
  // GET /projects/:id returns bare ids, so the card must look the users up itself.
  it('names a member from the directory and shows their photo', () => {
    renderCard([member(ADA)]);

    expect(stack.members).toEqual([
      { id: `user:${ADA}`, name: 'Ada Lovelace', avatarUrl: 'data:image/png;base64,AAAA', type: 'user' },
    ]);
  });

  it('uses the email when the member has no name', () => {
    directory.users.set(ADA, { ...directory.users.get(ADA)!, name: '' });
    renderCard([member(ADA)]);

    expect(stack.members[0].name).toBe('ada@acme.test');
  });

  it('keeps a name the server already sent', () => {
    renderCard([{ ...member(ADA), name: 'Ada L.' }]);

    expect(stack.members[0].name).toBe('Ada L.');
  });

  it('leaves teams and deleted users without a name, and does not look teams up', () => {
    renderCard([member(TEAM, 'team'), member(GONE)]);

    expect(stack.members).toEqual([
      { id: `team:${TEAM}`, name: '', avatarUrl: undefined, type: 'team' },
      { id: `user:${GONE}`, name: '', avatarUrl: undefined, type: 'user' },
    ]);
  });
});
