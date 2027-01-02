import { answeredConnectionHeaders } from '../../agent-harness/transport/answered-connection';
import { boundApprovalOf } from '../services/conversation/http/approval-binding';
import type { TurnLabel } from '../../agent-harness/domain/turn-labels';
import { requireUsableAgent } from '../utils/agent-turn-access';
import { resolvedProxyHeaders } from '../../agent-harness/transport/resolved-turn-header';
import { NextFunction, Response } from 'express';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import { logMessageOf } from '../../../libs/errors/base.error';
import { BadRequestError } from '../../../libs/errors/http.errors';
import {
  AuthenticatedServiceRequest,
  AuthenticatedUserRequest,
} from '../../../libs/middlewares/types';
import { Logger } from '../../../libs/services/logger.service';
import { logLevelFor } from '../../../libs/utils/error.middleware.utils';
import { abortOnClientClose } from '../../../libs/utils/release-on-close';
import {
  validateNoFormatSpecifiers,
  validateNoXSS,
} from '../../../utils/xss-sanitization';
import { ProjectService } from '../../projects/services/project.service';
import { ProjectDto } from '../../projects/types/project.interfaces';
import { AppConfig } from '../../tokens_manager/config/config';
import { refuseIfDraining } from '../../../libs/repositories/drain';
import { refuseRunWhileShuttingDown } from '../utils/active-runs';
import { StoredId, TurnSession } from '../types/conversation.interfaces';
import { buildAiChatRequest, ChatTarget } from '../utils/ai-chat-payload';
import { mayReceiveMeasurementFrames } from '../../user_management/services/user-admin.service';
import {
  ClientLeftError,
  completeTurn,
  CONVERSATION_ID_HEADER,
} from '../utils/non-streaming-chat';
import { createFirstTurn } from '../utils/first-turn';
import {
  projectCallerFromRequest,
  resolveProjectLink,
} from '../utils/project-context';
import {
  conversationForViewer,
  extractModelInfo,
  searchDegradedMeta,
} from '../utils/utils';
import { hydrateScopedRequestAsUser } from '../utils/scoped-request';
import { connectionLimitOf, viewerOf } from '../utils/viewer-redaction';
import { withoutSourcesRead } from '../services/conversation/privacy/label';
import { callerIdentityOf } from '../../../libs/types/caller-identity';
import {
  aiRequestBody,
  appendFollowUpQuery,
  followUpContext,
  FollowUpBody,
} from '../utils/follow-up-turn';
import { RunLostError } from '../services/conversation/domain/errors';
import { LeaseLostError } from '../services/conversation/turn/run-lease';
import { conversationExtensions } from '../services/conversation/conversation-extensions';
import {
  FirstSendPreparation,
  TurnResponder,
} from '../services/conversation/turn/turn-extension';
import { ConversationTurnDeps } from '../services/conversation/turn/turn-deps';
import {
  holdLease,
  openTurnGate,
  outcomeForError,
  reservedOrBesideGate,
  TurnGate,
  unleasedGate,
} from '../services/conversation/turn/turn-gate';
import {
  outcomeForStatus,
  TurnOutcome,
} from '../services/conversation/turn/turn-lifecycle';
import {
  TurnRun,
  unnamedWordsGiven,
} from '../services/conversation/turn/turn-run';
import { RUN_ID_HEADER } from '../utils/turn-stream';
import { readSessionOf } from '../services/conversation/http/conversation-context';
import { givesEarlierResults } from '../utils/earlier-turns';

const logger = Logger.getInstance({ service: 'Non-streaming chat' });

type ChatRequest = AuthenticatedUserRequest | AuthenticatedServiceRequest;
type TurnMode = 'create' | 'continue';
type TurnHandler = (
  req: ChatRequest,
  res: Response,
  next: NextFunction,
) => Promise<void>;

const targetOf = (req: ChatRequest): ChatTarget =>
  req.params.agentKey
    ? { kind: 'agent', agentKey: req.params.agentKey }
    : { kind: 'assistant' };

/**
 * One handler for the four non-streaming chat routes; `mode` picks between
 * starting a conversation and adding a turn, `:agentKey` between the
 * assistant and a saved agent. Scoped-token callers (`/internal/...`) are
 * resolved to their user first, as the streaming internal routes do.
 */
