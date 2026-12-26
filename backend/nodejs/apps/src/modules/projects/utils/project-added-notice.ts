import { Logger } from '../../../libs/services/logger.service';
import {
  getNotificationRepository,
  type NewNotification,
} from '../../../libs/repositories/notification';
import { getUserRepository } from '../../../libs/repositories/user';
import { NotificationContainer } from '../../notification/container/notification.container';
import { displayNameOf } from '../../user_management/services/user-directory.service';
import type { ProjectDto } from '../types/project.interfaces';

const logger = Logger.getInstance({ service: 'Project Added Notices' });

export const PROJECT_ADDED_NOTIFICATION_TYPE = 'projectAdded';

/** Where the notice opens the project, in its own workspace for someone who is in several. */
const projectLink = (projectId: string, orgId: string): string =>
  `/chat/?${new URLSearchParams({ projectId, orgId }).toString()}`;

/**
 * Puts "X added you to the project Y" in the inbox of each person a member change newly added, and pushes it to any open
 * session. Not for a new role or a member saved again, nor for whoever made the change; a team's people are not told, as
 * the change names the team. Never throws: the members are already saved.
 */
export const notifyAddedToProject = async (
  before: Pick<ProjectDto, 'members'>,
  after: ProjectDto,
  addedBy: string,
): Promise<void> => {
  const known = new Set(
    before.members.map((m) => `${m.principalType}:${m.principalId}`),
  );
  const added = after.members.filter(
    (m) =>
      m.principalType === 'user' &&
      m.principalId !== addedBy &&
      !known.has(`user:${m.principalId}`),
  );
  if (added.length === 0) return;
  const { _id: projectId, orgId, name: projectName } = after;
  try {
    const adder = await getUserRepository().getAny(orgId, addedBy);
    const adderName = (adder && displayNameOf(adder)) || undefined;
    const { inserted, refused } = await getNotificationRepository().insertNew(
      added.map((m): NewNotification => ({
        orgId,
        assignedTo: m.principalId,
        type: PROJECT_ADDED_NOTIFICATION_TYPE,
        // The inbox shows these in the viewer's language, from the payload; title and message are the English fallback.
        title: `${adderName ?? 'A colleague'} added you to the project ${projectName}`,
        message: 'You can now open its chats and files.',
        severity: 'info',
        status: 'unread',
        originService: 'AI Service',
        redirectLink: projectLink(projectId, orgId),
        payload: {
          projectId,
          projectName,
          addedBy,
          ...(adderName !== undefined && { adderName }),
        },
        // One per add: two requests that both saw the same person as new store one notice.
        dedupeKey: `${PROJECT_ADDED_NOTIFICATION_TYPE}:${projectId}:${String(new Date(m.addedAt).getTime())}`,
        isDeleted: false,
      })),
    );
    if (refused.length > 0) {
      logger.warn('Some project notices were not stored', {
        project_id: projectId,
        refused_count: refused.length,
      });
    }
    const sockets = NotificationContainer.getNotificationService();
    for (const saved of inserted) {
      sockets?.sendToUser(saved.assignedTo, 'newNotification', saved);
    }
  } catch (error: unknown) {
    logger.warn('Telling people they were added to a project failed', {
      project_id: projectId,
      error_type: error instanceof Error ? error.name : typeof error,
    });
  }
};
