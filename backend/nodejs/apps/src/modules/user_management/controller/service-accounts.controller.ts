import { NextFunction, Response } from 'express';
import { injectable, inject } from 'inversify';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { BadRequestError } from '../../../libs/errors/http.errors';
import {
  CreateServiceAccountInput,
  ServiceAccountsService,
  UpdateServiceAccountInput,
} from '../services/service-accounts.service';
import { auditUserRefusal } from '../utils/user-audit';
import {
  CONFIG_SERVICE_ACCOUNT_CHANGED,
  notifyConfigChanged,
  type ServiceAccountEventData,
} from '../../notification/registry/config-events';

@injectable()
export class ServiceAccountsController {
  constructor(
    @inject('ServiceAccountsService')
    private readonly serviceAccounts: ServiceAccountsService,
  ) {}

  async create(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      // The body has already been through the create schema, so the cast
      // narrows a validated value rather than asserting anything new.
      const input = req.body as CreateServiceAccountInput;
      const account = await this.serviceAccounts.create(this.orgId(req), input);
      res.status(201).json(account);
      this.tellAdmins(req, account.fullName, 'created');
    } catch (error) {
      auditUserRefusal('service_account.create', error);
      next(error);
    }
  }

  async list(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const serviceAccounts = await this.serviceAccounts.list(this.orgId(req));
      res.json({ serviceAccounts });
    } catch (error) {
      next(error);
    }
  }

  async get(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const account = await this.serviceAccounts.get(
        this.orgId(req),
        req.params.id as string,
      );
      res.json(account);
    } catch (error) {
      next(error);
    }
  }

  async update(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const input = req.body as UpdateServiceAccountInput;
      const account = await this.serviceAccounts.update(
        this.orgId(req),
        req.params.id as string,
        input,
      );
      res.json(account);
      this.tellAdmins(
        req,
        account.fullName,
        input.isDisabled === true
          ? 'disabled'
          : input.isDisabled === false
            ? 'enabled'
            : 'updated',
      );
    } catch (error) {
      auditUserRefusal('service_account.update', error, this.target(req));
      next(error);
    }
  }

  async remove(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const name = await this.serviceAccounts
        .get(this.orgId(req), req.params.id as string)
        .then((account) => account.fullName)
        .catch(() => '');
      await this.serviceAccounts.remove(
        this.orgId(req),
        req.params.id as string,
        req.user?.userId === undefined ? undefined : String(req.user.userId),
      );
      res.status(204).send();
      this.tellAdmins(req, name, 'deleted');
    } catch (error) {
      auditUserRefusal('service_account.delete', error, this.target(req));
      next(error);
    }
  }

  private tellAdmins(
    req: AuthenticatedUserRequest,
    name: string | undefined,
    change: ServiceAccountEventData['change'],
  ): void {
    void notifyConfigChanged(
      CONFIG_SERVICE_ACCOUNT_CHANGED,
      this.orgId(req),
      req.user?.userId as string | undefined,
      {
        name: name ?? '',
        change,
      },
    );
  }

  private target(req: AuthenticatedUserRequest): {
    target: string;
    targetIsUser: boolean;
  } {
    return { target: req.params.id as string, targetIsUser: true };
  }

  /**
   * The organisation always comes from the caller's own token, never from the
   * request, so an administrator of one org cannot reach another org's
   * service accounts by naming it.
   */
  private orgId(req: AuthenticatedUserRequest): string {
    const orgId: unknown = req.user?.orgId;
    if (typeof orgId !== 'string' || orgId === '') {
      throw new BadRequestError('Organization not found on request');
    }
    return orgId;
  }
}
