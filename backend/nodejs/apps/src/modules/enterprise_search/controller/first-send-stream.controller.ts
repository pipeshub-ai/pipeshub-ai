import { unnamedWordsGiven } from '../services/conversation/turn/turn-run';
import { NextFunction, Response } from 'express';
import { ProjectService } from '../../projects/services/project.service';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { AICommandOptions } from '../../../libs/commands/ai_service/ai.service.command';
import { BadRequestError } from '../../../libs/errors/http.errors';
import {
  AuthenticatedServiceRequest,
  AuthenticatedUserRequest,
} from '../../../libs/middlewares/types';
import { Logger } from '../../../libs/services/logger.service';
import { catchAsync } from '../../../libs/middlewares/catch-async.middleware';
import { refuseIfDraining } from '../../../libs/repositories/drain';
import { AppConfig } from '../../tokens_manager/config/config';
import { resolvedProxyHeaders } from '../../agent-harness/transport/resolved-turn-header';
import {
  scheduledTurnDetachMs,
  scheduledTurnHeaders,
} from '../../agent-harness/transport/scheduled-turn-mark';
import { attachedDashboardPayload } from '../../dashboards/middlewares/attach-dashboard.middleware';
import { expandedChatCommand } from '../utils/chat-command';
import { RunLostError } from '../services/conversation/domain/errors';
import {
  extendedTurnFor,
  readSessionOf,
} from '../services/conversation/http/conversation-context';
import { LeaseLostError } from '../services/conversation/turn/run-lease';
import { ConversationTurnDeps } from '../services/conversation/turn/turn-deps';
import { conversationExtensions } from '../services/conversation/conversation-extensions';
import {
  holdLease,
  outcomeForError,
  TurnGate,
  unleasedGate,
} from '../services/conversation/turn/turn-gate';
import { AGUI_PROTOCOL, AGUIEventType, frameAGUI } from '../utils/agui';
import { startAIStream } from '../utils/ai-stream';
import { buildAiChatRequest, ChatTarget } from '../utils/ai-chat-payload';
import { mayReceiveMeasurementFrames } from '../../user_management/services/user-admin.service';
import { userFacingChatError } from '../utils/chat-error-messages';
import { emitTurnStarted } from '../utils/compare-turn';
import { createFirstTurn } from '../utils/first-turn';
import { requireUsableAgent } from '../utils/agent-turn-access';
import {
  aiRequestBody,
  FollowUpBody,
  turnCallerOf,
} from '../utils/follow-up-turn';
import {
  projectCallerFromRequest,
  resolveProjectLink,
} from '../utils/project-context';
import { refuseRunWhileShuttingDown } from '../utils/active-runs';
import {
  attachUpstreamAbort,
  DETACHED_RUN_MAX_MS,
} from '../utils/stream-lifecycle';
import { ChatStreamRun } from '../utils/chat-stream-run';
import {
  TurnStreamPump,
  writeConversationCreated,
  writeSseHead,
} from '../utils/turn-stream';
import {
  conversationForViewer,
  extractModelInfo,
  aliveDuring,
  keepRunAlive,
  streamFrameOf,
} from '../utils/utils';
import { liveSourcesFor } from '../utils/own-answers';
import { connectionLimitOf, viewerOf } from '../utils/viewer-redaction';
import { callerIdentityOf } from '../../../libs/types/caller-identity';

const logger = Logger.getInstance({ service: 'First-send stream' });

type TurnRequest = AuthenticatedUserRequest | AuthenticatedServiceRequest;

/**
 * The streaming first send for a chat (`/stream`) or an agent (`/:agentKey/conversations/stream`):
 * creates the conversation with the caller's first message, relays the AI backend's stream, and
 * saves the answer. Under an extended guard policy the turn extension's checks run and the session
 * may be born holding the run's lease, both before any SSE header; otherwise the stream opens first.
 */
