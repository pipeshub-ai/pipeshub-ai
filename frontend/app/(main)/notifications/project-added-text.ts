import type { NotificationListItem } from './api';

/** The type of the notice a person gets when someone adds them to a project. */
export const PROJECT_ADDED_TYPE = 'projectAdded';

/** As `sharedChatText`: a "you were added to a project" notice in the viewer's language, from its payload. */
export function projectAddedText(
  n: NotificationListItem,
  t: (key: string, options?: Record<string, unknown>) => string,
): { title: string; message: string } | null {
  const { adderName, projectName } = n.payload ?? {};
  if (typeof projectName !== 'string' || !projectName.trim()) return null;
  const name = typeof adderName === 'string' && adderName.trim() ? adderName.trim() : t('notifications.chatShared.someone');
  return {
    title: t('notifications.projectAdded.title', { name, project: projectName.trim() }),
    message: t('notifications.projectAdded.body'),
  };
}
