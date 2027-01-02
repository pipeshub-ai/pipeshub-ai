import type { TFunction } from 'i18next';
import { ShareFeedbackShownError, type ShareAdapter, type SharedMember } from '@/app/components/share/types';
import { fetchShareUsersPaginated } from '@/app/components/share/utils';
import { toast } from '@/lib/store/toast-store';
import { useUserStore } from '@/lib/store/user-store';
import { DashboardsApi } from './api';
import { WordsShared } from './components/words-shared';
import { reasonOf } from './sharing-words';
import { allDescribed } from './tile-words';
import type { OwnDashboard, SharingState } from './types';

/** What the server's refusal means for the person, in the page's own words. */
const REFUSALS: Record<string, string> = {
  version_changed: 'dashboards.share.changed',
  too_many_readers: 'dashboards.share.tooMany',
  not_members: 'dashboards.share.notMembers',
};

/**
 * Shares one dashboard, to be read only. `shown` is the version whose words stand in the panel: the server refuses to share any
 * other one. `onChanged` gets the readers after each change, and `onOutdated` is called when the words on the page are old.
 */
export function createDashboardShareAdapter(
  shown: OwnDashboard,
  t: TFunction,
  { onChanged, onOutdated }: { onChanged: (state: SharingState) => void; onOutdated: () => void },
): ShareAdapter {
  let state: SharingState = shown;
  const change = async (act: 'share' | 'unshare', people: string[]): Promise<void> => {
    try {
      state = await DashboardsApi[act](shown.id, { version: shown.version, shareRevision: state.shareRevision, people });
    } catch (error) {
      const reason = reasonOf(error);
      const text = REFUSALS[reason];
      if (text) toast.error(t(text));
      if (reason === 'version_changed') onOutdated();
      if (text) throw new ShareFeedbackShownError(reason);
      throw error;
    }
    onChanged(state);
  };
  return {
    entityType: 'dashboard',
    entityId: shown.id,
    entityName: shown.definition?.title,
    sidebarTitle: t('dashboards.share.title'),
    supportsRoles: false,
    supportsTeams: false,
    notice: t('dashboards.share.notice'),
    details: <WordsShared dashboard={shown} />,

    async getSharedMembers(): Promise<SharedMember[]> {
      const me = useUserStore.getState().profile;
      const row = (id: string, name: string, isOwner: boolean): SharedMember => ({
        id, name, type: 'user', role: isOwner ? 'OWNER' : 'READER', isOwner, isCurrentUser: isOwner,
      });
      return [
        ...(me ? [row(me.userId, me.fullName || me.email || '', true)] : []),
        ...(state.readers ?? []).map((reader) => row(reader.id, reader.name ?? t('dashboards.share.left'), false)),
      ];
    },
    share: async ({ userIds }) => {
      if (userIds.length === 0) return;
      // What the tiles count is a part of what they will read, and nobody has shown it to the owner.
      const { definition, description } = shown;
      if (!definition || !description || !allDescribed(definition.tiles, description.tiles)) {
        toast.error(t(description ? 'dashboards.share.notDescribed' : 'dashboards.share.unread'));
        throw new ShareFeedbackShownError('unread');
      }
      await change('share', userIds);
    },
    removeMember: (memberId) => change('unshare', [memberId]),
    getSharingUsersPaginated: fetchShareUsersPaginated,
  };
}
