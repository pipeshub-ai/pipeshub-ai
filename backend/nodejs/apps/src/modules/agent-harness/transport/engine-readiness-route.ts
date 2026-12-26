import { NextFunction, Request, Response } from 'express';
import { Container } from 'inversify';
import { z } from 'zod';
import { NotFoundError } from '../../../libs/errors/http.errors';
import { getIdentityPort } from '../../../libs/repositories/identity';
import type { CodingEngineSetup } from '../application/engine-setup';
import type { CodingEngineView } from '../contracts/generated/ext/pipeshub/api/coding-engine-view';
import { asWorkerNamedOrg } from './internal-auth';
import { codingEngines } from './model-account-routes';
import { transportError } from './errors';

export const ENGINE_READINESS_PATH = '/engine-readiness';

/**
 * The operator's engine-readiness CLI (ENGINE-SETUP) asks this from inside the app container with the deployment's
 * worker credential. `orgId` names the org; without it, the install's oldest org (a single-org install's only one).
 * `fresh=1` asks the sandbox broker again rather than its answer of the last 30 s.
 */
export const engineReadinessSchema = z.object({
  query: z
    .object({
      orgId: z
        .string()
        .regex(/^[A-Za-z0-9_-]{1,64}$/)
        .optional(),
      fresh: z.literal('1').optional(),
    })
    .strict(),
});

/** What the route answers: the org's setup as an admin sees it, and each engine's own reason when it could be read. */
export interface EngineReadinessAnswer {
  orgId: string;
  setup: CodingEngineSetup;
  engines?: CodingEngineView['engines'];
}

export const NO_ORG_MESSAGE = 'This install has no organization yet';

/** The setup as an org admin's view shows it: the operator is the one who runs the server commands. */
export function engineReadinessHandler(container: Container) {
  return async (
    req: Request,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const query = req.query as z.infer<typeof engineReadinessSchema>['query'];
      const orgId = query.orgId ?? (await getIdentityPort().oldestOrgId());
      if (orgId === null) throw new NotFoundError(NO_ORG_MESSAGE);
      const service = codingEngines(container);
      if (query.fresh === '1') service.forgetAvailability();
      const answer = await asWorkerNamedOrg(
        orgId,
        async (): Promise<EngineReadinessAnswer> => {
          const [setup, engines] = await Promise.all([
            service.setup(orgId, { admin: true }),
            // The reasons are extra: models that cannot be read leave them out, and setup says models are unknown.
            service.engines(orgId).catch(() => null),
          ]);
          return { orgId, setup, ...(engines !== null ? { engines } : {}) };
        },
      );
      res.status(200).json(answer);
    } catch (error) {
      next(transportError(error));
    }
  };
}
