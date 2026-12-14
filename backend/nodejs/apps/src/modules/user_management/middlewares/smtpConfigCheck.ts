import { Response, NextFunction } from 'express';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import {
  BadRequestError,
  InternalServerError,
  UnauthorizedError,
} from '../../../libs/errors/http.errors';
import { handleBackendError } from '../../../libs/errors/backend-error';
import {
  markClientSafe,
  serverFailureMessage,
} from '../../../libs/errors/reader-friendly';
import {
  ConfigurationManagerCommandOptions,
  ConfigurationManagerServiceCommand,
} from '../../../libs/commands/configuration_manager/cm.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { fetchConfigJwtGenerator } from '../../../libs/utils/createJwt';
import { mailConfigInternalUrl } from '../constants/constants';
import { assertSmtpConfigured } from '../../mail/utils/smtp-configured';

export const smtpConfigCheck =
  (cmBackend: string, scopedJwtSecret: string) =>
  async (
    req: AuthenticatedUserRequest,
    _res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;
      if (!userId || !orgId) {
        throw new UnauthorizedError('User not authenticated');
      }

      // FETCH_CONFIG scoped token — do not forward the caller's user JWT.
      // GET /smtpConfig is admin-only; members inviting others would fail that path.
      const authToken = fetchConfigJwtGenerator(
        userId,
        orgId,
        scopedJwtSecret,
      );

      const configurationManagerCommandOptions: ConfigurationManagerCommandOptions =
        {
          uri: `${cmBackend}/${mailConfigInternalUrl}`,
          method: HttpMethod.GET,
          headers: {
            Authorization: `Bearer ${authToken}`,
          },
        };
      const getCredentialsCommand = new ConfigurationManagerServiceCommand(
        configurationManagerCommandOptions,
      );
      const response = await getCredentialsCommand.execute();
      if (
        !response ||
        typeof response !== 'object' ||
        typeof response.statusCode !== 'number'
      ) {
        throw markClientSafe(
          new InternalServerError(serverFailureMessage('check the email settings')),
        );
      }
      if (response.statusCode !== 200) {
        // The call carries a token Node minted, so a 401/403 is our fault (502), not the caller's session.
        throw handleBackendError(response, 'check the email settings', {
          credential: 'service',
        });
      }
      const credentialsData = response.data;
      if ((credentialsData as { enabled?: unknown } | null)?.enabled === false) {
        throw new BadRequestError(
          'Email is turned off. An admin can turn it on in Mail settings.',
          { reasonCode: 'email_turned_off' },
        );
      }
      assertSmtpConfigured(credentialsData);
      next();
    } catch (error) {
      next(error);
    }
  };
