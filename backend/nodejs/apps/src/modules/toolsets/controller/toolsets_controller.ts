/**
 * Toolsets Controllers
 *
 * Controllers for managing toolsets registry, configuration, and OAuth.
 * These controllers act as a proxy layer between the frontend and the Python backend,
 * handling authentication, validation, and error transformation.
 */

import { Response, NextFunction } from 'express';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import {
  BadRequestError,
  UnauthorizedError,
} from '../../../libs/errors/http.errors';
import { AppConfig } from '../../tokens_manager/config/config';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { revealQuery } from '../../configuration_manager/utils/secretReveal';
import { executeConnectorCommand, handleBackendError, handleConnectorResponse } from '../../tokens_manager/utils/connector.utils';
import { auditSettingsChange } from '../../configuration_manager/utils/config-audit';

// ============================================================================
// Helper Functions
// ============================================================================

/**
 * Validate redirect URL to prevent open redirect vulnerabilities.
 * Only allows URLs from trusted sources (backend response).
 */
function isValidRedirectUrl(url: string): boolean {
  try {
    const parsed = new URL(url);
    // Allow http/https protocols only
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

// ============================================================================
// Registry Controllers
// ============================================================================

/**
 * Get all available toolsets from registry.
 */
export const getRegistryToolsets =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};
      const { page, limit, search } = req.query;

      if (!userId) {
        throw new UnauthorizedError('User authentication required');
      }

      const queryParams = new URLSearchParams();
      if (page) queryParams.append('page', String(page));
      if (limit) queryParams.append('limit', String(limit));
      if (search) queryParams.append('search', String(search));

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/registry?${queryParams.toString()}`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Getting toolsets from registry',
        'Toolsets from registry not found'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'get toolset registry');
      next(handledError);
    }
  };

/**
 * Get all configured toolsets for the authenticated user.
 * User ID is extracted from the authenticated request.
 */
export const getConfiguredToolsets =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};

      if (!userId) {
        throw new UnauthorizedError('User authentication required');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/configured`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Getting configured toolsets',
        'Configured toolsets not found'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'get configured toolsets');
      next(handledError);
    }
  };

/**
 * Get toolset schema for a specific type.
 */
export const getToolsetSchema =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetType } = req.params;

      if (!toolsetType) {
        throw new BadRequestError('Toolset type is required');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/registry/${encodeURIComponent(toolsetType)}/schema`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Getting toolset schema',
        'Toolset schema not found'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'get toolset schema');
      next(handledError);
    }
  };

// ============================================================================
// Instance Status & Configuration Controllers
// ============================================================================

/**
 * Create a new toolset (creates node and saves config).
 */
export const createToolset =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const toolsetData = req.body;

      if (!toolsetData.name) {
        throw new BadRequestError('Toolset name is required');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/`,
        HttpMethod.POST,
        headers,
        toolsetData
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Creating toolset',
        'Failed to create toolset'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'create toolset');
      next(handledError);
    }
  };

/**
 * Check toolset authentication status.
 */
export const checkToolsetStatus =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetId } = req.params;

      if (!toolsetId) {
        throw new BadRequestError('toolsetId is required');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/${encodeURIComponent(toolsetId)}/status`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Checking toolset status',
        'Toolset status not found'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'check toolset status');
      next(handledError);
    }
  };

/**
 * Get toolset configuration.
 */
export const getToolsetConfig =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetId } = req.params;

      if (!toolsetId) {
        throw new BadRequestError('toolsetId is required');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/${encodeURIComponent(toolsetId)}/config`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Getting toolset config',
        'Toolset config not found'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'get toolset config');
      next(handledError);
    }
  };

/**
 * Save toolset configuration.
 */
export const saveToolsetConfig =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetId } = req.params;
      const configData = req.body;

      if (!toolsetId) {
        throw new BadRequestError('toolsetId is required');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/${encodeURIComponent(toolsetId)}/config`,
        HttpMethod.POST,
        headers,
        configData
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Saving toolset config',
        'Failed to save toolset config'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'save toolset config');
      next(handledError);
    }
  };

/**
 * Update toolset configuration.
 */
export const updateToolsetConfig =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetId } = req.params;
      const configData = req.body;

      if (!toolsetId) {
        throw new BadRequestError('toolsetId is required');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/${encodeURIComponent(toolsetId)}/config`,
        HttpMethod.PUT,
        headers,
        configData
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Updating toolset config',
        'Failed to update toolset config'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'update toolset config');
      next(handledError);
    }
  };

