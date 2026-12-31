import axios, { AxiosError } from 'axios';
import { inject, injectable } from 'inversify';
import {
  InternalServerError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { HttpError } from '../../../libs/errors/http.errors';
import { withCause } from '../../../libs/errors/base.error';
import {
  keepDeliberateWording,
  markClientSafe,
  serverFailureMessage,
} from '../../../libs/errors/reader-friendly';
import { AppConfig } from '../../tokens_manager/config/config';
import { CHECK_FAILED } from '../utils/signInMethodsThatWork';

const ADMIN_CHECK_TIMEOUT_MS = 10_000;

@injectable()
export class IamService {
  constructor(@inject('AppConfig') private authConfig: AppConfig) {}
  async createOrg(orgData: any, authServiceToken: string) {
    try {
      const config = {
        method: 'post',
        url: `${this.authConfig.iamBackend}/api/v1/orgs/`,
        headers: {
          Authorization: `Bearer ${authServiceToken}`,
          'Content-Type': 'application/json',
        },
        data: {
          contactEmail: orgData.contactEmail,
          registeredName: orgData.registeredName,
          adminFullName: orgData.adminFullName,
          sendEmail: orgData.sendEmail,
        },
      };

      const response = await axios(config);
      return { statusCode: response.status, data: response.data };
    } catch (error) {
      if (axios.isAxiosError(error)) {
        throw new AxiosError(
          error.response?.data?.message || 'Failed to create organization',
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
          new InternalServerError(
            serverFailureMessage('create the organisation'),
          ),
        ),
        error,
      );
    }
  }

  //Create a new user via IAM backend
  async createUser(userData: any, authServiceToken: string) {
    try {
      const config = {
        method: 'post',
        url: `${this.authConfig.iamBackend}/api/v1/users/`,
        headers: {
          Authorization: `Bearer ${authServiceToken}`,
          'Content-Type': 'application/json',
        },
        data: { ...userData },
      };

      const response = await axios(config);
      return { statusCode: response.status, data: response.data };
    } catch (error) {
      if (axios.isAxiosError(error)) {
        throw new AxiosError(
          error.response?.data?.message || 'Failed to create user',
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
          new InternalServerError(serverFailureMessage('create the account')),
        ),
        error,
      );
    }
  }

  async getUserByEmail(
    email: string,
    authServiceToken: string,
    // eslint-disable-next-line @typescript-eslint/no-explicit-any -- each caller reads the fields it needs
  ): Promise<{ statusCode: number; data: Record<string, any> }> {
    try {
      const config = {
        method: 'get',
        url: `${this.authConfig.iamBackend}/api/v1/users/email/exists`,
        headers: {
          Authorization: `Bearer ${authServiceToken}`,
          'Content-Type': 'application/json',
        },
        data: {
          email: email,
        },
      };

      const response = await axios(config);
      const users = response.data as
        Record<string, unknown>[] | null | undefined;

      // An account that can still be used goes before a disabled one at the same address.
      const user =
        users?.find((found) => found.isDisabled !== true) ?? users?.[0];
      if (!user) {
        // throw new NotFoundError('Account not found');
        return { statusCode: 404, data: { message: 'Account not found' } };
      }
      return { statusCode: 200, data: user };
    } catch (error) {
      if (axios.isAxiosError(error)) {
        throw new AxiosError(
          error.response?.data?.message || 'Error getting user',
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
          new InternalServerError(serverFailureMessage('look up the account')),
        ),
        error,
      );
    }
  }

  async getUserById(userId: string, authServiceToken: string) {
    try {
      const config = {
        method: 'get',
        url: `${this.authConfig.iamBackend}/api/v1/users/internal/${encodeURIComponent(userId)}`,
        headers: {
          Authorization: `Bearer ${authServiceToken}`,
          'Content-Type': 'application/json',
        },
      };

      const response = await axios(config);

      const user = response.data;
      if (!user) {
        throw new NotFoundError('Account not found');
      }
      return { statusCode: 200, data: user };
    } catch (error) {
      // A deleted or unknown account: answered the way getUserByEmail answers
      // one, so callers' statusCode checks decide, instead of a raw axios error
      // the error middleware can only turn into a 500.
      if (axios.isAxiosError(error) && error.response?.status === 404) {
        return { statusCode: 404, data: { message: 'Account not found' } };
      }
      if (axios.isAxiosError(error)) {
        throw new AxiosError(
          error.response?.data?.message || 'Error getting user',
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
          new InternalServerError(serverFailureMessage('look up the account')),
        ),
        error,
      );
    }
  }

  async updateUser(userId: string, userInfo: any, authServiceToken: string) {
    try {
      const config = {
        method: 'put',
        url: `${this.authConfig.iamBackend}/api/v1/users/${encodeURIComponent(userId)}`,
        headers: {
          Authorization: `Bearer ${authServiceToken}`,
          'Content-Type': 'application/json',
        },
        data: { ...userInfo },
      };

      const response = await axios(config);

      const user = response.data;
      if (!user) {
        throw new NotFoundError('Account not found');
      }
      return { statusCode: 200, data: user };
    } catch (error) {
      if (axios.isAxiosError(error)) {
        throw new AxiosError(
          error.response?.data?.message || 'Error updating user',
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
          new InternalServerError(serverFailureMessage('update the account')),
        ),
        error,
      );
    }
  }

  async checkAdminUser(userId: string, authServiceToken: string) {
    try {
      const config = {
        method: 'get',
        // Internal S2S path: USER_LOOKUP scoped token (no user-session role claim).
        url: `${this.authConfig.iamBackend}/api/v1/users/internal/${encodeURIComponent(userId)}/adminCheck`,
        headers: {
          Authorization: `Bearer ${authServiceToken}`,
          'Content-Type': 'application/json',
        },
        // A sign-in policy save waits for it, so it must end: `timeout` alone counts silence only.
        timeout: ADMIN_CHECK_TIMEOUT_MS,
        signal: AbortSignal.timeout(ADMIN_CHECK_TIMEOUT_MS),
      };
      const response = await axios(config);
      if (response.status !== 200) {
        throw new InternalServerError('Unexpected error occurred');
      }
      return { statusCode: response.status, data: response.data };
    } catch (error) {
      // No answer in time says nothing about the account: the caller may try again.
      if (
        (axios.isAxiosError(error) &&
          !error.response &&
          (error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT')) ||
        axios.isCancel(error)
      ) {
        throw withCause(
          markClientSafe(
            new ServiceUnavailableError(
              "Your admin rights can't be checked just now, so nothing was changed. Please try again in a moment.",
              { reasonCode: CHECK_FAILED },
            ),
          ),
          error,
        );
      }
      if (axios.isAxiosError(error)) {
        throw new AxiosError(
          error.response?.data?.message || 'Error checking adminuser',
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
          new InternalServerError(
            serverFailureMessage('check the admin account'),
          ),
        ),
        error,
      );
    }
  }
}
