import { apiClient } from '@/lib/api';
import type { ShareAdapter, SharedMember, ShareSubmission, ShareRole } from '@/app/components/share/types';
import { useAuthStore } from '@/config';
import { useUserStore } from '@/lib/store/user-store';
import { fetchShareUsersPaginated } from '@/app/components/share/utils';
import { i18n } from '@/lib/i18n';

const BASE = '/api/v1/knowledgeBase';
// The server lets only service accounts hold an address here; the permissions list carries no other mark of one.
const SERVICE_ACCOUNT_EMAIL_SUFFIX = '@service.pipeshub.internal';

/**
 * Creates a ShareAdapter for a Knowledge Base (Collection).
 * Supports full CRUD permissions — roles and teams.
 */
export function createKBShareAdapter(kbId: string): ShareAdapter {
  const profile = useUserStore.getState().profile;
  const authUser = useAuthStore.getState().user;
  const currentUserId = (profile?.userId ?? authUser?.id ?? '').trim();

  return {
    entityType: 'collection',
    entityId: kbId,
    // A getter, so an open dialog follows a language switch.
    get sidebarTitle() {
      return i18n.t('dialog.shareCollection');
    },
    supportsRoles: true,
    supportsTeams: true,
    get teamNotice() {
      return i18n.t('shareSidebar.teamRolesNote');
    },

    async getSharedMembers(): Promise<SharedMember[]> {
      // The creator's access can't be changed or removed by anyone, and another owner's only by the creator, so those
      // rows are locked. Without the collection (a failed read), no row is locked and the server still refuses.
      const [{ data }, creatorId] = await Promise.all([
        apiClient.get(`${BASE}/${kbId}/permissions`, { suppressErrorToast: true }),
        apiClient
          .get(`${BASE}/${kbId}`, { suppressErrorToast: true })
          .then(({ data: kb }) => (typeof kb?.createdBy === 'string' ? kb.createdBy : ''))
          .catch(() => ''),
      ]);
      const permissions = Array.isArray(data) ? data : data.permissions ?? [];
      // A collection migrated from an older version names its creator by graph key rather than user id.
      const isCreator = (p: Record<string, unknown>) => p.userId === creatorId || p.id === creatorId;
      const viewerIsCreator = permissions.some((p: Record<string, unknown>) => p.userId === currentUserId && isCreator(p));
      return permissions.map((p: Record<string, unknown>) => {
        const isTeam = (p.type as string)?.toUpperCase() === 'TEAM';
        const mongoUserId = p.userId as string | undefined;
        const id = isTeam ? (p.id as string) : (mongoUserId ?? (p.id as string));
        return {
          id,
          type: (isTeam ? 'team' : 'user') as 'user' | 'team',
          name: (p.name as string) ?? (p.email as string) ?? 'Unknown',
          email: p.email as string | undefined,
          avatarUrl: p.avatarUrl as string | undefined,
          memberCount: p.memberCount as number | undefined,
          role: ((p.role as string) ?? (p.relationship as string) ?? 'READER') as ShareRole,
          isOwner: ((p.role as string) ?? (p.relationship as string)) === 'OWNER',
          isCurrentUser: !isTeam && id === currentUserId,
          isServiceAccount: !isTeam && !!(p.email as string | undefined)?.toLowerCase().endsWith(SERVICE_ACCOUNT_EMAIL_SUFFIX),
          isLocked: !isTeam && !!creatorId && (isCreator(p) || ((p.role ?? p.relationship) === 'OWNER' && !viewerIsCreator && id !== currentUserId)),
        };
      });
    },

    async share(submission: ShareSubmission): Promise<void> {
      await apiClient.post(`${BASE}/${kbId}/permissions`, {
        userIds: submission.userIds,
        teamIds: submission.teamIds,
        role: submission.role,
      }, { suppressErrorToast: true });
    },

    async updateRole(memberId: string, memberType: 'user' | 'team', newRole: ShareRole): Promise<void> {
      const payload =
        memberType === 'user'
          ? { userIds: [memberId], teamIds: [], role: newRole }
          : { userIds: [], teamIds: [memberId], role: newRole };
      await apiClient.put(`${BASE}/${kbId}/permissions`, payload, { suppressErrorToast: true });
    },

    async removeMember(memberId: string, memberType: 'user' | 'team'): Promise<void> {
      const payload =
        memberType === 'user'
          ? { userIds: [memberId], teamIds: [] }
          : { userIds: [], teamIds: [memberId] };
      await apiClient.delete(`${BASE}/${kbId}/permissions`, { data: payload, suppressErrorToast: true });
    },

    getSharingUsersPaginated: (params) => fetchShareUsersPaginated({ ...params, includeServiceAccounts: true }),
  };
}