/**
 * Delete toolset configuration.
 */
export const deleteToolsetConfig =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetId } = req.params;

      if (!toolsetId) {
        throw new BadRequestError('toolsetId is required');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/${encodeURIComponent(toolsetId)}/config`,
        HttpMethod.DELETE,
        headers
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Deleting toolset config',
        'Failed to delete toolset config'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'delete toolset config');
      next(handledError);
    }
  };

/**
 * Reauthenticate toolset - clears credentials and marks as unauthenticated.
 * Only applicable to OAuth-configured toolsets.
 */
export const reauthenticateToolset =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetId } = req.params;

      if (!toolsetId) {
        throw new BadRequestError('toolsetId is required');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/${encodeURIComponent(toolsetId)}/reauthenticate`,
        HttpMethod.POST,
        headers
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Reauthenticating toolset',
        'Failed to reauthenticate toolset'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'reauthenticate toolset');
      next(handledError);
    }
  };

// ============================================================================
// OAuth Controllers
// ============================================================================

/**
 * Get OAuth authorization URL for a toolset.
 */
export const getOAuthAuthorizationUrl =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetId } = req.params;
      const { base_url } = req.query;

      if (!toolsetId) {
        throw new BadRequestError('toolsetId is required');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const queryParams = new URLSearchParams();
      if (base_url) queryParams.append('base_url', String(base_url));

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/${encodeURIComponent(toolsetId)}/oauth/authorize?${queryParams.toString()}`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        'Getting OAuth authorization URL',
        'Failed to get OAuth authorization URL'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'get OAuth authorization URL');
      next(handledError);
    }
  };

/**
 * Handle OAuth callback for toolset.
 * Same pattern as connectors: return JSON with redirectUrl instead of server-side redirect
 * to prevent CORS issues when the browser follows the redirect.
 */
export const handleOAuthCallback =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { code, state, error: oauthError, base_url } = req.query;

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const queryParams = new URLSearchParams();
      if (code) queryParams.append('code', String(code));
      if (state) queryParams.append('state', String(state));
      if (oauthError) queryParams.append('error', String(oauthError));
      if (base_url) queryParams.append('base_url', String(base_url));

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/oauth/callback?${queryParams.toString()}`,
        HttpMethod.GET,
        headers
      );

      // Handle redirect responses from Python backend (302, 307, etc.)
      if (
        connectorResponse &&
        (connectorResponse.statusCode === 302 || connectorResponse.statusCode === 307) &&
        connectorResponse.headers?.location
      ) {
        const redirectUrl = connectorResponse.headers.location;
        // Validate redirect URL to prevent open redirect vulnerabilities
        if (!isValidRedirectUrl(redirectUrl)) {
          throw new BadRequestError('Invalid redirect URL from backend');
        }
        res.status(200).json({ redirectUrl });
        return;
      }

      // Handle JSON responses with redirect_url from Python backend
      // Return as JSON to let frontend handle navigation (prevents CORS issues)
      if (connectorResponse && connectorResponse.data) {
        const responseData = connectorResponse.data as any;
        const redirectUrlFromJson = responseData.redirect_url as string | undefined;

        if (redirectUrlFromJson) {
          // Validate redirect URL to prevent open redirect vulnerabilities
          if (!isValidRedirectUrl(redirectUrlFromJson)) {
            throw new BadRequestError('Invalid redirect URL from backend');
          }
          const result: Record<string, unknown> = { redirectUrl: redirectUrlFromJson };
          if (responseData.success === true) {
            result.success = true;
          } else if (responseData.success === false) {
            result.success = false;
            if (responseData.error) {
              result.error = responseData.error;
            }
            if (responseData.error_message) {
              result.errorMessage = responseData.error_message;
            }
          }
          res.status(200).json(result);
          return;
        }
      }

      // Handle normal response
      handleConnectorResponse(
        connectorResponse,
        res,
        'Handling OAuth callback',
        'OAuth callback failed'
      );
    } catch (error: any) {
      const handledError = handleBackendError(error, 'handle OAuth callback');
      next(handledError);
    }
  };

// ============================================================================
// Instance Management Controllers (Admin-Created Instances)
// ============================================================================

/**
 * Get all toolset instances for the organization.
 */
