import { NextFunction, Request, Response } from 'express';
import {
  BadGatewayError,
  BadRequestError,
  GatewayTimeoutError,
  InternalServerError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import {
  markClientSafe,
  serverFailureMessage,
} from '../../../libs/errors/reader-friendly';
import type { ErrorClass } from '../../../libs/utils/error-class';
import { MailBody, SmtpConfig } from '../middlewares/types';
import { inject, injectable } from 'inversify';
import { Logger } from '../../../libs/services/logger.service';
import { AppConfig } from '../../tokens_manager/config/config';
import { getEmailContent } from '../utils/email-content';
import { assertSmtpConfigured } from '../utils/smtp-configured';
import {
  MailSenderService,
  SMTP_SYNC_SEND_DEADLINE_MS,
  SmtpSettingsUnreadableError,
} from '../services/mail.sender.service';
import { SMTP_PROBLEM_MESSAGES } from '../types/mail-event.types';

/**
 * A send the SMTP server failed answers the status the failure names: a refused message or a server error 502, a lost
 * connection 503, a mail that may have been taken all the same 504 (the deadline, or a connection lost after the message
 * was handed over: not to be sent again); the request's one line classes it by that status. Our own failures (an unknown
 * template, our sender or login refused) are not here: they stay a 500 `internal`, with the stack.
 */
const UPSTREAM_FAILURES: Partial<
  Record<ErrorClass, typeof BadGatewayError | typeof ServiceUnavailableError>
> = {
  bad_request: BadGatewayError,
  upstream_5xx: BadGatewayError,
  unavailable: ServiceUnavailableError,
  timeout: GatewayTimeoutError,
};

@injectable()
export class MailController {
  constructor(
    // Kept for the constructor's shape; SMTP comes from the sender, which reads the stored copy.
    @inject('AppConfig') _config: AppConfig,
    // Kept for the constructor's shape; the error middleware logs a failed send once.
    @inject('Logger') _logger: Logger,
    @inject(MailSenderService) private readonly sender: MailSenderService,
  ) {}

  async sendMail(
    req: Request,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    let result;
    try {
      const body = req.body;
      let smtp: SmtpConfig | null;
      try {
        smtp = await this.sender.getSmtpConfig();
      } catch (error) {
        // The settings may well exist; the caller should retry, not be told to set them up.
        throw error instanceof SmtpSettingsUnreadableError
          ? new ServiceUnavailableError(error.message)
          : error;
      }
      assertSmtpConfigured(smtp);
      result = await this.emailSender(body, smtp);
      // A 5xx would have the caller retry a request that can only fail the same way.
      if (!result.status && result.invalidTemplateData) {
        throw new BadRequestError(
          typeof result.data === 'string'
            ? result.data
            : 'The email template could not be rendered',
        );
      }
      if (!result.status) {
        // Not logged here: the error middleware writes the request's one line. `data` (the server's reply) quotes the
        // recipient, so it never reaches a log.
        // A bad SMTP setup is the admin's to fix; saying so beats "something went wrong".
        const Failure = result.mayHaveBeenTaken
          ? GatewayTimeoutError
          : ((result.errorClass
              ? UPSTREAM_FAILURES[result.errorClass]
              : undefined) ?? InternalServerError);
        throw markClientSafe(
          result.problem
            ? new BadGatewayError(SMTP_PROBLEM_MESSAGES[result.problem])
            : new Failure(serverFailureMessage('send that email')),
        );
      }
      res.status(200).json({
        data: result,
      });
    } catch (error) {
      next(error);
    }
  }

  getEmailContent(
    emailTemplateType: string,
    templateData: Record<string, any>,
  ) {
    return getEmailContent(emailTemplateType, templateData);
  }

  /** Kept so the direct HTTP route keeps its existing contract. */
  async emailSender(bodyData: MailBody, smtpConfig: SmtpConfig) {
    // Must fail before the HTTP caller waiting on this route times out.
    const result = await this.sender.send(
      bodyData,
      smtpConfig,
      SMTP_SYNC_SEND_DEADLINE_MS,
    );
    return result.status === 'sent'
      ? { status: true, data: 'Email sent' }
      : {
          status: false,
          data: result.error,
          errorClass: result.errorClass,
          mayHaveBeenTaken: result.status === 'indeterminate',
          problem: 'problem' in result ? result.problem : undefined,
          invalidTemplateData:
            'invalidTemplateData' in result
              ? result.invalidTemplateData === true
              : false,
        };
  }
}
