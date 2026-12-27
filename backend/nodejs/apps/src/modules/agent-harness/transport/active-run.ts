import { NextFunction, Request, RequestHandler, Response } from 'express';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { SessionRunService } from '../application/session-run-service';
import {
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from '../application/harness-log';
import { orgHarnessTurnedOff } from '../config';
import { identityString } from './request-identity';
import { maySharedWatch } from './shared-run-watch';
import { runViewAudience } from '../domain/session-audience';
import type { HarnessRun } from '../domain/execution';
import type { SessionExecutionScope } from '../ports/chat-session-repository';
import { waitsOnPerson } from '../domain/run-lists';
import type { ConversationRepository } from '../../../libs/repositories/conversation/types';

/**
 * Adds `conversation.activeRunId` to the conversation GET of a durable
 * session (REPORT 8; the P0.13 follow-up): the run to reattach to, or
 * `null`, saving the client a discovery request per conversation load. A
 * legacy session's response, and every response while the harness is off,
 * is left exactly as it was (L-21). Another person's run is named only to a
 * viewer its stream would let watch it (`maySharedWatch`).
 *
 * With the org's harness turned off nobody can answer a run that waits on a person, so its conversation reads as
 * stopped, not as answering. The run itself is kept: turned on again, its card is back.
 */
export function activeRunIdMiddleware(
  runs: SessionRunService,
  kind: 'agent' | 'chat',
  enabled: () => boolean,
  logger: HarnessLogger = silentHarnessLogger,
  turnedOff: (orgId: string) => Promise<boolean> = orgHarnessTurnedOff,
): RequestHandler {
  return (req: Request, res: Response, next: NextFunction): void => {
    if (!enabled()) {
      next();
      return;
    }
    const user = (req as AuthenticatedUserRequest).user as
      Record<string, unknown> | undefined;
    const orgId = identityString(user?.['orgId']);
    const actorId = identityString(user?.['userId']);
    const sessionId = req.params['conversationId'];
    if (orgId === null || actorId === null || !sessionId) {
      next();
      return;
    }
    runs
      .activeRun({
        orgId,
        actorId,
        sessionId,
        ...(kind === 'agent' ? { agentKey: req.params['agentKey'] } : {}),
      })
      .then(async (run) =>
        run && waitsOnPerson(run) && (await turnedOff(orgId))
          ? { activeRunId: null, stoppedRunId: run.runId }
          : { activeRunId: await watchableRunId(run, actorId) },
      )
      .then((shown) => {
        if (shown.activeRunId !== undefined) {
          const json = res.json.bind(res);
          res.json = (body: unknown) => json(withActiveRun(body, shown));
        }
        next();
      })
      .catch((error: unknown) => {
        logger.warn(
          'run.active_lookup_failed',
          harnessLogMeta('run.active_lookup_failed', {
            orgId,
            sessionId,
            errorType: error instanceof Error ? error.name : typeof error,
            choice: 'response_without_active_run',
          }),
        );
        next();
      });
  };
}

/**
 * The run to reattach to, as the run's stream would let this viewer watch it: another person's run that the build's
 * rule keeps from them (`maySharedWatch`) is no run to them, so their page never follows a stream that reads as
 * missing (404).
 */
async function watchableRunId(
  run: HarnessRun | null | undefined,
  viewerId: string,
): Promise<string | null | undefined> {
  if (run === undefined || run === null) return run;
  if (runViewAudience(run, viewerId) === 'owner') return run.runId;
  const watches = await maySharedWatch({
    orgId: run.orgId,
    sessionId: run.sessionId,
    runId: run.runId,
    viewerId,
    actorId: run.actorId,
  });
  return watches ? run.runId : null;
}

/**
 * Before today's loop takes a turn of an org that turned its harness off: a run that waits on a person holds the
 * conversation `Inprogress`, which would refuse the turn, so the conversation is stopped. Not when a later turn of
 * today's loop is what is in progress. A failed read changes nothing.
 */
export function setAsideWaitingRun(
  runs: Pick<SessionRunService, 'activeRun'>,
  conversations: () => Pick<
    ConversationRepository,
    'findById' | 'recordRunState'
  >,
  turnedOff: (orgId: string) => Promise<boolean> = orgHarnessTurnedOff,
): (scope: SessionExecutionScope) => Promise<void> {
  return async (scope) => {
    try {
      if (!(await turnedOff(scope.orgId))) return;
      const run = await runs.activeRun(scope);
      if (!run || !waitsOnPerson(run)) return;
      const held = await conversations().findById(scope.sessionId);
      if (
        held?.status !== 'Inprogress' ||
        new Date(held.lastActivityAt ?? 0).getTime() > run.updatedAt
      ) {
        return;
      }
      await conversations().recordRunState(scope.sessionId, {
        status: 'Stopped',
      });
    } catch {
      // The turn is then answered as it was: refused while the conversation reads as in progress.
    }
  };
}

/** `stoppedRunId`: the run that reads as stopped, while no later turn of today's loop is what the conversation says. */
function withActiveRun(
  body: unknown,
  shown: { activeRunId?: string | null; stoppedRunId?: string },
): unknown {
  if (body === null || typeof body !== 'object') return body;
  const conversation = (body as { conversation?: unknown }).conversation;
  if (conversation === null || typeof conversation !== 'object') return body;
  const { status, messages } = conversation as {
    status?: unknown;
    messages?: Array<{ runId?: unknown }>;
  };
  const latest = messages?.[messages.length - 1];
  const stopped =
    shown.stoppedRunId !== undefined &&
    status === 'Inprogress' &&
    (latest === undefined || latest.runId === shown.stoppedRunId);
  return {
    ...body,
    conversation: {
      ...conversation,
      ...(stopped ? { status: 'Stopped' } : {}),
      activeRunId: shown.activeRunId,
    },
  };
}