export const getToolsetInstances =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};
      if (!userId) throw new UnauthorizedError('User authentication required');

      const { page, limit, search } = req.query;
      const queryParams = new URLSearchParams();
      if (page) queryParams.append('page', String(page));
      if (limit) queryParams.append('limit', String(limit));
      if (search) queryParams.append('search', String(search));

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances?${queryParams.toString()}`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Getting toolset instances', 'Toolset instances not found');
    } catch (error: any) {
      next(handleBackendError(error, 'get toolset instances'));
    }
  };

/**
 * Create a new admin toolset instance.
 */
export const createToolsetInstance =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};
      if (!userId) throw new UnauthorizedError('User authentication required');

      const body = req.body;
      if (!body.instanceName) throw new BadRequestError('instanceName is required');
      if (!body.toolsetType) throw new BadRequestError('toolsetType is required');
      if (!body.authType) throw new BadRequestError('authType is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand<{
        instance?: { _id?: string };
      }>(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances`,
        HttpMethod.POST,
        headers,
        body
      );

      handleConnectorResponse(connectorResponse, res, 'Creating toolset instance', 'Failed to create toolset instance');
      auditSettingsChange('toolset', 'create', {
        target: connectorResponse.data?.instance?._id,
      });
    } catch (error: any) {
      next(handleBackendError(error, 'create toolset instance'));
    }
  };

/**
 * Get a specific toolset instance.
 */
export const getToolsetInstance =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { instanceId } = req.params;
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}${revealQuery(req)}`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Getting toolset instance', 'Toolset instance not found');
    } catch (error: any) {
      next(handleBackendError(error, 'get toolset instance'));
    }
  };

/**
 * Update a toolset instance (admin only).
 */
export const updateToolsetInstance =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { instanceId } = req.params;
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}`,
        HttpMethod.PUT,
        headers,
        req.body
      );

      handleConnectorResponse(connectorResponse, res, 'Updating toolset instance', 'Failed to update toolset instance');
      auditSettingsChange('toolset', 'update', {
        target: instanceId,
        reason: 'settings',
      });
    } catch (error: any) {
      next(handleBackendError(error, 'update toolset instance'));
    }
  };

/**
 * A toolset instance's tool approval rules, passed on to the connector service: everyone reads
 * them (with whether they may change them); an admin replaces them.
 */
const proxyToolsetToolRules =
  (method: HttpMethod, operation: string) =>
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const { instanceId } = req.params;
    try {
      if (instanceId === undefined || instanceId === '') {
        throw new BadRequestError('instanceId is required');
      }
      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}/tool-rules`,
        method,
        { ...(req.headers as Record<string, string>) },
        method === HttpMethod.PUT ? req.body : undefined,
      );
      handleConnectorResponse(
        connectorResponse,
        res,
        operation,
        'Toolset not found',
      );
      if (method === HttpMethod.PUT) {
        auditSettingsChange('toolset', 'update', {
          target: instanceId,
          reason: 'tool_rules',
        });
      }
    } catch (error: unknown) {
      next(handleBackendError(error, operation));
    }
  };

export const getToolsetToolRules = proxyToolsetToolRules(
  HttpMethod.GET,
  'get toolset tool approvals',
);
export const updateToolsetToolRules = proxyToolsetToolRules(
  HttpMethod.PUT,
  'save toolset tool approvals',
);

/**
 * Delete a toolset instance (admin only).
 */
export const deleteToolsetInstance =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { instanceId } = req.params;
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}`,
        HttpMethod.DELETE,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Deleting toolset instance', 'Failed to delete toolset instance');
      auditSettingsChange('toolset', 'delete', { target: instanceId });
    } catch (error: any) {
      next(handleBackendError(error, 'delete toolset instance'));
    }
  };

/**
 * Get merged view of toolset instances + user auth status (My Toolsets).
 */
