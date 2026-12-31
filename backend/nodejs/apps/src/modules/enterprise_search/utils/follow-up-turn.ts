import { searchedScopeOf } from './ai-chat-payload';
import type { TurnLabel } from '../../agent-harness/domain/turn-labels';
import { historyLabel } from '../../../libs/repositories/agent-harness/history-source/mongo';
import {
  AuthenticatedServiceRequest,
  AuthenticatedUserRequest,
} from '../../../libs/middlewares/types';
import {
  BadRequestError,
  NotFoundError,
} from '../../../libs/errors/http.errors';
import { CONVERSATION_STATUS } from '../constants/constants';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { MessageDto } from '../../../libs/repositories/conversation';
import { isValidId } from '../../../libs/repositories/ids';
import {
  IAIModel,
  ICardAnswer,
  IChatAttachmentRef,
  IMessage,
  StoredId,
} from '../types/conversation.interfaces';
import { AppConfig } from '../../tokens_manager/config/config';
import { joinLabels } from '../../agent-harness/domain/turn-labels';
import { withUnnamedWords } from '../../agent-harness/domain/sources-given';
import {
  isThreadTurn,
  repeatsThread,
} from '../services/conversation/http/thread-turn';
import { conversationGrantOf } from '../services/conversation/http/conversation-context';
import {
  inShortTransaction,
  sentRunId,
  TurnRun,
} from '../services/conversation/turn/turn-run';
import { ConversationTurnDeps } from '../services/conversation/turn/turn-deps';
import { conversationExtensions } from '../services/conversation/conversation-extensions';
import {
  AppendedTurn,
  FollowUpAppendInput,
  FollowUpContext,
  TurnBody,
} from '../services/conversation/turn/turn-extension';
import {
  loadProjectForSession,
  projectCallerFromRequest,
} from './project-context';
import {
  appendMessages,
  asTurnSession,
  buildUserQueryMessage,
  storedScopeOf,
  formatPreviousConversations,
  keptCardReply,
  mirrorModelInfo,
  patchTurnSession,
  setCardAnswers,
} from './utils';
import {
  givenWithPicks,
  historyCardAccess,
  historyForModel,
  newReadable,
  sourcesGivenBy,
  viewerOf,
  type Readable,
} from './viewer-redaction';
import { answersOnlyTurns, readByOthers } from './earlier-turns';
import {
  includableRows,
  type ReaderSession,
} from '../services/conversation/privacy/visibility';

export type {
  AppendedTurn,
  FollowUpAppendInput,
  FollowUpContext,
} from '../services/conversation/turn/turn-extension';

/** The request fields that describe the user's message. */
export interface FollowUpBody extends Partial<IAIModel>, TurnBody {
  query: string;
  appliedFilters?: Parameters<typeof buildUserQueryMessage>[1];
  attachments?: IChatAttachmentRef[];
  resume?: { toolCallMessageId: string };
  /** A card reply's option ids; kept only as far as they check against the conversation's saved cards. */
  answers?: ICardAnswer[];
  /** Set by the server (`keptCardReply`): whether text typed after a card answers it. Never taken from the client. */
  openCardReply?: boolean;
  [field: string]: unknown;
}

/** The user and org a turn runs as: the session user, or the scoped token's subject on an internal route. */
export function turnCallerOf(
  req: AuthenticatedUserRequest | AuthenticatedServiceRequest,
): { userId: StoredId; orgId: StoredId } {
  const caller = (
    'user' in req
      ? // eslint-disable-next-line @typescript-eslint/no-unnecessary-type-assertion -- tsc needs it: with Express's own `user` type, `in` does not narrow req
        (req as AuthenticatedUserRequest).user
      : (req as AuthenticatedServiceRequest).tokenPayload
  ) as { userId?: StoredId; orgId?: StoredId } | undefined;
  if (!caller?.userId) {
    throw new BadRequestError('User ID is required');
  }
  if (!caller.orgId) {
    throw new BadRequestError('Organization ID is required');
  }
  return { userId: caller.userId, orgId: caller.orgId };
}

const idOf = (value: StoredId): string | undefined =>
  isValidId(String(value)) ? String(value) : undefined;

