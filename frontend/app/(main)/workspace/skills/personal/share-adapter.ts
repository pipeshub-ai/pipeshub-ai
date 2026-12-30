import i18next from 'i18next';
import { fetchShareUsersPaginated } from '@/app/components/share/utils';
import type { ShareAdapter, SharedMember, ShareRole, ShareSubmission } from '@/app/components/share/types';
import { useUserStore } from '@/lib/store/user-store';
import { SkillsApi, skillRequestFailure } from './api';
import type { SkillMetadata, SkillShareEntry } from './types';

const toShareRole = (role: SkillShareEntry['role']): ShareRole => (role === 'editor' ? 'WRITER' : 'READER');
const toSkillRole = (role: ShareRole): SkillShareEntry['role'] => (role === 'READER' ? 'viewer' : 'editor');

export interface SkillSharesRead {
  load: () => Promise<{ shares: SkillShareEntry[]; updatedAt?: string | number | null }>;
  change: (change: (shares: SkillShareEntry[]) => SkillShareEntry[]) => Promise<SkillShareEntry[]>;
}

/**
 * The share list as the sharing panel read it, shared by everything the panel shows. The server replaces the whole
 * list on each call, so a change is made to that read and sent with the save it was read at (If-Match): a change
 * made elsewhere since the panel read it is refused (409) instead of being overwritten. `onStale` makes the panel
 * read everything again whenever what it shows is no longer what is saved: after a refused change, and after one
 * that landed, so the next change is bound to the save the controls show.
 */
export function skillSharesRead(name: string, onStale: () => void = () => {}): SkillSharesRead {
  let read: ReturnType<SkillSharesRead['load']> | null = null;
  const load: SkillSharesRead['load'] = () =>
    (read ??= SkillsApi.getSkill(name).then(
      ({ shares = [], updatedAt }) => ({ shares, updatedAt }),
      (error: unknown) => {
        read = null;
        throw error;
      },
    ));
  return {
    load,
    async change(change) {
      const { shares, updatedAt } = await load();
      const next = change(shares);
      try {
        await SkillsApi.shareSkill(name, next, updatedAt);
      } catch (error) {
        if (skillRequestFailure(error).status === 409) onStale();
        throw error;
      }
      read = null;
      onStale();
      return next;
    },
  };
}

const sameTarget = (a: SkillShareEntry, type: 'user' | 'team', id: string) => a.target === type && a.id === id;

/**
 * Share a skill with people and teams, as editors (change its content and files) or viewers (read and use it).
 * Only its owner opens this; the server enforces it. The org share is set in the sidebar's header.
 */
export function createSkillShareAdapter(skill: SkillMetadata, read = skillSharesRead(skill.name)): ShareAdapter {
  const name = skill.name;
  const profile = useUserStore.getState().profile;
  const t = i18next.t.bind(i18next);

  return {
    entityType: 'skill',
    entityId: name,
    entityName: skill.displayName || name,
    sidebarTitle: t('workspace.skills.sharing.title', { name: skill.displayName || name }),
    supportsRoles: true,
    supportsTeams: true,
    teamsHaveRoles: true,
    roleOptions: {
      roles: ['WRITER', 'READER'],
      labels: {
        OWNER: { label: t('workspace.skills.sharing.owner'), description: '' },
        WRITER: { label: t('workspace.skills.sharing.editor'), description: t('workspace.skills.sharing.editorDescription') },
        READER: { label: t('workspace.skills.sharing.viewer'), description: t('workspace.skills.sharing.viewerDescription') },
      },
    },

    async getSharedMembers(): Promise<SharedMember[]> {
      const { shares } = await read.load();
      const owner: SharedMember = {
        id: profile?.userId ?? 'owner',
        type: 'user',
        name: profile?.fullName || profile?.email || t('workspace.skills.sharing.owner'),
        email: profile?.email ?? undefined,
        avatarUrl: profile?.avatarUrl ?? undefined,
        role: 'OWNER',
        isOwner: true,
        isCurrentUser: true,
      };
      return [
        owner,
        ...shares
          .filter((s) => s.target !== 'org' && s.id)
          .map((s): SharedMember => ({
            id: s.id!,
            type: s.target as 'user' | 'team',
            name: s.name || s.id!,
            role: toShareRole(s.role),
            isOwner: false,
            isCurrentUser: false,
          })),
      ];
    },

    async share({ userIds, teamIds, role }: ShareSubmission): Promise<void> {
      const added: SkillShareEntry[] = [
        ...userIds.map((id) => ({ target: 'user' as const, id, role: toSkillRole(role) })),
        ...teamIds.map((id) => ({ target: 'team' as const, id, role: toSkillRole(role) })),
      ];
      if (added.length === 0) return;
      await read.change((shares) => [
        ...shares.filter((s) => !added.some((a) => s.target === a.target && s.id === a.id)),
        ...added,
      ]);
    },

    async updateRole(memberId, memberType, newRole): Promise<void> {
      await read.change((shares) =>
        shares.map((s) => (sameTarget(s, memberType, memberId) ? { ...s, role: toSkillRole(newRole) } : s)),
      );
    },

    async removeMember(memberId, memberType): Promise<{ removed: boolean }> {
      let removed = false;
      await read.change((shares) => {
        const kept = shares.filter((s) => !sameTarget(s, memberType, memberId));
        removed = kept.length < shares.length;
        return kept;
      });
      return { removed };
    },

    getSharingUsersPaginated: fetchShareUsersPaginated,
  };
}