export const getMyToolsets =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { userId } = req.user || {};
      if (!userId) throw new UnauthorizedError('User authentication required');

      const { search, includeRegistry, page, limit, authStatus, toolsetType, scope } = req.query as {
        search?: string;
        includeRegistry?: boolean | string;
        page?: number | string;
        limit?: number | string;
        authStatus?: string;
        toolsetType?: string;
        scope?: string;
      };
      const queryParams = new URLSearchParams();
      if (search) queryParams.append('search', String(search));
      if (page !== undefined && page !== null) queryParams.append('page', String(page));
      if (limit !== undefined && limit !== null) queryParams.append('limit', String(limit));
      if (authStatus) queryParams.append('authStatus', String(authStatus));
      if (scope) queryParams.append('scope', scope);
      if (toolsetType && String(toolsetType).trim()) {
        queryParams.append('toolsetType', String(toolsetType).trim());
      }
      // includeRegistry is boolean true after Zod coercion; also accept legacy string 'true'
      if (includeRegistry === true || includeRegistry === 'true') {
        queryParams.append('includeRegistry', 'true');
      }

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/my-toolsets?${queryParams.toString()}`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Getting my toolsets', 'My toolsets not found');
    } catch (error: any) {
      next(handleBackendError(error, 'get my toolsets'));
    }
  };

/**
 * Authenticate user against a toolset instance (non-OAuth).
 */
export const authenticateToolsetInstance =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { instanceId } = req.params;
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}/authenticate`,
        HttpMethod.POST,
        headers,
        req.body
      );

      handleConnectorResponse(connectorResponse, res, 'Authenticating toolset instance', 'Failed to authenticate toolset instance');
    } catch (error: any) {
      next(handleBackendError(error, 'authenticate toolset instance'));
    }
  };


/**
 * Update user's information for a toolset instance.
 */
export const updateUserToolsetInstance =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { instanceId } = req.params;
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}/credentials`,
        HttpMethod.PUT,
        headers,
        req.body
      );

      handleConnectorResponse(connectorResponse, res, 'Updating toolset instance', 'Failed to update toolset instance');
    } catch (error: any) {
      next(handleBackendError(error, 'update toolset instance'));
    }
  };

/**
 * Remove user's credentials for a toolset instance.
 */
export const removeToolsetCredentials =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { instanceId } = req.params;
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}/credentials`,
        HttpMethod.DELETE,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Removing toolset credentials', 'Failed to remove credentials');
    } catch (error: any) {
      next(handleBackendError(error, 'remove toolset credentials'));
    }
  };

/**
 * Re-authenticate (clear credentials) for a toolset instance.
 */
export const reauthenticateToolsetInstance =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { instanceId } = req.params;
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}/reauthenticate`,
        HttpMethod.POST,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Re-authenticating toolset instance', 'Failed to re-authenticate');
    } catch (error: any) {
      next(handleBackendError(error, 'reauthenticate toolset instance'));
    }
  };

/**
 * Get OAuth authorization URL for a toolset instance.
 */
export const getInstanceOAuthAuthorizationUrl =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { instanceId } = req.params;
      const { base_url, desktop } = req.query;

      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const queryParams = new URLSearchParams();
      if (base_url) queryParams.append('base_url', String(base_url));
      if (desktop === 'true') queryParams.append('desktop', 'true');

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}/oauth/authorize?${queryParams.toString()}`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Getting instance OAuth URL', 'Failed to get OAuth authorization URL');
    } catch (error: any) {
      next(handleBackendError(error, 'get instance OAuth authorization URL'));
    }
  };

/**
 * Get instance authentication status for current user.
 */
export const getInstanceStatus =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { instanceId } = req.params;
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}/status`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Getting instance status', 'Instance status not found');
    } catch (error: any) {
      next(handleBackendError(error, 'get instance status'));
    }
  };

/**
 * GIT-FLOW (WP-26) repository picker: the repositories, or one repository's branches, the caller's own sign-in to
 * a GitHub toolset instance can see. The connectors service holds the token and asks GitHub; the query is passed
 * on as the route's validator left it.
 */
export const getGithubRepositoryListing =
  (appConfig: AppConfig, listing: 'repositories' | 'branches') =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { instanceId } = req.params;
      if (!instanceId) throw new BadRequestError('instanceId is required');
      const query = new URLSearchParams();
      for (const key of ['search', 'page', 'repository']) {
        const value = req.query[key];
        if (typeof value === 'string' && value !== '') query.append(key, value);
      }
      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}/github/${listing}?${query.toString()}`,
        HttpMethod.GET,
        { ...(req.headers as Record<string, string>) },
      );
      handleConnectorResponse(
        connectorResponse,
        res,
        `Listing GitHub ${listing}`,
        `GitHub ${listing} not found`,
      );
    } catch (error: unknown) {
      next(handleBackendError(error, `list GitHub ${listing}`));
    }
  };

