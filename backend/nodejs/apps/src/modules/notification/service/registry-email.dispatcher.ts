import { Logger } from '../../../libs/services/logger.service';
import { getUserRepository } from '../../../libs/repositories/user';
import { MailProducer } from '../../mail/services/mail.producer';
import { MailEventType } from '../../mail/types/mail-event.types';
import { EmailTemplateType } from '../../mail/middlewares/types';
import { isServiceAccountEmail } from '../../user_management/constants/service-account.constants';
import type {
  EmailDispatchInput,
  INotificationEmailDispatcher,
} from './notification-email.port';

export interface RecipientEmails {
  /** The address of a live user, or null when there is none. */
  findEmail(orgId: string, userId: string): Promise<string | null>;
}

export const userRepositoryEmails: RecipientEmails = {
  async findEmail(orgId, userId) {
    const user = await getUserRepository().getLive(orgId, userId);
    // A disabled account or a service account gets no email.
    const email =
      user && user.isDisabled !== true && user.kind !== 'service'
        ? user.email
        : undefined;
    return typeof email === 'string' && email !== '' ? email : null;
  },
};

export interface RegistryEmailOptions {
  productName?: string;
  fromEmailDomain?: string;
  /** Send only when SMTP is configured; a workspace without mail set up drops the mail quietly. */
  ifSmtpConfigured?: boolean;
}

/**
 * Sends the email of a registry notification. The notification's title and message (put in the email hint by the
 * emitter) are the subject and the body, so a new kind of notification needs no template of its own. Called once per
 * newly stored notification, so a redelivered event is not mailed twice.
 */
export class RegistryEmailDispatcher implements INotificationEmailDispatcher {
  constructor(
    private readonly mailProducer: Pick<MailProducer, 'publishEvent'>,
    private readonly recipients: RecipientEmails,
    private readonly frontendUrl: string,
    private readonly logger: Logger,
    private readonly options: RegistryEmailOptions = { ifSmtpConfigured: true },
  ) {}

  /** Never throws. */
  async dispatch(input: EmailDispatchInput): Promise<boolean | undefined> {
    const orgId = input.orgId;
    const userId = input.assignedTo;
    const intent = input.emailIntent as unknown as Record<string, unknown>;
    try {
      const title = intent['title'];
      const message = intent['message'];
      if (typeof title !== 'string' || typeof message !== 'string') {
        this.logger.warn('Notification email skipped: no title or message', {
          orgId,
          userId,
          type: input.notification?.type,
        });
        return;
      }
      // An address the caller captured before the account was removed: the lookup below skips removed accounts.
      const captured = intent['toEmail'];
      // A service account's address is made up: nothing sent there arrives.
      if (typeof captured === 'string' && isServiceAccountEmail(captured))
        return;
      const email =
        typeof captured === 'string' && captured !== ''
          ? captured
          : await this.recipients.findEmail(orgId, userId);
      if (email === null) {
        this.logger.info(
          'Notification email skipped: recipient not found or has no email',
          {
            orgId,
            userId,
            type: input.notification?.type,
          },
        );
        return;
      }
      const base = this.frontendUrl.replace(/\/+$/, '');
      const link = input.redirectLink;
      const openUrl =
        typeof link === 'string' &&
        link.startsWith('/') &&
        !link.startsWith('//')
          ? `${base}${link}`
          : undefined;
      await this.mailProducer.publishEvent({
        eventType: MailEventType.SendMailEvent,
        timestamp: Date.now(),
        payload: {
          orgId,
          ...(this.options.ifSmtpConfigured && { ifSmtpConfigured: true }),
          mail: {
            orgId,
            emailTemplateType: EmailTemplateType.Notification,
            isAutoEmail: false,
            sendEmailTo: [email],
            subject: title,
            ...(this.options.productName !== undefined && {
              productName: this.options.productName,
            }),
            ...(this.options.fromEmailDomain !== undefined && {
              fromEmailDomain: this.options.fromEmailDomain,
            }),
            templateData: {
              title,
              message,
              ...(openUrl !== undefined && { openUrl }),
            },
          },
        },
      });
    } catch (error) {
      this.logger.error('Notification email dispatch failed', {
        orgId,
        userId,
        type: input.notification?.type,
        error: error instanceof Error ? error.message : String(error),
      });
      return false;
    }
    return true;
  }
}
