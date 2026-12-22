import type { NotificationEventDefinition } from './notification-event.registry';
import { minuteBucket, otherOrgAdminIds } from './audiences';
import { notify } from './notifier';

export const CONFIG_WEB_SEARCH_CHANGED = 'config.webSearchChanged';
export const CONFIG_STORAGE_CHANGED = 'config.storageChanged';
export const CONFIG_SMTP_CHANGED = 'config.smtpChanged';
export const CONFIG_SMTP_OFF = 'config.smtpOff';
export const CONFIG_SSO_CHANGED = 'config.ssoChanged';
export const CONFIG_PLATFORM_FLAGS_CHANGED = 'config.platformFlagsChanged';
export const CONFIG_AUTH_METHOD_CHANGED = 'config.authMethodChanged';
export const CONFIG_AI_MODELS_CHANGED = 'config.aiModelsChanged';
export const CONFIG_SERVICE_ACCOUNT_CHANGED = 'config.serviceAccountChanged';

export interface ConfigEventData {
  orgId: string;
  /** Minute of the change, so a burst of edits is one notice. */
  bucket: number;
}

const key = (type: string) => (d: ConfigEventData) =>
  `${type}:${d.orgId}:${d.bucket}`;

/** Org admins are told when another admin changes an org-wide setting. */
export const CONFIG_EVENTS: readonly NotificationEventDefinition<ConfigEventData>[] =
  [
    {
      type: CONFIG_WEB_SEARCH_CHANGED,
      severity: 'info',
      title: () => 'Web search settings changed',
      message: () =>
        'An admin changed the web search providers or settings of this workspace.',
      dedupeKey: key(CONFIG_WEB_SEARCH_CHANGED),
    },
    {
      type: CONFIG_STORAGE_CHANGED,
      severity: 'warning',
      title: () => 'Storage settings changed',
      message: () => 'An admin changed where this workspace stores its files.',
      dedupeKey: key(CONFIG_STORAGE_CHANGED),
      mail: { template: CONFIG_STORAGE_CHANGED },
    },
    {
      type: CONFIG_SMTP_CHANGED,
      severity: 'info',
      title: () => 'Mail settings changed',
      message: () =>
        'An admin changed or turned on the mail (SMTP) settings of this workspace.',
      dedupeKey: key(CONFIG_SMTP_CHANGED),
    },
    {
      type: CONFIG_SMTP_OFF,
      severity: 'warning',
      title: () => 'Mail settings were turned off',
      message: () =>
        'The mail (SMTP) settings of this workspace were deleted or turned off, so it can no longer send email.',
      dedupeKey: key(CONFIG_SMTP_OFF),
    },
    {
      type: CONFIG_SSO_CHANGED,
      severity: 'warning',
      title: () => 'Single sign-on settings changed',
      message: () =>
        'An admin changed a single sign-on provider of this workspace.',
      dedupeKey: key(CONFIG_SSO_CHANGED),
      mail: { template: CONFIG_SSO_CHANGED },
    },
    {
      type: CONFIG_PLATFORM_FLAGS_CHANGED,
      severity: 'info',
      title: () => 'Workspace feature settings changed',
      message: () => 'An admin changed the feature settings of this workspace.',
      dedupeKey: key(CONFIG_PLATFORM_FLAGS_CHANGED),
    },
    {
      type: CONFIG_AUTH_METHOD_CHANGED,
      severity: 'warning',
      title: () => 'Sign-in method changed',
      message: () => 'An admin changed how members of this workspace sign in.',
      dedupeKey: key(CONFIG_AUTH_METHOD_CHANGED),
      mail: { template: CONFIG_AUTH_METHOD_CHANGED },
    },
    {
      type: CONFIG_AI_MODELS_CHANGED,
      severity: 'info',
      title: () => 'AI model settings changed',
      message: () =>
        'An admin changed the AI model providers or the default model of this workspace.',
      dedupeKey: key(CONFIG_AI_MODELS_CHANGED),
    },
  ];

export interface ServiceAccountEventData extends ConfigEventData {
  name: string;
  change: 'created' | 'updated' | 'enabled' | 'disabled' | 'deleted';
}

/** The other admins are told when an admin adds, changes or deletes a service account. */
export const SERVICE_ACCOUNT_EVENT: NotificationEventDefinition<ServiceAccountEventData> =
  {
    type: CONFIG_SERVICE_ACCOUNT_CHANGED,
    severity: 'info',
    title: (d) => `Service account ${d.change}`,
    message: (d) =>
      `An admin ${d.change} the service account ${d.name || 'without a name'}.`,
    dedupeKey: (d) =>
      `${CONFIG_SERVICE_ACCOUNT_CHANGED}:${d.orgId}:${d.name}:${d.change}:${d.bucket}`,
  };

/** Tells the other admins of the org that this admin changed a setting. Never throws. */
/** The acting user of a request whose `user` the types say is always there. */
export const actorOf = (req: {
  user?: { userId?: string };
}): string | undefined => req.user?.userId;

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
