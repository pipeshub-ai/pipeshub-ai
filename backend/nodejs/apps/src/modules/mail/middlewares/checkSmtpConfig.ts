import { NextFunction, Response } from 'express';
import {
  InternalServerError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { assertSmtpConfigured } from '../utils/smtp-configured';

import { ContainerRequest } from '../../auth/middlewares/types';
import { SmtpConfig } from './types';
import {
  MailSenderService,
  SmtpSettingsUnreadableError,
} from '../services/mail.sender.service';

export const smtpConfigChecker = async (
  req: ContainerRequest,
  _res: Response,
  next: NextFunction,
): Promise<void> => {
  try {
    const container = req.container;
    if (!container) {
      // Our wiring, not something the caller asked for that is missing.
      throw new InternalServerError('Mail container not found');
    }
    // Not AppConfig: this replica may have missed the reload after email was turned on.
    let smtp: SmtpConfig | null;
    try {
      smtp = await container
        .get<MailSenderService>(MailSenderService)
        .getSmtpConfig();
    } catch (error) {
      // The settings may well exist; the caller should retry, not be told to set them up.
      throw error instanceof SmtpSettingsUnreadableError
        ? new ServiceUnavailableError(error.message)
        : error;
    }

    assertSmtpConfigured(smtp);
    next();
  } catch (error) {
    next(error);
  }
};