/** Appends the caller's `user_query` to an existing conversation and moves the session to `Inprogress`, unless another run has it, as one write. */
export async function appendPlainFollowUp(
  input: FollowUpAppendInput,
): Promise<AppendedTurn> {
  const { req, target } = input;
  const body = input.body as FollowUpBody;
  const grant = conversationGrantOf(req);
  const row = await getConversationRepository().findLive(
    target.kind === 'agent'
      ? { kind: 'agent', agentKey: target.agentKey }
      : { kind: 'chat' },
    String(grant.session._id),
    String(input.orgId),
  );
  if (!row) {
    throw new NotFoundError('Conversation not found');
  }
  const conversation = asTurnSession(row);

  conversation.status = CONVERSATION_STATUS.INPROGRESS;
  conversation.failReason = undefined;
  mirrorModelInfo(conversation, body as IAIModel);
  const now = Date.now();
  conversation.lastActivityAt = now;

  const authorUserId = idOf(input.userId);
  const userMessage = buildUserQueryMessage(
    body.query,
    storedScopeOf(body, conversation.projectId != null),
    body.chatMode,
    input.attachments,
    input.command,
    // The run's id too, so its asker can still stop it after a reload.
    {
      authorUserId,
      ...sentRunId(body),
      ...(body.openCardReply !== undefined && {
        openCardReply: body.openCardReply,
      }),
    },
    body.reasoningEffort,
    // Checked against the conversation's saved cards before any extension appends (`appendFollowUpQuery`).
    body.answers,
  );
  const sessionPatch = {
    status: CONVERSATION_STATUS.INPROGRESS,
    clearFailReason: true,
    lastActivityAt: now,
    modelInfo: body as IAIModel,
  };
  const userRow = await inShortTransaction(async (tx): Promise<MessageDto> => {
    const [stored] = await appendMessages(
      conversation._id,
      conversation.orgId,
      [userMessage],
      tx,
      input.gate,
    );
    if (
      !stored ||
      !(await patchTurnSession(
        conversation,
        sessionPatch,
        input.gate.beside ? { beside: true } : {},
        tx,
      ))
    ) {
      throw new NotFoundError('Conversation not found');
    }
    return stored;
  });
  return {
    conversation,
    userRow,
    run: {
      ...(input.gate.hold && { hold: input.gate.hold }),
      ...(input.gate.beside && { beside: true }),
      requestedBy: authorUserId,
      inReplyTo: userRow._id,
      ...(repeatsThread(req) && { unnamedWords: true as const }),
      ...sentRunId(body),
    },
  };
}

/**
 * How a turn loads the owner's project when the owner is the caller: their teams count, and a
 * project they can no longer reach is unlinked. Without a request or `appConfig` neither applies,
 * so a team-only grant is not mistaken for lost access.
 */
export const ownerProjectOptions = (
  req: AuthenticatedUserRequest | undefined,
  deps: ConversationTurnDeps,
  conversationId: StoredId,
): Parameters<typeof loadProjectForSession>[3] =>
  req && deps.appConfig
    ? { caller: projectCallerFromRequest(req, deps.appConfig), conversationId }
    : {};

/** What the AI backend is told about the turn: the rows before the user's message, and the owner's project scope. */
export async function plainFollowUpContext(
  turn: AppendedTurn,
  deps: ConversationTurnDeps,
  req?: AuthenticatedUserRequest,
): Promise<FollowUpContext> {
  const { conversation, userRow } = turn;
  // The history's access check runs while the project loads: both come before the first token.
  let label: TurnLabel | undefined;
  const agentKey = (conversation as { agentKey?: unknown }).agentKey;
  const isAgents = typeof agentKey === 'string' && agentKey !== '';
  // A project's own sources are no more its asker's pick than an agent's are.
  const agentChat = isAgents || conversation.projectId != null;
  const sender = viewerOf(
    String(turn.run.requestedBy ?? conversation.userId),
    String(conversation.orgId),
  );
  // That check also says which card options naming a record the sender's model may see.
  const known = newReadable();
  const [{ history, sourcesGiven }, project] = await Promise.all([
    deps.feed
      .historyBefore(conversation._id, userRow.seq, {
        orgId: String(conversation.orgId),
        withLabels: true,
      })
      .then(async (rows) => {
        // What the stored history read (FG2): every row before the question, as regenerate reads it.
        label = historyLabel(rows);
        const given = await historyForSender(deps, turn, rows, { known });
        return {
          history: given,
          sourcesGiven: await givenWithPicks(
            deps.appConfig,
            sender,
            userRow.appliedFilters,
            sourcesGivenBy(sender, rows, given, {
              ownerId: String(conversation.userId),
              ...(isAgents && { agentKey }),
              ...(agentChat && { agentChat }),
            }),
            {
              agentChat,
              sent: searchedScopeOf(req?.body as Record<string, unknown>),
            },
          ),
        };
      }),
    loadProjectForSession(
      conversation.orgId.toString(),
      conversation.userId.toString(),
      conversation.projectId,
      ownerProjectOptions(req, deps, conversation._id),
    ),
  ]);
  // A thread's turn is given none of them, nor their files. What the thread says can still repeat them, so its answer
  // is labelled as made from them, and of more than they name.
  const unnamedWords = repeatsThread(req);
  if (unnamedWords) label = joinLabels([label ?? null, null]);
  const fromThread = isThreadTurn(req);
  const turns = fromThread ? [] : formatPreviousConversations(history, historyCardAccess(known));
  return {
    // In a chat others read, the earlier answers' text only: what their tools returned is never given again.
    previousConversations: readByOthers(conversation)
      ? answersOnlyTurns(turns)
      : turns,
    ...(label !== undefined ? { historyLabel: label } : {}),
    sourcesGiven: unnamedWords ? withUnnamedWords(sourcesGiven) : sourcesGiven,
    // Its access and scope hold; what its people wrote for its chats is no part of the thread.
    project:
      fromThread && project ? { ...project, instructions: undefined } : project,
    ...(fromThread && { aiPayload: { thisRunFilesOnly: true } }),
  };
}

