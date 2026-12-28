import { BadRequestError } from '../../../libs/errors/http.errors';

export const SMTP_NOT_CONFIGURED_MESSAGE =
  'Email is not set up for this organization. An admin can set it up in Mail settings.';

interface StoredSmtp {
  host?: unknown;
  port?: unknown;
  fromEmail?: unknown;
  enabled?: unknown;
}

/**
 * One answer for "email is not set up" on every route that sends mail: 400 with
 * `reasonCode: smtp_not_configured`. A prerequisite only an admin can fix, so not
 * 404 (the route exists) and not 409 (the invite form reads 409 as "already members").
 */
export function assertSmtpConfigured<T extends StoredSmtp>(
  smtp: T | null | undefined,
): asserts smtp is T {
  if (!smtp || !smtp.host || !smtp.port || !smtp.fromEmail) {
    throw new BadRequestError(SMTP_NOT_CONFIGURED_MESSAGE, {
      reasonCode: 'smtp_not_configured',
    });
  }
}

/** Whether `assertSmtpReady` would pass. */
export const isSmtpReady = (smtp: StoredSmtp | null | undefined): boolean =>
  Boolean(smtp?.host && smtp.port && smtp.fromEmail && smtp.enabled !== false);

/** As `assertSmtpConfigured`, and refuses with `email_turned_off` when an admin turned sending off. */
export function assertSmtpReady<T extends StoredSmtp>(
  smtp: T | null | undefined,
): asserts smtp is T {
  if (smtp?.enabled === false) {
    throw new BadRequestError(
      'Email is turned off. An admin can turn it on in Mail settings.',
      { reasonCode: 'email_turned_off' },
    );
  }
  assertSmtpConfigured(smtp);
}
