import { injectable, inject } from 'inversify'
import { Response, NextFunction } from 'express'
import { OAuthAppService } from '../services/oauth.app.service'
import { OAuthTokenService } from '../services/oauth_token.service'
import { ScopeValidatorService } from '../services/scope.validator.service'
import {
  CreateOAuthAppRequest,
  UpdateOAuthAppRequest,
  ListAppsQuery,
} from '../types/oauth.types'
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types'
import { isUserOrgAdmin } from '../../user_management/services/user-admin.service'
import {
  auditSettingsChange,
  ConfigAction,
} from '../../configuration_manager/utils/config-audit';
import { getOAuthAppRepository } from '../../../libs/repositories/oauth-app';
import {
  OAUTH_APP_TOKENS_REVOKED,
  notifyOwner,
} from '../../notification/registry/account-events';

const callerIsAdmin = (userId: unknown, orgId: unknown): Promise<boolean> =>
  isUserOrgAdmin(userId as string, orgId as string);

/** One `config.oauth_client.*` audit line for a change the service saved (it threw otherwise). */
const auditAppChange = (
  action: ConfigAction,
  appId: string,
  reason?: string,
): void => {
  auditSettingsChange('oauth_client', action, { target: appId, reason });
};

@injectable()
export class OAuthAppController {
  constructor(
    @inject('OAuthAppService') private oauthAppService: OAuthAppService,
    @inject('OAuthTokenService') private oauthTokenService: OAuthTokenService,
    @inject('ScopeValidatorService')
    private scopeValidatorService: ScopeValidatorService,
  ) {}