/** The sender's check at the start of a turn gives up after this, and what it could not check goes empty. */
const SENDER_CHECK_TIMEOUT_MS = 5000;

/**
 * Stored rows as the model may be told them by the person who sent the turn: only the rows the reader check lets
 * reach their model (`includableRows`: their own answers while they can still see them, another person's only as
 * text when they replied to it or it restricts nobody), each sealed with its row and version, then the history
 * filter (`historyForModel`), so an answer that used a record they can no longer read goes with no text. Without
 * `deps.appConfig` the access check cannot run, and such an answer goes too.
 */
export const historyForSender = async <M extends IMessage>(
  deps: ConversationTurnDeps,
  turn: AppendedTurn,
  rows: M[],
  opts: {
    replyTargetId?: string;
    identity?: unknown;
    known?: Readable;
    onRequest?: (messageId: string) => boolean;
  } = {},
): Promise<M[]> => {
  const senderId = String(turn.run.requestedBy ?? turn.conversation.userId);
  const orgId = String(turn.conversation.orgId);
  const known = opts.known ?? newReadable();
  const agentKey = (turn.conversation as { agentKey?: unknown }).agentKey;
  // The history filter reads what each answer names (its citations, files and filters) before the seal cuts
  // another person's answer to its text; the two share one access request.
  const filtered = await historyForModel(
    deps.appConfig as AppConfig,
    viewerOf(senderId, orgId),
    rows,
    known,
    {
      agentKey:
        typeof agentKey === 'string' && agentKey !== '' ? agentKey : undefined,
      ownerId: String(turn.conversation.userId),
    },
  );
  return includableRows(
    {
      userId: senderId,
      orgId,
      member: true,
      ...(opts.identity !== undefined && { identity: opts.identity }),
    },
    turn.conversation as unknown as ReaderSession,
    filtered,
    {
      known,
      // A service agent's answer the filter emptied for the agent's own sources goes by its label (`unfiltered`).
      unfiltered: rows,
      timeoutMs: SENDER_CHECK_TIMEOUT_MS,
      ...(deps.appConfig !== undefined && {
        appConfig: deps.appConfig,
      }),
      // The sender is running this chat's agent now: its own guard let them.
      ...(typeof agentKey === 'string' &&
        agentKey !== '' && { usableAgents: [agentKey] }),
      ...(opts.replyTargetId !== undefined && {
        replyTargetId: opts.replyTargetId,
      }),
      ...(opts.onRequest !== undefined && { onRequest: opts.onRequest }),
      // A turn that holds the chat writes what it is kept to: a row kept to anyone else is no part of its history.
      ...(turn.run.lease !== undefined && {
        keptTo: turn.run.agentUsersOnly ?? [],
      }),
    },
  );
};

/** Appends the caller's message to the conversation, through the turn extension. */
export const appendFollowUpQuery = async (
  input: FollowUpAppendInput,
): Promise<AppendedTurn> => {
  await keepCardReply(input);
  return conversationExtensions().turns.appendFollowUp(input);
};

/**
 * The reply's option ids count only as far as they check against the cards saved on this conversation, and after a
 * card of records its text is the one built from them (never a record's text a client sent). Rewrites the body every
 * extension stores and the AI backend is sent, so an id the client made up is never stored or passed on.
 */
const keepCardReply = async (input: FollowUpAppendInput): Promise<void> => {
  const body = input.body as FollowUpBody;
  const reply = await keptCardReply(
    String(conversationGrantOf(input.req).session._id),
    String(input.orgId),
    body.query,
    Array.isArray(body.answers) ? body.answers : undefined,
  );
  body.query = reply.query;
  setCardAnswers(body, reply.answers);
  // Decided here, from the saved card, whatever the client sent: stored with the message and sent to the AI backend.
  if (reply.openCardReply === undefined)
    Reflect.deleteProperty(body, 'openCardReply');
  else body.openCardReply = reply.openCardReply;
};

/** What the AI backend is told about a follow-up, through the turn extension. */
export const followUpContext = (
  req: AuthenticatedUserRequest,
  turn: AppendedTurn,
  deps: ConversationTurnDeps,
): Promise<FollowUpContext> =>
  conversationExtensions().turns.followUpContext(req, turn, deps);

/** The request body for the AI backend: with a lease the Node-minted run id replaces the client's and `resume` has been checked; without one neither is trusted. */
export const aiRequestBody = (
  body: FollowUpBody,
  attachments: IChatAttachmentRef[] | undefined,
  run: TurnRun,
): Record<string, unknown> => {
  return {
    ...body,
    attachments,
    ...(run.lease ? { runId: run.lease.runId } : { resume: undefined }),
  };
};
