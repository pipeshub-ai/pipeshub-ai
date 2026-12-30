import type { NotificationEventDefinition } from './notification-event.registry';
import { minuteBucket } from './audiences';
import { notify } from './notifier';
import { getGroupRepository } from '../../../libs/repositories/group';

export const GROUP_MEMBER_ADDED = 'group.memberAdded';
export const GROUP_MEMBER_REMOVED = 'group.memberRemoved';
export const GROUP_DELETED = 'group.deleted';

export interface GroupEventData {
  groupId: string;
  groupName: string;
  /** Minute of the change, so a repeated request is one notice. */
  bucket: number;
}

const key = (type: string) => (d: GroupEventData) =>
  `${type}:${d.groupId}:${d.bucket}`;

/** Members of a user group are told about changes to it. */
export const GROUP_EVENTS: readonly NotificationEventDefinition<GroupEventData>[] =
  [
    {
      type: GROUP_MEMBER_ADDED,
      severity: 'info',
      title: (d) => `You were added to ${d.groupName}`,
      message: (d) => `An admin added you to the group "${d.groupName}".`,
      dedupeKey: key(GROUP_MEMBER_ADDED),
    },
    {
      type: GROUP_MEMBER_REMOVED,
      severity: 'warning',
      title: (d) => `You were removed from ${d.groupName}`,
      message: (d) => `An admin removed you from the group "${d.groupName}".`,
      dedupeKey: key(GROUP_MEMBER_REMOVED),
    },
    {
      type: GROUP_DELETED,
      severity: 'warning',
      title: (d) => `${d.groupName} was deleted`,
      message: (d) =>
        `An admin deleted the group "${d.groupName}", which you were a member of.`,
      dedupeKey: key(GROUP_DELETED),
    },
  ];

/** Tells these users about a change to one group, except the admin who made it. Never throws. */
export async function notifyGroupUsers(
  type: string,
  orgId: string,
  userIds: unknown[],
  group: { id: unknown; name: string },
  actorId?: string,
): Promise<void> {
  const recipients = [...new Set(userIds.map(String))].filter(
    (id) => id !== actorId,
  );
  if (recipients.length === 0) return;
  await notify(type, {
    orgId,
    recipientUserIds: recipients,
    data: {
      groupId: String(group.id),
      groupName: group.name,
      bucket: minuteBucket(),
    },
  });
}

export interface GroupBeforeChange {
  id: string;
  name: string;
  users: string[];
}

/** These groups and who is in them, read before a membership change. Never throws: a failed read tells nobody. */
export async function groupsBeforeChange(
  orgId: string,
  groupIds: string[],
): Promise<GroupBeforeChange[]> {
  try {
    const groups = getGroupRepository();
    const found: GroupBeforeChange[] = [];
    for (const groupId of groupIds) {
      const group = await groups.getLive(orgId, groupId);
      if (group)
        found.push({
          id: group._id,
          name: group.name,
          users: group.users.map(String),
        });
    }
    return found;
  } catch {
    return [];
  }
}

/** One notice per group to the users the request really added to it or removed from it. */
export async function notifyGroupMembership(
  type: string,
  orgId: string,
  before: GroupBeforeChange[],
  userIds: string[],
  actorId?: string,
): Promise<void> {
  const adding = type === GROUP_MEMBER_ADDED;
  for (const group of before) {
    const members = new Set(group.users);
    const changed = userIds.filter((id) => members.has(id) !== adding);
    await notifyGroupUsers(type, orgId, changed, group, actorId);
  }
}