/**
 * List OAuth configs for a toolset type (admin).
 */
export const listToolsetOAuthConfigs =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetType } = req.params;
      if (!toolsetType) throw new BadRequestError('toolsetType is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/oauth-configs/${encodeURIComponent(toolsetType)}${revealQuery(req)}`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Listing toolset OAuth configs', 'OAuth configs not found');
    } catch (error: any) {
      next(handleBackendError(error, 'list toolset OAuth configs'));
    }
  };

/**
 * Update an OAuth configuration for a toolset type (admin only).
 * Deauthenticates all users of affected instances in parallel.
 */
export const updateToolsetOAuthConfig =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetType, oauthConfigId } = req.params;
      if (!toolsetType) throw new BadRequestError('toolsetType is required');
      if (!oauthConfigId) throw new BadRequestError('oauthConfigId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/oauth-configs/${encodeURIComponent(toolsetType)}/${encodeURIComponent(oauthConfigId)}`,
        HttpMethod.PUT,
        headers,
        req.body
      );

      handleConnectorResponse(connectorResponse, res, 'Updating toolset OAuth config', 'Failed to update OAuth configuration');
      auditSettingsChange('toolset_oauth_app', 'update', {
        target: oauthConfigId,
      });
    } catch (error: any) {
      next(handleBackendError(error, 'update toolset OAuth config'));
    }
  };

/**
 * Delete an OAuth configuration for a toolset type (admin only).
 * Safe delete: rejected if any instance references this config.
 */
export const deleteToolsetOAuthConfig =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { toolsetType, oauthConfigId } = req.params;
      if (!toolsetType) throw new BadRequestError('toolsetType is required');
      if (!oauthConfigId) throw new BadRequestError('oauthConfigId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/oauth-configs/${encodeURIComponent(toolsetType)}/${encodeURIComponent(oauthConfigId)}`,
        HttpMethod.DELETE,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Deleting toolset OAuth config', 'Failed to delete OAuth configuration');
      auditSettingsChange('toolset_oauth_app', 'delete', {
        target: oauthConfigId,
      });
    } catch (error: any) {
      next(handleBackendError(error, 'delete toolset OAuth config'));
    }
  };

// ============================================================================
// Agent-Scoped Toolset Controllers
// ============================================================================
// These controllers manage per-agent toolset credentials for service account agents.
// Credentials are stored at /services/toolsets/{instanceId}/{agentKey} (ETCD).
// All endpoints require the authenticated user to have edit access to the agent.
// ============================================================================

/**
 * Get all toolset instances merged with agent's authentication status.
 */
export const getAgentToolsets =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { agentKey } = req.params;
      const { search, page, limit, includeRegistry, toolsetType } = req.query as {
        search?: string;
        page?: number | string;
        limit?: number | string;
        includeRegistry?: boolean | string;
        toolsetType?: string;
      };

      if (!agentKey) throw new BadRequestError('agentKey is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const queryParams = new URLSearchParams();
      if (search) queryParams.append('search', String(search));
      if (page !== undefined && page !== null) queryParams.append('page', String(page));
      if (limit !== undefined && limit !== null) queryParams.append('limit', String(limit));
      if (toolsetType && String(toolsetType).trim()) {
        queryParams.append('toolsetType', String(toolsetType).trim());
      }
      if (includeRegistry === true || includeRegistry === 'true') {
        queryParams.append('includeRegistry', 'true');
      }

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/agents/${encodeURIComponent(agentKey)}?${queryParams.toString()}`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Getting agent toolsets', 'Agent toolsets not found');
    } catch (error: any) {
      next(handleBackendError(error, 'get agent toolsets'));
    }
  };

/**
 * Authenticate an agent against a toolset instance (API key / Basic auth).
 */
export const authenticateAgentToolset =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { agentKey, instanceId } = req.params;
      if (!agentKey) throw new BadRequestError('agentKey is required');
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/agents/${encodeURIComponent(agentKey)}/instances/${encodeURIComponent(instanceId)}/authenticate`,
        HttpMethod.POST,
        headers,
        req.body
      );

      handleConnectorResponse(connectorResponse, res, 'Authenticating agent toolset', 'Failed to authenticate agent toolset');
    } catch (error: any) {
      next(handleBackendError(error, 'authenticate agent toolset'));
    }
  };

/**
 * Update agent credentials for a toolset instance.
 */
