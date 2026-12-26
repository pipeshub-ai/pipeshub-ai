import type {
  ChatTitleReader,
  ChatTitleView,
} from '../../../../modules/agent-harness/ports/chat-titles';
import type {
  MemberProfile,
  OrgMemberProfiles,
} from '../../../../modules/agent-harness/ports/org-members';
import { getConversationRepository } from '../../conversation';
import { oidOf, oidsOf } from '../../pg-util';
import { getUserRepository } from '../../user';
import { inBoundOrgUnit } from '../pg-documents/ambient';
import { displayName } from './mongo';

/**
 * The names an admin page shows for user ids its org's records hold (AUDITUI), through main's user repository: the
 * org's own live users only, so a deleted user, or an id of another org, is not named.
 */
export class PgMemberProfiles implements OrgMemberProfiles {
  async profiles(
    orgId: string,
    userIds: readonly string[],
  ): Promise<Map<string, MemberProfile>> {
    const found = new Map<string, MemberProfile>();
    const ids = [...new Set(oidsOf([...userIds]))];
    if (ids.length === 0 || oidOf(orgId) === undefined) return found;
    const users = await inBoundOrgUnit(orgId, () =>
      getUserRepository().listLiveByIds(orgId, ids),
    );
    for (const user of users) {
      found.set(user._id, {
        name: displayName(user),
        email: user.email,
      });
    }
    return found;
  }
}

/** The titles of an org's chats, plain and agent alike, for an admin page (AUDITUI), through main's conversation repository. */
export class PgChatTitles implements ChatTitleReader {
  constructor(private readonly view?: ChatTitleView) {}

  titles(
    orgId: string,
    sessionIds: readonly string[],
    viewerId?: string,
  ): Promise<Map<string, string>> {
    if (oidOf(orgId) === undefined)
      return Promise.resolve(new Map<string, string>());
    const view = this.view;
    if (viewerId === undefined || view === undefined) {
      return inBoundOrgUnit(orgId, () =>
        getConversationRepository().listTitles(orgId, sessionIds),
      );
    }
    // shortcut: one read per chat; a person's notice or run list names a page of chats at most. Batch if that grows.
    return inBoundOrgUnit(orgId, async () => {
      const found = new Map<string, string>();
      for (const id of new Set(oidsOf([...sessionIds]))) {
        const row = await getConversationRepository().findHarnessSession(
          id,
          orgId,
        );
        if (row && row.session.isDeleted !== true) {
          found.set(id, view(row.session.title, row.session, viewerId) ?? '');
        }
      }
      return found;
    });
  }
}
