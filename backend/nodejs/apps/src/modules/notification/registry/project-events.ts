import type { NotificationEventDefinition } from './notification-event.registry';
import { minuteBucket } from './audiences';
import { notify } from './notifier';

export const PROJECT_MEMBER_ADDED = 'project.memberAdded';
export const PROJECT_MEMBER_REMOVED = 'project.memberRemoved';
export const PROJECT_ARCHIVED = 'project.archived';
export const PROJECT_UNARCHIVED = 'project.unarchived';
export const PROJECT_DELETED = 'project.deleted';

export interface ProjectEventData {
  projectId: string;
  projectName: string;
  /** Minute of the change, so a repeated request is one notice. */
  bucket: number;
}

const key = (type: string) => (d: ProjectEventData) =>
  `${type}:${d.projectId}:${d.bucket}`;

const event = (
  type: string,
  title: string,
  message: (name: string) => string,
  mail = false,
): NotificationEventDefinition<ProjectEventData> => ({
  type,
  severity: 'info',
  title: () => title,
  message: (d) => message(d.projectName),
  dedupeKey: key(type),
  ...(mail ? { mail: { template: type } } : {}),
});

export const PROJECT_EVENTS: readonly NotificationEventDefinition<ProjectEventData>[] =
  [
    event(
      PROJECT_MEMBER_ADDED,
      'Project shared with you',
      (n) => `You now have access to the project "${n}".`,
    ),
    event(
      PROJECT_MEMBER_REMOVED,
      'Project access removed',
      (n) => `You no longer have access to the project "${n}".`,
    ),
    event(
      PROJECT_ARCHIVED,
      'Project archived',
      (n) => `The project "${n}" was archived.`,
    ),
    event(
      PROJECT_UNARCHIVED,
      'Project restored',
      (n) => `The project "${n}" was taken out of the archive.`,
    ),
    event(
      PROJECT_DELETED,
      'Project deleted',
      (n) => `The project "${n}", which was shared with you, was deleted.`,
      true,
    ),
  ];

/** The project's members who are people: a team's members are not listed on the project itself. */
export function projectUserIds(project: {
  members?: ReadonlyArray<{ principalId: unknown; principalType?: string }>;
}): string[] {
  return (project.members ?? [])
    .filter((m) => m.principalType !== 'team')
    .map((m) => String(m.principalId));
}

export function projectTeamIds(project: {
  members?: ReadonlyArray<{ principalId: unknown; principalType?: string }>;
}): string[] {
  return (project.members ?? [])
    .filter((m) => m.principalType === 'team')
    .map((m) => String(m.principalId));
}

/** Tells these users about a change to one project, except the person who made it. Never throws. */
export async function notifyProjectUsers(
  type: string,
  orgId: string,
  project: { _id?: unknown; name?: string },
  userIds: string[],
  actorId: string,
): Promise<void> {
  const recipients = [...new Set(userIds)].filter((id) => id !== actorId);
  if (recipients.length === 0) return;
  await notify(type, {
    orgId,
    recipientUserIds: recipients,
    data: {
      projectId: String(project._id),
      projectName: project.name ?? '',
      bucket: minuteBucket(),
    },
  });
}
