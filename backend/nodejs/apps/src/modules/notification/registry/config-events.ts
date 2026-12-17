import { minuteBucket, otherOrgAdminIds } from './audiences';
import { notify } from './notifier';

export interface ConfigEventData {
  orgId: string;
  /** Minute of the change, so a burst of edits is one notice. */
  bucket: number;
}

/** Tells the other admins of the org that this admin changed a setting. Never throws. */
export async function notifyConfigChanged(
  type: string,
  orgId: string | undefined,
  actorId: string | undefined,
  extra: Record<string, unknown> = {},
): Promise<void> {
  try {
    if (!orgId) return;
    // Whoever the change is about has a notice of their own, even when it just made them an admin.
    const admins = (await otherOrgAdminIds(orgId, actorId ?? '')).filter(
      (id) => id !== extra['subjectId'],
    );
    if (admins.length === 0) return;
    await notify(type, {
      orgId,
      recipientUserIds: admins,
      data: { orgId, bucket: minuteBucket(), ...extra },
    });
  } catch {
    // A notice never changes the result of the setting change.
  }
}