const nonStreamingTurn =
  (appConfig: AppConfig, mode: TurnMode, deps: ConversationTurnDeps) =>
  async (
    req: ChatRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    if (await refuseIfDraining(res)) return;
    const startTime = Date.now();
    const requestId = req.context?.requestId;
    // `unstarted` until the user's message is stored, so a request that fails earlier leaves the session idle.
    let outcome: TurnOutcome = 'unstarted';
    let gate: TurnGate | undefined;
    const turns = conversationExtensions().turns;
    try {
      refuseRunWhileShuttingDown();
      const body = req.body as Record<string, unknown>;
      const query = body.query;
      // The route validators require it; the guard keeps an unvalidated
      // mount from starting a turn with no question.
      if (typeof query !== 'string' || query.trim() === '') {
        throw new BadRequestError('Query is required');
      }
      validateNoXSS(turns.queryForValidation(query), 'query');
      validateNoFormatSpecifiers(query, 'query');

      await hydrateScopedRequestAsUser(req, appConfig);
      const { userId, orgId } = (req as AuthenticatedUserRequest).user as {
        userId: StoredId;
        orgId: StoredId;
      };

      // Before anything is written: a refusal here leaves the card it answers open.
      const scheduledTurnHeaders =
        mode === 'create'
          ? {}
          : await answeredConnectionHeaders(
              req,
              String(req.params.conversationId),
              boundApprovalOf(req)?.card,
            );

      const target = targetOf(req);
      let preparation: FirstSendPreparation | undefined;
      if (mode === 'create') {
        // Before anything is stored: an agent the caller cannot run gets no conversation.
        await requireUsableAgent(
          req,
          target,
          { userId: String(userId), orgId: String(orgId) },
          appConfig,
          deps.agentAccess,
        );
        preparation = await turns.prepareFirstSend({
          req: req,
          deps,
          target,
          body: body as FollowUpBody,
          mode: 'plain',
        });
      }
      const responder: TurnResponder =
        preparation?.responder ?? turns.responderFor(req, target);
      // A lost lease needs no action here: the answer's fenced write is the one that must fail.
      const onLost = (): void => {
        logger.warn('Run lost its lease during a non-streaming turn', {
          requestId,
          conversationId: req.params.conversationId,
        });
      };
      if (mode !== 'create') {
        gate = openTurnGate(req, onLost);
        if (!gate.lease) {
          gate = await reservedOrBesideGate(
            target.kind === 'agent'
              ? { kind: 'agent', agentKey: target.agentKey }
              : { kind: 'chat' },
            String(req.params.conversationId),
            { orgId: String(orgId), userId: String(userId) },
          );
        }
      }
      const { attachments } = body as FollowUpBody;

      let conversation: TurnSession;
      let previousConversations: unknown[];
      let previousLabel: TurnLabel | undefined;
      let project: ProjectDto | undefined;
      let aiPayload: Record<string, unknown> | undefined;
      let run: TurnRun;
      if (mode === 'create') {
        const link = await resolveProjectLink(
          target,
          String(orgId),
          String(userId),
          body,
          projectCallerFromRequest(req, appConfig),
        );
        const turn = await createFirstTurn({
          deps,
          req: req,
          target,
          userId,
          orgId,
          body: body as FollowUpBody,
          attachments,
          link,
          preparation: preparation as FirstSendPreparation,
        });
        if (
          await turns.replyWithoutRun({
            req: req,
            res,
            deps,
            turn,
            mode: 'plain',
            projectId: link.projectId,
            startTime,
            requestId,
          })
        ) {
          return;
        }
        gate = turn.run.lease
          ? holdLease(turn.run.lease, onLost)
          : unleasedGate();
        outcome = 'failed';
        run = turn.run;
        conversation = turn.conversation;
        // A new conversation has no stored history, and history is never taken from the client (CE-19).
        previousConversations = [];
        project = link.project;
      } else {
        // Project context always comes from the session row, never the
        // request body — a follow-up turn cannot move itself into a project.
        const turn = await appendFollowUpQuery({
          req: req,
          target,
          userId,
          orgId,
          body: body as FollowUpBody,
          attachments,
          gate: gate as TurnGate,
        });
        outcome = 'failed';
        run = turn.run;
        conversation = turn.conversation;
        const context = await followUpContext(req, turn, deps);
        ({
          previousConversations,
          project,
          aiPayload,
          historyLabel: previousLabel,
        } = context);
        if (context.sourcesGiven !== undefined)
          run = { ...run, sourcesGiven: context.sourcesGiven };
        // Given what earlier turns' tools returned: the rows this turn writes say so.
        if (
          givesEarlierResults(
            previousConversations as Array<Record<string, unknown>>,
          )
        )
          run = { ...run, earlierResults: true };
      }

      const conversationId = String(conversation._id);
      res.setHeader(CONVERSATION_ID_HEADER, conversationId);
      if (run.lease) res.setHeader(RUN_ID_HEADER, run.lease.runId);
      if (conversation.projectId) {
        void ProjectService.touchActivity(conversation.projectId.toString());
      }

      const turn = await completeTurn({
        target,
        conversation,
        aiBackend: appConfig.aiBackend,
        request: buildAiChatRequest(
          responder.target,
          aiRequestBody(body as FollowUpBody, attachments, run),
          {
            conversationId,
            previousConversations,
            ...(previousLabel !== undefined
              ? { historyLabel: previousLabel }
              : {}),
            ...(mode !== 'create' && run.sourcesGiven !== undefined
              ? { sourcesGiven: run.sourcesGiven }
              : {}),
            ...(mode === 'create' && unnamedWordsGiven(run)),
            isNewConversation: mode === 'create',
            extraPayload: {
              ...turns.aiPayloadFields(conversation),
              ...aiPayload,
            },
            project,
            inProject: conversation.projectId != null,
            guestAgent: responder.respondingAgentKey !== undefined,
            measurementFrames:
              body.includeRetrievalContext === true &&
              (await mayReceiveMeasurementFrames(
                'user' in req ? req.user : undefined,
              )),
          },
        ),
        headers: await resolvedProxyHeaders(req, {
          agentKey:
            responder.target.kind === 'agent'
              ? responder.target.agentKey
              : null,
          conversationId,
        }),
        scheduledTurnHeaders,
        modelInfo: extractModelInfo(body),
        requestId,
        run,
        answer: turns.streamFor(req, deps).answer,
        signal: abortOnClientClose(res),
      });
      outcome = outcomeForStatus(turn.conversation.status as string);
      // Release before replying: a client that sends again on seeing the answer must not meet our lease.
      await gate?.settle(outcome);

      const meta = {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
        ...searchDegradedMeta(turn),
      };
      if (mode === 'create') {
        // The records the run read stay on the server: they are kept only to judge other readers' access.
        const created = turn.conversation as { messages?: unknown };
        const conversation = Array.isArray(created.messages)
          ? { ...created, messages: created.messages.map(withoutSourcesRead) }
          : created;
        res.status(HTTP_STATUS.CREATED).json({ conversation, meta });
      } else {
        // The response carries the stored history: answers the reader lost access to go out hidden. An agent an
        // answer's label names is checked as the caller, a scoped token's person since it was hydrated above.
        const stored = turn.conversation as {
          messages?: Array<{ _id?: unknown; messageType?: string }>;
        };
        const freshId = [...(stored.messages ?? [])]
          .reverse()
          .find((m) => m.messageType === 'bot_response')?._id;
        const conversation = await conversationForViewer(
          appConfig,
          viewerOf(
            userId,
            orgId,
            'user' in req ? connectionLimitOf(req.user) : undefined,
          ),
          turn.conversation as Record<string, unknown> & {
            messages?: unknown;
          },
          {
            freshIds: [freshId],
            identity: callerIdentityOf(req as AuthenticatedUserRequest),
            // As its guard reads it: a thread's rows as its room's, whose people say since when each reads it.
            session: readSessionOf(req),
          },
        );
        res.status(HTTP_STATUS.OK).json({
          conversation,
          recordsUsed: turn.recordsUsed,
          meta: { ...meta, recordsUsed: turn.recordsUsed },
        });
      }
    } catch (error: unknown) {
      logger[logLevelFor(error)]('Non-streaming chat turn failed', {
        requestId,
        mode,
        conversationId: req.params.conversationId,
        // A refusal written for the reader can name people: its log sentence names nobody.
        error:
          error instanceof Error
            ? (logMessageOf(error) ?? error.message)
            : String(error),
        duration: Date.now() - startTime,
      });
      const ended = outcomeForError(error);
      await gate?.settle(ended === 'failed' ? outcome : ended);
      // Nobody is waiting for an answer: a turn its client abandoned is not a server error.
      if (error instanceof ClientLeftError) return;
      next(error instanceof LeaseLostError ? new RunLostError() : error);
    } finally {
      await gate?.settle(outcome);
    }
  };

/** `POST /conversations/create` and `/conversations/internal/create`. */
export const createConversation = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
): TurnHandler => nonStreamingTurn(appConfig, 'create', deps);

/** `POST /conversations/:conversationId/messages` and its `/internal/` twin. */
export const addMessage = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
): TurnHandler => nonStreamingTurn(appConfig, 'continue', deps);

/** `POST /agents/:agentKey/conversations`. */
export const createAgentConversation = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
): TurnHandler => nonStreamingTurn(appConfig, 'create', deps);

/** `POST /agents/:agentKey/conversations/:conversationId/messages`. */
export const addMessageToAgentConversation = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
): TurnHandler => nonStreamingTurn(appConfig, 'continue', deps);
