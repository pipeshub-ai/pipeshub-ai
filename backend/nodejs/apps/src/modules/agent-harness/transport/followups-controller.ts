import { NextFunction, Response } from 'express';
import { z, ZodError } from 'zod';
import { BadRequestError } from '../../../libs/errors/http.errors';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { ExecutionService } from '../application/execution-service';
import { HarnessAuthority } from '../application/harness-authority';
import {
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from '../application/harness-log';
import { RunFollowupsService } from '../application/run-followups-service';
import {
  HarnessUnauthorizedError,
  RunNotCompletedError,
} from '../domain/errors';
import { transportError as internalTransportError } from './internal-controller';
import {
  answerChoicesSchema,
  MAX_FOLLOWUPS,
  offeredFollowupsSchema,
} from '../domain/followups';
import { followupsWaitQuery } from './schemas';
import { transportError as publicError } from './errors';
import { HarnessAttemptRequest, logAuthorityRefusal } from './internal-auth';
import { attemptClaims, transportError } from './internal-controller';
import { viewerScope } from './stream-controller';
import { contract } from '../contracts/zod-contract';

const boundedId = z.string().min(1).max(256);

export const offerFollowupsSchema = z.object({
  params: z.object({ runId: boundedId }),
  body: z
    .object({
      attemptId: boundedId,
      fence: z.number().int().nonnegative(),
      // Up to three questions; none only when a block of choices comes with them (`offeredFollowupsSchema`).
      items: z.array(z.object({ text: z.string() }).strict()).max(MAX_FOLLOWUPS),
      answerChoices: contract(answerChoicesSchema.optional()),
    })
    .strict()
    .superRefine((body, ctx) => {
      const offer = offeredFollowupsSchema.safeParse({
        items: body.items,
        answerChoices: body.answerChoices,
      });
      if (!offer.success)
        ctx.addIssue({ code: 'custom', message: 'invalid follow-ups' });
    }),
});

/**
 * `POST …/internal/runs/:runId/followups` (UX5): the worker stores a
 * completed run's suggested next questions after its terminal commit, with
 * the attempt token that ran it. The first write wins; a retry answers what
 * it stored.
 */
export class AgentHarnessFollowupsController {
  constructor(
    private readonly executions: ExecutionService,
    private readonly authority: HarnessAuthority,
    private readonly logger: HarnessLogger = silentHarnessLogger,
  ) {}

  offer = async (
    req: HarnessAttemptRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const claims = attemptClaims(req);
      const { body } = offerFollowupsSchema.parse({
        params: req.params,
        body: req.body as unknown,
      });
      await this.authority.authorizeAttempt(claims, body);
      const stored = await this.executions.storeFollowups(
        claims.orgId,
        claims.runId,
        body.items,
        body.answerChoices,
      );
      res.status(HTTP_STATUS.OK).json(stored);
    } catch (error) {
      next(this.refused(req, error));
    }
  };

  private refused(req: HarnessAttemptRequest, error: unknown): unknown {
    if (error instanceof HarnessUnauthorizedError) {
      logAuthorityRefusal(this.logger, req, error);
    }
    if (error instanceof ZodError) {
      this.logger.warn(
        'followups.refused',
        harnessLogMeta('followups.refused', {
          orgId: req.harnessAttempt?.orgId,
          runId: req.harnessAttempt?.runId,
          reason: 'invalid_request',
        }),
      );
      return new BadRequestError('Invalid follow-ups');
    }
    if (error instanceof RunNotCompletedError)
      return internalTransportError(error);
    return transportError(error);
  }
}

/** `GET …/runs/:runId/followups?waitMs=` (UX5): the run's owner reads them, waiting up to `waitMs`. */
export class RunFollowupsController {
  constructor(
    private readonly followups: RunFollowupsService,
    private readonly kind: 'agent' | 'chat',
  ) {}

  read = async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const left = new AbortController();
    const onClose = (): void => {
      left.abort();
    };
    res.on('close', onClose);
    try {
      const { waitMs } = followupsWaitQuery.parse(req.query);
      const read = await this.followups.read(
        viewerScope(req, this.kind),
        req.params['runId'] as string,
        waitMs,
        left.signal,
        req.headers.authorization,
      );
      if (left.signal.aborted) return;
      res.setHeader('Cache-Control', 'no-store');
      res.status(HTTP_STATUS.OK).json(read);
    } catch (error) {
      next(publicError(error));
    } finally {
      res.off('close', onClose);
    }
  };
}
