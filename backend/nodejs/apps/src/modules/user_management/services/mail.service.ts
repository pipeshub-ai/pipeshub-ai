import axios from 'axios';
import { injectable, inject } from 'inversify';
import { Logger } from '../../../libs/services/logger.service';
import {
  BadGatewayError,
  BadRequestError,
  GatewayTimeoutError,
  HttpError,
  InternalServerError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import {
  isReaderWritten,
  markClientSafe,
  serverFailureMessage,
} from '../../../libs/errors/reader-friendly';
import { AppConfig } from '../../tokens_manager/config/config';
import { MailProducer } from '../../mail/services/mail.producer';
import {
  MailEventType,
  PasswordResetLinkTarget,
} from '../../mail/types/mail-event.types';
import { MailBody } from '../../mail/middlewares/types';
import { newAccountPasswordLink } from '../../../libs/utils/createJwt';
interface SendMailParams {
  emailTemplateType: string;
  initiator: { orgId?: string; jwtAuthToken: string };
  usersMails: string[];
  subject: string;
  templateData?: Record<string, any>;
  fromEmailDomain?: string;
  attachedDocuments?: any[];
  ccEmails?: string[];
  deliverAsync?: boolean;
  /** Fills `templateData.link` with a set-password link, minted at send time. */
  passwordResetLinkFor?: PasswordResetLinkTarget;
  /** Queued only: an org without SMTP skips the mail quietly instead of reporting a failed send. */
  ifSmtpConfigured?: boolean;
}

const SEND_MAIL_TIMEOUT_MS = 30_000;

interface SendMailResponse {
  statusCode: number;
  data: any;
}

// The mail service's own failure statuses, kept: a 503 or 504 is worth retrying, a 502 is the SMTP server's fault.
const MAIL_SERVICE_FAILURES: Partial<Record<number, typeof BadGatewayError>> = {
  502: BadGatewayError,
  503: ServiceUnavailableError,
  504: GatewayTimeoutError,
};

/**
 * The error to raise when a send failed. The mail route's own wording is kept
 * when it names a fault the reader can act on (such as wrong SMTP credentials);
 * anything else becomes the generic line for `operation`, with the mail
 * service's 502, 503 or 504 kept, else a 500.
 */
export function mailFailureError(
  result: SendMailResponse,
  operation: string,
): HttpError {
  if (typeof result.data === 'string' && isReaderWritten(result.data)) {
    return markClientSafe(new BadGatewayError(result.data));
  }
  const Failure =
    MAIL_SERVICE_FAILURES[result.statusCode] ?? InternalServerError;
  return markClientSafe(new Failure(serverFailureMessage(operation)));
}

@injectable()
export class MailService {
  constructor(
    @inject('AppConfig') private userConfig: AppConfig,
    @inject('Logger') private logger: Logger,
    @inject(MailProducer) private readonly mailProducer: MailProducer,
  ) {}

  async sendMail({
    emailTemplateType,
    initiator,
    usersMails,
    subject,
    templateData,
    fromEmailDomain,
    attachedDocuments,
    ccEmails,
    deliverAsync,
    passwordResetLinkFor,
    ifSmtpConfigured,
  }: SendMailParams): Promise<SendMailResponse> {
    try {
      this.logger.debug('sending mail ...');

      if (!usersMails?.length) throw new BadRequestError('usersMails is empty');
      if (!subject) throw new BadRequestError('subject is empty');
      if (!emailTemplateType)
        throw new BadRequestError('emailTemplateType is empty');

      const data: MailBody = {
        productName: 'PIP',
        emailTemplateType,
        isAutoEmail: false,
        fromEmailDomain: fromEmailDomain || 'noreply@contextualml.com',
        sendEmailTo: usersMails,
        subject,
        templateData,
      };

      if (attachedDocuments) {
        data.attachments = attachedDocuments;
      }

      if (ccEmails) {
        data.sendCcTo = ccEmails;
      }
      if (initiator.orgId) {
        data.orgId = initiator.orgId;
      }

      if (deliverAsync) {
        // 200 here means "accepted for delivery", not "sent" — MailConsumer
        // notifies admins if delivery ultimately fails.
        await this.mailProducer.publishEvent({
          eventType: MailEventType.SendMailEvent,
          timestamp: Date.now(),
          payload: {
            mail: data,
            orgId: initiator.orgId,
            passwordResetLinkFor,
            ...(ifSmtpConfigured && { ifSmtpConfigured }),
          },
        });
        return {
          statusCode: 200,
          data: { message: 'Email queued for delivery', queued: true },
        };
      }

      if (passwordResetLinkFor) {
        data.templateData = {
          ...data.templateData,
          link: newAccountPasswordLink(
            this.userConfig.frontendUrl,
            passwordResetLinkFor.email,
            passwordResetLinkFor.userId,
            passwordResetLinkFor.orgId,
            this.userConfig.scopedJwtSecret,
          ),
        };
      }

      const config = {
        method: 'post' as const,
        url: `${this.userConfig.communicationBackend}/api/v1/mail/emails/sendEmail`,
        headers: {
          Authorization: `Bearer ${initiator.jwtAuthToken}`,
          'Content-Type': 'application/json',
        },
        data,
        timeout: SEND_MAIL_TIMEOUT_MS,
      };
      const response = await axios.request(config);
      return { statusCode: 200, data: response.data };
    } catch (error: any) {
      this.logger.error('Error sending mail', { error });
      return {
        statusCode: error?.response?.status || 500,
        data:
          error?.response?.data?.error?.message ||
          error?.response?.data?.message ||
          error?.message ||
          'Error sending mail.',
      };
    }
  }
}
