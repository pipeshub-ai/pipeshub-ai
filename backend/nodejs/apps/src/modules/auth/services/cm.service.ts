import axios, { AxiosError } from 'axios';
import { injectable } from 'inversify';
import { InternalServerError } from '../../../libs/errors/http.errors';
import { HttpError } from '../../../libs/errors/http.errors';
import { withCause } from '../../../libs/errors/base.error';
import {
  keepDeliberateWording,
  markClientSafe,
  serverFailureMessage,
} from '../../../libs/errors/reader-friendly';
import { generateFetchConfigAuthToken } from '../utils/generateAuthToken';

/** A read that is never answered must end: callers can be holding the turn of a sign-in change. */
export const CONFIG_READ_TIMEOUT_MS = 10_000;

interface ConfigManagerResponse {
  statusCode: number;
  data: any;
}

export const GOOGLE_AUTH_CONFIG_PATH =
  'api/v1/configurationManager/internal/authConfig/google';
export const MICROSOFT_AUTH_CONFIG_PATH =
  'api/v1/configurationManager/internal/authConfig/microsoft';
export const SSO_AUTH_CONFIG_PATH =
  'api/v1/configurationManager/internal/authConfig/sso';

@injectable()
export class ConfigurationManagerService {
  constructor() {}

  async getConfig(
    cmBackendUrl: string,
    configUrlPath: string,
    user: Record<string, any>,
    scopedJwtSecret: string,
  ): Promise<ConfigManagerResponse> {
    try {
      const config = {
        method: 'get' as const,
        url: `${cmBackendUrl}/${configUrlPath}`,
        headers: {
          Authorization: `Bearer ${await generateFetchConfigAuthToken(user, scopedJwtSecret)}`,
          'Content-Type': 'application/json',
        },
        timeout: CONFIG_READ_TIMEOUT_MS,
      };

      const response = await axios(config);
      return { statusCode: 200, data: response.data };
    } catch (error) {
      if (axios.isAxiosError(error)) {
        throw new AxiosError(
          error.response?.data?.message || 'Error getting config',
          error.code,
          error.config,
          error.request,
          error.response,
        );
      }
      if (error instanceof HttpError) throw keepDeliberateWording(error);
      // The error middleware logs it once, with this cause.
      throw withCause(
        markClientSafe(
          new InternalServerError(serverFailureMessage('read that setting')),
        ),
        error,
      );
    }
  }
}
