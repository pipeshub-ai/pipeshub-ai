// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import type { TFunction } from 'i18next';
import { ShareFeedbackShownError, type ShareAdapter, type SharedMember } from '@/app/components/share/types';
import { fetchShareUsersPaginated } from '@/app/components/share/utils';
import { toast } from '@/lib/store/toast-store';
import { useUserStore } from '@/lib/store/user-store';
import { DashboardsApi } from '@/app/(main)/dashboards/api';
import { WordsShared } from './components/words-shared';
import { reasonOf } from '@/app/(main)/dashboards/sharing-words';
import { allDescribed } from '@/app/(main)/dashboards/tile-words';
import type { OwnDashboard, SharingState } from '@/app/(main)/dashboards/types';

/** What the server's refusal means for the person, in the page's own words. */
const REFUSALS: Record<string, string> = {
  version_changed: 'dashboards.share.changed',
  newer_version: 'dashboards.page.newer',
  too_many_readers: 'dashboards.share.tooMany',
  not_members: 'dashboards.share.notMembers',
  sharing_not_licensed: 'dashboards.share.notLicensed',
};

/** Who reads a dashboard, as the server said last. Kept apart from the adapter, which is made anew in another language. */
export interface LatestSharing {
  now: () => SharingState;
  set: (state: SharingState) => void;
}

export function latestSharing(state: SharingState): LatestSharing {
  return {
    now: () => state,
    set: (next) => {
      state = next;
    },
  };
}

/**
 * Shares one dashboard, to be read only. `shown` is the version whose words stand in the panel: the server refuses to share any
 * other one. `onChanged` gets the readers after each change, and `onOutdated` is called when the words on the page are old.
 */
export function createDashboardShareAdapter(
  shown: OwnDashboard,
  t: TFunction,
  { onChanged, onOutdated, latest = latestSharing(shown) }: { onChanged: (state: SharingState) => void; onOutdated: () => void; latest?: LatestSharing },
): ShareAdapter {
  // Nobody can be told what they will read of a dashboard this release cannot read.
  const isReadable = shown.definition !== null;
  const isAvailable = latest.now().sharingAvailable;
  const keep = (state: SharingState): void => {
    latest.set(state);
    onChanged(state);
  };
  const change = async (act: 'share' | 'unshare', people: string[]): Promise<void> => {
    let state: SharingState;
    try {
      state = await DashboardsApi[act](shown.id, { version: shown.version, shareRevision: latest.now().shareRevision, people });
    } catch (error) {
      const reason = reasonOf(error);
      const text = REFUSALS[reason];
      if (text) toast.error(t(text));
      else if (act === 'share') toast.error(t('shareSidebar.shareFailed'), { description: t('shareSidebar.shareError') });
      else toast.error(t('shareSidebar.revokeFailed'), { description: t('shareSidebar.revokeError') });
      // Not found: it is deleted or somebody else's by now, and what stands on the page goes at once.
      if (reason === 'version_changed' || reason === 'newer_version' || (error as { statusCode?: number } | undefined)?.statusCode === 404) onOutdated();
      if (reason === 'sharing_not_licensed') keep({ ...latest.now(), sharingAvailable: false });
      throw new ShareFeedbackShownError(reason);
    }
    keep({ readers: latest.now().readers, ...state });
    // Saved, but the server could not say who reads it now.
    if (!state.readers) onOutdated();
  };
  return {
    entityType: 'dashboard',
    entityId: shown.id,
    entityName: shown.definition?.title,
    sidebarTitle: t('dashboards.share.title'),
    supportsRoles: false,
    supportsTeams: false,
    // Without a licence for it nobody can be added; whoever is on the list can still be taken off.
    canAdd: isAvailable && isReadable,
    notice: t(!isAvailable ? 'dashboards.share.notLicensed' : isReadable ? 'dashboards.share.notice' : 'dashboards.page.newer'),
    details: isAvailable && isReadable ? <WordsShared dashboard={shown} /> : null,

    async getSharedMembers(): Promise<SharedMember[]> {
      const me = useUserStore.getState().profile;
      const row = (id: string, name: string, isOwner: boolean): SharedMember => ({
        id, name, type: 'user', role: isOwner ? 'OWNER' : 'READER', isOwner, isCurrentUser: isOwner,
      });
      return [
        ...(me ? [row(me.userId, me.fullName || me.email || '', true)] : []),
        ...(latest.now().readers ?? []).map((reader) => row(reader.id, reader.name ?? t('dashboards.share.left'), false)),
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