export const firstSendStream = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
  kind: ChatTarget['kind'],
): ((req: TurnRequest, res: Response, next?: NextFunction) => Promise<void>) =>
  catchAsync<TurnRequest>(async (req, res, next): Promise<void> => {
    refuseRunWhileShuttingDown();
    if (await refuseIfDraining(res)) return;
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    const body = req.body as FollowUpBody;
    if (!body.query) {
      throw new BadRequestError('Query is required');
    }
    const { agentKey } = req.params;
    const { userId, orgId } = turnCallerOf(req);
    const extended = extendedTurnFor(req);
    const turns = conversationExtensions().turns;
    // Before any SSE header.
    turns.screenFirstSend(req, body);
    const target: ChatTarget =
      kind === 'agent'
        ? { kind: 'agent', agentKey: agentKey as string }
        : { kind: 'assistant' };
    // Before anything is stored: an agent the caller cannot run gets no conversation.
    await requireUsableAgent(
      req,
      target,
      { userId: String(userId), orgId: String(orgId) },
      appConfig,
      deps.agentAccess,
    );

    // The heartbeat and the client's close can fire before the pump exists, so they reach it through this holder.
    const live: { pump?: TurnStreamPump; lost: boolean } = { lost: false };
    let gate: TurnGate = unleasedGate();
    // Once the request is checked: a throw before this point reaches the error middleware as it is.
    const streamRun = new ChatStreamRun(req, res);
    // A schedule's turn has no browser: it is detached from the start, its firing's deadline the cap (ADR-SCH-02 D3).
    const scheduledDetachMs = scheduledTurnDetachMs(req);
    const upstreamAbort = attachUpstreamAbort(
      res,
      () => {
        void live.pump?.onDisconnect();
      },
      scheduledDetachMs ?? DETACHED_RUN_MAX_MS,
      { detached: scheduledDetachMs !== null },
    );

    try {
      const preparation = await turns.prepareFirstSend({
        req: req,
        deps,
        target,
        body,
        mode: 'stream',
      });
      const { responder } = preparation;
      // Before the stream opens, so a project the caller cannot use is refused
      // with its own status rather than a 200 stream that ends in RUN_ERROR.
      const link = await resolveProjectLink(
        target,
        String(orgId),
        String(userId),
        body,
        projectCallerFromRequest(req, appConfig),
      );
      // Without a lease nothing else can reject the turn before streaming, so the stream opens here.
      if (!extended) writeSseHead(res);

      const { attachments } = body;
      const turn = await createFirstTurn({
        deps,
        req: req,
        target,
        userId,
        orgId,
        body,
        attachments,
        link,
        preparation,
        command: expandedChatCommand(res),
      });
      const { conversation, run } = turn;
      gate = run.lease
        ? holdLease(run.lease, () => {
            live.lost = true;
            void live.pump?.onLost();
          })
        : unleasedGate();
      const conversationId = String(conversation._id);
      streamRun.bind({ conversationId, agentKey });
      if (
        await turns.replyWithoutRun({
          req: req,
          res,
          deps,
          turn,
          mode: 'stream',
          projectId: link.projectId,
          startTime,
          requestId,
        })
      ) {
        return;
      }
      logger.debug('Initial conversation created', {
        requestId,
        conversationId,
        userId,
        agentKey,
      });

      // With a lease every 4xx so far was JSON; from here on failures are SSE frames.
      if (extended) writeSseHead(res, run.lease?.runId);
      writeConversationCreated(res, {
        conversationId,
        title: conversation.title || undefined,
        projectId: link.projectId,
        runId: run.lease?.runId,
        ...turns.createdFrameFields(req),
      });
      if (kind === 'assistant') {
        await emitTurnStarted(res, body, conversationId, () =>
          Promise.resolve(String(turn.userRow._id)),
        );
      }

      const pump = new TurnStreamPump({
        res,
        streamRun,
        requestId,
        startTime,
        orgId,
        conversation,
        run,
        gate,
        modelInfo: extractModelInfo(body),
        agent: kind === 'agent',
        upstreamAbort,
        extension: turns.streamFor(req, deps),
        question: turn.userRow,
        frame: streamFrameOf(req),
        liveSources: liveSourcesFor(
          appConfig,
          viewerOf(
            userId,
            orgId,
            'user' in req ? connectionLimitOf(req.user) : undefined,
          ),
          String(conversation._id),
        ),
        // Provenance (Author, Last modified by) is never stored, so the first answer's citations get the caller's as a
        // fetch and a follow-up's final frame give them.
        finalView: (saved, answerId) =>
          conversationForViewer(
            appConfig,
            viewerOf(
              userId,
              orgId,
              'user' in req ? connectionLimitOf(req.user) : undefined,
            ),
            saved,
            {
              freshIds: [answerId],
              ...('user' in req && { identity: callerIdentityOf(req) }),
              session: readSessionOf(req),
            },
          ),
      });
      live.pump = pump;
      if (live.lost) {
        await pump.onLost();
        return;
      }

      const aiRequest = buildAiChatRequest(
        responder.target,
        aiRequestBody(body, attachments, run),
        {
          conversationId,
          // A new conversation has no stored history; history is never taken from the client (CE-19).
          previousConversations: [],
          ...unnamedWordsGiven(run),
          isNewConversation: true,
          extraPayload: {
            ...turns.aiPayloadFields(conversation),
            ...attachedDashboardPayload(res),
          },
          project: link.project,
          inProject: link.projectId != null,
          guestAgent: responder.respondingAgentKey !== undefined,
          measurementFrames:
            body.includeRetrievalContext === true &&
            (await mayReceiveMeasurementFrames(
              'user' in req ? req.user : undefined,
            )),
        },
      );
      if (link.projectId) {
        void ProjectService.touchActivity(link.projectId);
      }
      const aiCommandOptions: AICommandOptions = {
        uri: `${appConfig.aiBackend}${aiRequest.path}/stream`,
        method: HttpMethod.POST,
        headers: {
          ...(await resolvedProxyHeaders(req, {
            agentKey:
              responder.target.kind === 'agent'
                ? responder.target.agentKey
                : null,
            conversationId,
          })),
          'Content-Type': 'application/json',
        },
        body: { ...aiRequest.payload, protocol: AGUI_PROTOCOL },
        scheduledTurnHeaders: scheduledTurnHeaders(req),
      };

      // Opening failed: no stream will ever close the detached cap, so it is ended here (a scheduled turn's).
      const stream = await aliveDuring(
        streamRun.open(() =>
          startAIStream(
            aiCommandOptions,
            responder.target.kind === 'agent'
              ? 'Agent Chat Stream'
              : 'Chat Stream',
            upstreamAbort.signal,
          ),
        ),
        conversation._id,
        undefined,
        gate.lease,
      ).catch((error: unknown) => {
        upstreamAbort.dispose();
        throw error;
      });
      if (!stream) {
        upstreamAbort.dispose();
        // The lost-lease or abandon path already ended the turn.
        if (upstreamAbort.isAborted()) return;
        // eslint-disable-next-line no-restricted-syntax -- our fault, not the caller's: answered as the 500 sentence
        throw new Error('Failed to get stream from AI service');
      }
      upstreamAbort.bindStream(stream);
      keepRunAlive(stream, conversation._id, undefined, gate.lease);
      pump.attach(stream);
    } catch (error: unknown) {
      if (live.pump) {
        await live.pump.fail(error);
        return;
      }
      streamRun.end({ kind: 'failed', error });
      // No turn ran (or its conversation could not be reached), so the lease, if any, goes back as it was.
      await gate.settle(outcomeForError(error));
      if (!res.headersSent && next) {
        next(error instanceof LeaseLostError ? new RunLostError() : error);
        return;
      }
      if (!res.headersSent) {
        res.writeHead(500, {
          'Content-Type': 'text/event-stream; charset=utf-8',
        });
      }
      res.write(
        frameAGUI(AGUIEventType.RUN_ERROR, {
          message: userFacingChatError(error),
          code: 'internal_error',
        }),
      );
      res.end();
    }
  });
