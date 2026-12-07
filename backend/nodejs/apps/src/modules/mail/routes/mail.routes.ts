import { Router, Response, NextFunction } from 'express';

import { attachContainerMiddleware } from '../../auth/middlewares/attachContainer.middleware';
import { Container } from 'inversify';
import { MailController } from '../controller/mail.controller';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { AuthenticatedServiceRequest } from '../../../libs/middlewares/types';
import { smtpConfigChecker } from '../middlewares/checkSmtpConfig';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { AppConfig, loadAppConfig } from '../../tokens_manager/config/config';
import { MailSenderService } from '../services/mail.sender.service';
export { smtpConfigSchema } from '../../configuration_manager/validator/validators';
export function createMailServiceRouter(container: Container) {
  const router = Router();
  router.use(attachContainerMiddleware(container));
  let mailController = container.get<MailController>('MailController');
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  router.post(
    '/emails/sendEmail',
    // Auth first: an unauthenticated caller learns nothing about the org's mail setup.
    authMiddleware.scopedTokenValidator(TokenScopes.SEND_MAIL),
    smtpConfigChecker,
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        await mailController.sendMail(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/updateSmtpConfig',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    async (
      _req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const updatedConfig: AppConfig = await loadAppConfig();

        container
          .rebind<AppConfig>('AppConfig')
          .toDynamicValue(() => updatedConfig);

        container
          .rebind<MailController>('MailController')
          .toDynamicValue(() => {
            return new MailController(
              updatedConfig,
              container.get('Logger'),
              container.get<MailSenderService>(MailSenderService),
            );
          });
        mailController = container.get<MailController>('MailController');

        res.status(200).json({
          message: 'SMTP configuration updated successfully',
        });
        return;
      } catch (error) {
        next(error);
      }
    },
  );
  return router;
}
