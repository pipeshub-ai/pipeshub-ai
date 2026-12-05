import { NextFunction, Response } from 'express';
import { injectable, inject } from 'inversify';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { BadRequestError } from '../../../libs/errors/http.errors';
import {
  CreateServiceTokenRequest,
  ServiceTokenService,
} from '../services/service-token.service';
import { ScopeValidatorService } from '../services/scope.validator.service';
import { auditUserRefusal } from '../../user_management/utils/user-audit';
import type { KnowledgeLimit } from '../types/oauth.types';
import type { FindUnreachableLimitIds } from '../utils/knowledge-limit-reach';

/**
 * Refuses a limit naming anything the service account cannot open. The
 * picker offers only the account's view; this holds the API to the same
 * rule, so a token acting as a person never sees more than the account could.
 */
async function assertLimitReachable(
  orgId: string,
  accountId: string,
  limit: KnowledgeLimit,
  findUnreachable: FindUnreachableLimitIds,
): Promise<void> {
  const unreachable = await findUnreachable(accountId, orgId, limit);
  if (unreachable.length > 0) {
    throw new BadRequestError(
      `${String(unreachable.length)} of the picked sources, folders or items are not visible to this service account. Pick only from what it can see.`,
    );
  }
}

@injectable()
export class ServiceTokenController {
  constructor(
    @inject('ServiceTokenService')
    private readonly serviceTokens: ServiceTokenService,
    @inject('ScopeValidatorService')
    private readonly scopeValidator: ScopeValidatorService,
  ) {}

  /** assertLimitReachable for a token that does not exist yet. */
  private async assertLimitWithinAccount(
    orgId: string,
    serviceAccountId: string,
    limit: KnowledgeLimit,
    findUnreachable: FindUnreachableLimitIds,
  ): Promise<void> {
    const accountId = await this.serviceTokens.findAccountToBrowseAs(
      orgId,
      serviceAccountId,
    );
    await assertLimitReachable(orgId, accountId, limit, findUnreachable);
  }

  async createToken(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
    findUnreachable: FindUnreachableLimitIds,
  ): Promise<void> {
    try {
      const request = req.body as CreateServiceTokenRequest;
      if (request.knowledgeLimit) {
        await this.assertLimitWithinAccount(
          this.orgId(req),
          request.serviceAccountId,
          request.knowledgeLimit,
          findUnreachable,
        );
      }
      const token = await this.serviceTokens.createToken(
        this.orgId(req),
        this.userId(req),
        request,
      );
      // The raw token appears in this response and nowhere else, ever.
      res.status(201).json({
        message: 'Service token created successfully',
        token,
      });
    } catch (error) {
      auditUserRefusal('service_account.token.create', error, {
        target: (req.body as Partial<CreateServiceTokenRequest>)
          .serviceAccountId,
        targetIsUser: true,
      });
      next(error);
    }
  }

  async listTokens(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const tokens = await this.serviceTokens.listTokens(
        this.orgId(req),
        req.query.serviceAccountId as string,
      );
      // Wrapped, matching the personal access token endpoints next door.
      res.json({ tokens });
    } catch (error) {
      next(error);
    }
  }

  async updateKnowledgeLimit(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
    findUnreachable: FindUnreachableLimitIds,
  ): Promise<void> {
    try {
      // Validated by updateServiceTokenKnowledgeLimitSchema before this runs.
      const { knowledgeLimit } = req.body as {
        knowledgeLimit: KnowledgeLimit | null;
      };
      const orgId = this.orgId(req);
      // Judged by the service once it has found the token, so a token of
      // another account is not found rather than refused for its limit.
      const token = await this.serviceTokens.updateKnowledgeLimit(
        orgId,
        req.query.serviceAccountId as string,
        req.params.tokenId as string,
        knowledgeLimit,
        (accountId, limit) =>
          assertLimitReachable(orgId, accountId, limit, findUnreachable),
      );
      res.json({ token });
    } catch (error) {
      auditUserRefusal('service_account.token.access_change', error, {
        target: req.query.serviceAccountId as string,
        targetIsUser: true,
        key: req.params.tokenId as string,
      });
      next(error);
    }
  }

  /**
   * Browse the knowledge hub as a service account, so an administrator picks
   * what one of its tokens may see from what the account can see rather than
   * from what they can.
   *
   * The knowledge hub is asked with a two-minute service token for the
   * account (`mintBrowseToken`), and with nothing else of the administrator's:
   * their own bearer token and cookies are not forwarded. That token carries no
   * knowledge limit, so the listing is everything the account can see, and it
   * never leaves the server.
   */
  async browseKnowledgeHubAs(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
    mintBrowseToken: (userId: string, orgId: string) => string,
    forward: (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => Promise<void>,
  ): Promise<void> {
    try {
      const orgId = this.orgId(req);
      const accountId = await this.serviceTokens.findAccountToBrowseAs(
        orgId,
        req.query.serviceAccountId as string,
      );
      const { serviceAccountId: _account, ...query } = req.query;
      const requestId = req.headers['x-request-id'];
      const asAccount = Object.create(req, {
        headers: {
          value: {
            authorization: `Bearer ${mintBrowseToken(accountId, orgId)}`,
            ...(typeof requestId === 'string'
              ? { 'x-request-id': requestId }
              : {}),
          },
          enumerable: true,
        },
        query: { value: query, enumerable: true },
      }) as AuthenticatedUserRequest;
      await forward(asAccount, res, next);
    } catch (error) {
      next(error);
    }
  }

  async listScopes(
    _req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const names = await this.serviceTokens.getAvailableScopes();
      // Each scope is returned with the description and category already held
      // in the scope catalogue, the same way the personal access token
      // endpoint next door returns them. The picker can then tell an
      // administrator what a permission actually allows, rather than showing
      // them a bare identifier such as `semantic:write` and leaving them to
      // guess. Describing them here rather than in the client keeps one
      // wording for a scope across every screen that offers it.
      res.json({ scopes: this.scopeValidator.getScopeDefinitions(names) });
    } catch (error) {
      next(error);
    }
  }

  async revokeToken(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      await this.serviceTokens.revokeToken(
        this.orgId(req),
        this.userId(req),
        req.query.serviceAccountId as string,
        req.params.tokenId as string,
      );
      res.status(204).send();
    } catch (error) {
      auditUserRefusal('service_account.token.revoke', error, {
        target: req.query.serviceAccountId as string,
        targetIsUser: true,
        key: req.params.tokenId as string,
      });
      next(error);
    }
  }

  private orgId(req: AuthenticatedUserRequest): string {
    const orgId: unknown = req.user?.orgId;
    if (typeof orgId !== 'string' || orgId === '') {
      throw new BadRequestError('Organization not found on request');
    }
    return orgId;
  }

  private userId(req: AuthenticatedUserRequest): string {
    const userId: unknown = req.user?.userId;
    if (typeof userId !== 'string' || userId === '') {
      throw new BadRequestError('User not found on request');
    }
    return userId;
  }
}