  /**
   * The caller's own apps; an administrator gets every app in the org.
   */
  async listApps(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const query: ListAppsQuery = {
        page: req.query.page ? parseInt(req.query.page as string, 10) : undefined,
        limit: req.query.limit
          ? parseInt(req.query.limit as string, 10)
          : undefined,
        status: req.query.status as string,
        search: req.query.search as string,
        createdBy: req.query.createdBy as string | undefined,
      }
      const isAdmin = await callerIsAdmin(userId, orgId);

      const result = await this.oauthAppService.listApps(
        orgId,
        userId,
        query,
        isAdmin,
      );

      res.json(result)
    } catch (error) {
      next(error)
    }
  }

  /**
   * Create new OAuth app
   */
  async createApp(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const isAdmin = await callerIsAdmin(userId, orgId);
      const data: CreateOAuthAppRequest = req.body

      const app = await this.oauthAppService.createApp(orgId, userId, isAdmin, data)
      auditAppChange('create', app.id);

      res.status(201).json({
        message: 'OAuth app created successfully',
        app,
      })
    } catch (error) {
      next(error)
    }
  }

  /**
   * Get OAuth app details
   */
  async getApp(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const appId = req.params.appId!
      const isAdmin = await callerIsAdmin(userId, orgId);

      const app = await this.oauthAppService.getAppById(
        appId,
        orgId,
        userId,
        isAdmin,
      );

      res.json(app)
    } catch (error) {
      next(error)
    }
  }

  /**
   * Update OAuth app
   */
  /**
   * Point an app's client_credentials tokens at a service account, or put
   * them back to acting as its creator by passing null.
   */
  async setTokenIdentity(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const appId = req.params.appId!
      const { serviceAccountId } = req.body as {
        serviceAccountId: string | null
      }
      const isAdmin = await callerIsAdmin(userId, orgId);

      const app = await this.oauthAppService.setTokenIdentity(
        appId,
        orgId,
        userId,
        serviceAccountId,
        isAdmin,
      )
      auditAppChange('update', appId, 'token_identity');

      res.json({
        message:
          serviceAccountId === null
            ? 'Application tokens now act as its creator'
            : 'Application tokens now act as the service account',
        app,
      })
    } catch (error) {
      next(error)
    }
  }

  async updateApp(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const isAdmin = await callerIsAdmin(userId, orgId);
      const appId = req.params.appId!
      const data: UpdateOAuthAppRequest = req.body

      const app = await this.oauthAppService.updateApp(appId, orgId, userId, isAdmin, data)
      auditAppChange('update', appId, 'settings');

      res.json({
        message: 'OAuth app updated successfully',
        app,
      })
    } catch (error) {
      next(error)
    }
  }

  /**
   * Delete OAuth app
   */
  async deleteApp(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const appId = req.params.appId!

      const isAdmin = await callerIsAdmin(userId, orgId);
      // The service revokes the app's tokens after marking it revoked.
      await this.oauthAppService.deleteApp(appId, orgId, userId, isAdmin);
      auditAppChange('delete', appId);

      res.json({
        message: 'OAuth app deleted successfully',
      })
    } catch (error) {
      next(error)
    }
  }

  /**
   * Regenerate client secret
   */
  async regenerateSecret(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const appId = req.params.appId!

      const isAdmin = await callerIsAdmin(userId, orgId);

      const app = await this.oauthAppService.regenerateSecret(
        appId,
        orgId,
        userId,
        isAdmin,
      );
      auditAppChange('update', appId, 'secret_rotate');

      res.json({
        message: 'Client secret regenerated successfully',
        clientId: app.clientId,
        clientSecret: app.clientSecret,
      })
    } catch (error) {
      next(error)
    }
  }

  /**
   * Suspend OAuth app
   */
  async suspendApp(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const appId = req.params.appId!

      const isAdmin = await callerIsAdmin(userId, orgId);

      const app = await this.oauthAppService.suspendApp(
        appId,
        orgId,
        userId,
        isAdmin,
      );
      auditAppChange('update', appId, 'suspend');

      res.json({
        message: 'OAuth app suspended successfully',
        app,
      })
    } catch (error) {
      next(error)
    }
  }

  /**
   * Activate OAuth app
   */
  async activateApp(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const appId = req.params.appId!

      const isAdmin = await callerIsAdmin(userId, orgId);

      const app = await this.oauthAppService.activateApp(
        appId,
        orgId,
        userId,
        isAdmin,
      );
      auditAppChange('update', appId, 'activate');

      res.json({
        message: 'OAuth app activated successfully',
        app,
      })
    } catch (error) {
      next(error)
    }
  }

  /**
   * List available scopes
   */
  async listScopes(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const isAdmin = await isUserOrgAdmin(userId, orgId)
      const scopesByCategory = this.scopeValidatorService.getScopesGroupedByCategoryForRole(isAdmin)

      res.json({
        scopes: scopesByCategory,
      })
    } catch (error) {
      next(error)
    }
  }

  /**
   * List active tokens for an app
   */
  async listAppTokens(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const appId = req.params.appId!

      const isAdmin = await callerIsAdmin(userId, orgId);

      // Verify app belongs to org
      const app = await this.oauthAppService.getAppById(
        appId,
        orgId,
        userId,
        isAdmin,
      );
      const tokens = await this.oauthTokenService.listTokensForApp(app.clientId)

      res.json({
        tokens,
      })
    } catch (error) {
      next(error)
    }
  }

  /**
   * Revoke all tokens for an app
   */
  async revokeAllTokens(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user!.orgId
      const userId = req.user!.userId
      const appId = req.params.appId!

      const isAdmin = await callerIsAdmin(userId, orgId);

      // Verify app belongs to org
      const app = await this.oauthAppService.getAppById(
        appId,
        orgId,
        userId,
        isAdmin,
      );
      await this.oauthTokenService.revokeAllTokensForApp(app.clientId)
      auditAppChange('update', appId, 'tokens_revoked');
      void getOAuthAppRepository()
        .findByClientId(app.clientId)
        .then((record) => {
          if (record)
            notifyOwner(
              OAUTH_APP_TOKENS_REVOKED,
              orgId as string,
              record.createdBy,
              { subjectId: appId, name: record.name },
            );
        })
        .catch(() => undefined);

      res.json({
        message: 'All tokens revoked successfully',
      })
    } catch (error) {
      next(error)
    }
  }
}
