import { AsyncResource } from 'node:async_hooks';
import type { Response } from 'express';
import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { userRepositoryEmails } from '../service/registry-email.dispatcher';
import { findOrgAdminUserIds } from '../../user_management/services/user-admin.service';
import type { NotificationEventDefinition } from './notification-event.registry';
import { notify } from './notifier';

export const ORG_DETAILS_CHANGED = 'org.detailsChanged';
export const ORG_DELETED = 'org.deleted';

/** True when the patch holds a value the org does not have yet, so saving the form unchanged tells nobody. */
export function orgDetailsDiffer(
  org: unknown,
  patch: Record<string, unknown>,
): boolean {
  const doc = org as { toObject?: () => Record<string, unknown> };
  const plain = doc.toObject?.() ?? (org as Record<string, unknown>);
  return Object.entries(patch).some(([key, value]) => {
    const current = plain[key];
    if (value !== null && typeof value === 'object') {
      const saved = (current ?? {}) as Record<string, unknown>;
      return Object.entries(value as Record<string, unknown>).some(
        ([field, part]) => saved[field] !== part,
      );
    }
    return current !== value;
  });
}

export interface OrgEventData {
  orgId: string;
  bucket?: number;
}

export const ORG_EVENTS: readonly NotificationEventDefinition<OrgEventData>[] =
  [
    {
      type: ORG_DETAILS_CHANGED,
      severity: 'info',
      title: () => 'Organization details changed',
      message: () => 'An admin changed the details of this organization.',
      dedupeKey: (d) => `${ORG_DETAILS_CHANGED}:${d.orgId}:${d.bucket}`,
      mail: { template: ORG_DETAILS_CHANGED },
    },
    {
      type: ORG_DELETED,
      severity: 'warning',
      title: () => 'Organization deleted',
      message: () => 'An organization you administer was deleted.',
      dedupeKey: (d) => `${ORG_DELETED}:${d.orgId}`,
      mail: { template: ORG_DELETED },
      // Nobody can open the inbox of a deleted organization.
      inbox: false,
    },
  ];

/**
 * Call before deleting an organization: reads its admins' addresses while they can still be read, and mails them if
 * the request then succeeds. Never throws, so a notice can never stop or fail the delete.
 */
export async function mailAdminsWhenDeleted(
  res: Response,
  orgId: unknown,
): Promise<void> {
  try {
    const id = String(orgId);
    // The org being deleted is not always the caller's own.
    const admins = await forEnumeratedOrg(id, 'notify', async () =>
      Promise.all(
        (await findOrgAdminUserIds(id)).map(async (userId) => ({
          userId,
          email: await userRepositoryEmails.findEmail(id, userId),
        })),
      ),
    );
    res.once(
      'finish',
      // Bound so the mail runs in the org context of this call, not of whatever flushes the response.
      AsyncResource.bind(() => {
        if (res.statusCode >= 300) return;
        for (const { userId, email } of admins) {
          if (!email) continue;
          void notify(ORG_DELETED, {
            orgId: id,
            recipientUserIds: [userId],
            data: { orgId: id },
            mailData: { toEmail: email },
          });
        }
      }),
    );
  } catch {
    // The delete goes ahead without the mail.
  }
}
