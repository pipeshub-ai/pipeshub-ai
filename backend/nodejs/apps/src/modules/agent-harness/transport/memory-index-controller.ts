import { NextFunction, Request, RequestHandler, Response } from 'express';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import type { MemoryIndexAuthority } from '../application/memory-index/memory-index-authority';
import {
  memoryIndexChangesSchema,
  memoryIndexItemsSchema,
  memoryIndexListingSchema,
  memoryIndexOwnersSchema,
} from './schemas';
import { asWorkerNamedOrg } from './internal-auth';

/**
 * The memory projector's reads of its authority (MEM-V2 V1.3), on the internal listener with the worker credential.
 * The org is the path's: the credential is the deployment's, so each read runs as the org it names. Anything that
 * cannot be read is a 503, never an empty answer: the projector then leaves the index as it is and tries again.
 */
export class AgentHarnessMemoryIndexController {
  constructor(private readonly authority: MemoryIndexAuthority) {}

  private answer(read: (req: Request) => Promise<unknown>): RequestHandler {
    return async (req: Request, res: Response, next: NextFunction) => {
      const orgId =
        typeof req.params['orgId'] === 'string' ? req.params['orgId'] : null;
      try {
        const body =
          orgId === null
            ? await read(req)
            : await asWorkerNamedOrg(orgId, () => read(req));
        res.setHeader('Cache-Control', 'no-store');
        res.status(HTTP_STATUS.OK).json(body);
      } catch (error) {
        // The error middleware writes the one line; the cause's class only, never its text.
        next(
          new ServiceUnavailableError("Memory's parts cannot be read", {
            errorType: error instanceof Error ? error.name : typeof error,
          }),
        );
      }
    };
  }

  orgs = this.answer(async () => ({ orgIds: await this.authority.orgs() }));

  deletedOrgs = this.answer(async () => ({
    orgIds: await this.authority.deletedOrgs(),
  }));

  partitions = this.answer(async (req) => ({
    partitionKeys: await this.authority.partitions(String(req.params['orgId'])),
  }));

  owners = this.answer(async (req) => {
    const { body } = memoryIndexOwnersSchema.parse(req);
    return {
      partitionKeys: await this.authority.existing(
        String(req.params['orgId']),
        body.partitionKeys,
      ),
    };
  });

  items = this.answer(async (req) => {
    const { body } = memoryIndexItemsSchema.parse(req);
    return {
      items: await this.authority.read(
        String(req.params['orgId']),
        body.partitionKey,
        body.itemIds,
      ),
    };
  });

  changes = this.answer(async (req) => {
    const { query } = memoryIndexChangesSchema.parse(req);
    const page = await this.authority.changes(
      String(req.params['orgId']),
      query.partitionKey,
      query.after,
    );
    return {
      feed: page === null ? null : { seq: page.seq, itemIds: page.contentKeys },
    };
  });

  listing = this.answer(async (req) => {
    const { query } = memoryIndexListingSchema.parse(req);
    return this.authority.list(
      String(req.params['orgId']),
      query.partitionKey,
      query.cursor ?? null,
      query.limit,
    );
  });
}