export const updateAgentToolsetCredentials =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { agentKey, instanceId } = req.params;
      if (!agentKey) throw new BadRequestError('agentKey is required');
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/agents/${encodeURIComponent(agentKey)}/instances/${encodeURIComponent(instanceId)}/credentials`,
        HttpMethod.PUT,
        headers,
        req.body
      );

      handleConnectorResponse(connectorResponse, res, 'Updating agent toolset credentials', 'Failed to update agent toolset credentials');
    } catch (error: any) {
      next(handleBackendError(error, 'update agent toolset credentials'));
    }
  };

/**
 * Remove agent credentials for a toolset instance.
 */
export const removeAgentToolsetCredentials =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { agentKey, instanceId } = req.params;
      if (!agentKey) throw new BadRequestError('agentKey is required');
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/agents/${encodeURIComponent(agentKey)}/instances/${encodeURIComponent(instanceId)}/credentials`,
        HttpMethod.DELETE,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Removing agent toolset credentials', 'Failed to remove agent toolset credentials');
    } catch (error: any) {
      next(handleBackendError(error, 'remove agent toolset credentials'));
    }
  };

/**
 * Re-authenticate (clear credentials) for an agent toolset instance.
 */
export const reauthenticateAgentToolset =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { agentKey, instanceId } = req.params;
      if (!agentKey) throw new BadRequestError('agentKey is required');
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/agents/${encodeURIComponent(agentKey)}/instances/${encodeURIComponent(instanceId)}/reauthenticate`,
        HttpMethod.POST,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Re-authenticating agent toolset', 'Failed to re-authenticate agent toolset');
    } catch (error: any) {
      next(handleBackendError(error, 'reauthenticate agent toolset'));
    }
  };

/**
 * Whether an org admin has confirmed a service account agent's tools (GET), or confirm them (POST, admins only).
 * Until confirmed, the agent's tools that list people, members, groups, sharees, roles or access requests are held.
 */
export const agentToolConfirmation =
  (appConfig: AppConfig, method: typeof HttpMethod.GET | typeof HttpMethod.POST) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { agentKey } = req.params;
      if (!agentKey) throw new BadRequestError('agentKey is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/agents/${encodeURIComponent(agentKey)}/tool-confirmation`,
        method,
        headers
      );

      handleConnectorResponse(
        connectorResponse,
        res,
        method === HttpMethod.POST ? 'Confirming agent tools' : 'Getting agent tool confirmation',
        method === HttpMethod.POST ? 'Failed to confirm agent tools' : 'Failed to get agent tool confirmation'
      );
    } catch (error: any) {
      next(handleBackendError(error, method === HttpMethod.POST ? 'confirm agent tools' : 'get agent tool confirmation'));
    }
  };

/** For an org admin: the service account agents whose tools no admin has confirmed yet. */
export const getAgentsAwaitingConfirmation =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/agents-awaiting-confirmation`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Listing agents awaiting confirmation', 'Failed to list agents awaiting confirmation');
    } catch (error: any) {
      next(handleBackendError(error, 'list agents awaiting confirmation'));
    }
  };

/**
 * Get OAuth authorization URL for an agent toolset instance.
 * The state encodes agentKey so the callback stores credentials under the agent's path.
 */
export const getAgentToolsetOAuthUrl =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction
  ): Promise<void> => {
    try {
      const { agentKey, instanceId } = req.params;
      const { base_url, desktop } = req.query;

      if (!agentKey) throw new BadRequestError('agentKey is required');
      if (!instanceId) throw new BadRequestError('instanceId is required');

      const headers: Record<string, string> = {
        ...(req.headers as Record<string, string>),
      };

      const queryParams = new URLSearchParams();
      if (base_url) queryParams.append('base_url', String(base_url));
      if (desktop === 'true') queryParams.append('desktop', 'true');

      const connectorResponse = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/toolsets/agents/${encodeURIComponent(agentKey)}/instances/${encodeURIComponent(instanceId)}/oauth/authorize?${queryParams.toString()}`,
        HttpMethod.GET,
        headers
      );

      handleConnectorResponse(connectorResponse, res, 'Getting agent toolset OAuth URL', 'Failed to get OAuth authorization URL for agent toolset');
    } catch (error: any) {
      next(handleBackendError(error, 'get agent toolset OAuth URL'));
    }
  };
