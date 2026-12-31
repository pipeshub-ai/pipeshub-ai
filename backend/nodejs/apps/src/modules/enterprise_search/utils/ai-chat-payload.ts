import {
  sourcesGivenToRun,
  type SourcesGiven,
} from '../../agent-harness/domain/sources-given';
import type { TurnLabel } from '../../agent-harness/domain/turn-labels';
import { turnDatesOf } from '../../../libs/validators/turn-dates';
import { ProjectDto } from '../../projects/types/project.interfaces';
import { applyProjectScope, asksNoSources } from './project-context';
import {
  broughtWithQuestion,
  filtersWithRecordIds,
  storedScopeOf,
} from './stored-scope';
import { chosenAnswerChoiceOf } from './answer-choice-turn';

export const parseChatMode = (
  requestChatMode?: string,
): { chatMode: string; agentMode: boolean } => {
  let chatMode: string = requestChatMode || 'quick';
  let agentMode: boolean = false;

  if (chatMode.includes('agent')) {
    chatMode = chatMode.split(':')[1] || 'quick';
    agentMode = true;
  }

  return { chatMode, agentMode };
};

// Forwards the user-selected tool list to the AI payload when the client
// explicitly sent `tools`. Omitting it tells Python to use all configured
// tools (Python receives None); sending `[]` disables tools entirely.
export const assignToolsToPayload = (
  payload: Record<string, unknown>,
  tools: unknown,
): void => {
  if (tools !== undefined) {
    payload.tools = Array.isArray(tools) ? tools : [];
  }
};

/** Forward Slack / internal caller display name and email to the AI backend for LLM user context.
 * Never an identity: a run answers as the authenticated caller, whatever these say.
 */
export const assignCallerContextToAiPayload = (
  payload: Record<string, unknown>,
  body: Record<string, unknown>,
): void => {
  const rawName = body.callerDisplayName;
  if (typeof rawName === 'string' && rawName.trim()) {
    payload.callerDisplayName = rawName.trim();
  }
  const rawEmail = body.callerEmail;
  if (typeof rawEmail === 'string' && rawEmail.trim()) {
    payload.callerEmail = rawEmail.trim();
  }
};

/**
 * Forward `agentCapabilities` from the request body to the AI backend payload.
 * Only passes through when the value is a non-null object — ignores scalars and arrays.
 * Capability booleans narrow what the Python backend enables; they never expand permissions.
 */
export const assignAgentCapabilitiesToPayload = (
  payload: Record<string, unknown>,
  body: Record<string, unknown>,
): void => {
  const caps = body.agentCapabilities;
  if (
    caps !== null &&
    caps !== undefined &&
    typeof caps === 'object' &&
    !Array.isArray(caps)
  ) {
    payload.agentCapabilities = caps;
  }
};

/**
 * Forward the opt-in retrieval-context flag. Deliberately NOT folded into
 * `assignAgentCapabilitiesToPayload`: that one is only called in agent mode,
 * and this flag has to reach Python on every stream mode — `internal_search`
 * most of all, since that is the mode evaluations measure. Omitted when
 * absent so Python sees no key rather than an explicit false.
 */
export const assignRetrievalContextToPayload = (
  payload: Record<string, unknown>,
  body: Record<string, unknown>,
  // `mayReceiveMeasurementFrames` for the caller: a member's flag is dropped.
  allowed: boolean,
): void => {
  if (allowed && body.includeRetrievalContext === true) {
    payload.includeRetrievalContext = true;
  }
};

/**
 * Forward `keywordSearchBudget` (`short` | `full`) to every chat mode: it sets
 * how long a search waits for the keyword pattern match, and every mode can
 * search. Omitted when absent, so Python keeps its default full wait.
 */
export const assignKeywordSearchBudgetToPayload = (
  payload: Record<string, unknown>,
  body: Record<string, unknown>,
): void => {
  const budget = body.keywordSearchBudget;
  if (budget === 'short' || budget === 'full') {
    payload.keywordSearchBudget = budget;
  }
};

/**
 * Forward the turn's date bounds (`createdAfter`, `createdBefore`, `modifiedAfter`, `modifiedBefore`) to every
 * chat mode, as the AI service's request filters; the turn's search and `find_records` stay inside them.
 * Omitted when absent, so a turn without them sends the payload it always did.
 */
export const assignTurnDatesToPayload = (
  payload: Record<string, unknown>,
  body: Record<string, unknown>,
): void => {
  Object.assign(payload, turnDatesOf(body));
};

/**
 * Forward `codeVectorScope` (`units` | `summary`) to every chat mode: `summary`
 * searches a code file by its record summary alone. Omitted when absent or
 * unknown, so Python searches every point as before.
 */
export const assignCodeVectorScopeToPayload = (
  payload: Record<string, unknown>,
  body: Record<string, unknown>,
): void => {
  const scope = body.codeVectorScope;
  if (scope === 'units' || scope === 'summary') {
    payload.codeVectorScope = scope;
  }
};

/** Which AI-backend chat a turn is for: the assistant, or one saved agent. */
export type ChatTarget =
  { kind: 'assistant' } | { kind: 'agent'; agentKey: string };

export interface AiChatTurnContext {
  conversationId?: string;
  previousConversations: unknown[];
  /** What `previousConversations` read (FG2): today's loop decides its flow guard from it; absent is unknown. */
  historyLabel?: TurnLabel;
  /** What the answers in `previousConversations` used: a file the turn makes can repeat them. Absent is unknown. */
  sourcesGiven?: SourcesGiven;
  /** Set on the turn that creates the conversation. */
  isNewConversation: boolean;
  project?: ProjectDto;
  /** The chat is in a project, also when `project` could not be loaded (`asksNoSources`). */
  inProject: boolean;
  /** Fields the turn extension adds to the payload. */
  extraPayload?: Record<string, unknown>;
  /** Another agent answers this turn: the caller's assistant-side `tools` and capabilities are not its settings and are not forwarded. */
  guestAgent?: boolean;
  /** The caller may receive the run's measurement frames (`mayReceiveMeasurementFrames`). */
  measurementFrames: boolean;
}

export interface AiChatRequest {
  /** Path on the AI backend, without the `/stream` suffix. */
  path: string;
  payload: Record<string, unknown>;
}

const nullable = (value: unknown): unknown => value || null;

/** What the turn of a request searches, which its question may not show as picked. */
export const searchedScopeOf = (
  body: Record<string, unknown> | undefined,
): ReturnType<typeof storedScopeOf> =>
  storedScopeOf({ filters: body && filtersWithRecordIds(body) });

/** The card a follow-up answers; the AI backend ignores it until it reads it. */
const resumeOf = (
  body: Record<string, unknown>,
  context: AiChatTurnContext,
): { resume?: { toolCallMessageId: string } } => {
  const id = (body.resume as { toolCallMessageId?: unknown } | undefined)
    ?.toolCallMessageId;
  return !context.isNewConversation && typeof id === 'string'
    ? { resume: { toolCallMessageId: id } }
    : {};
};

/**
 * The AI-backend request for one chat turn, shared by the streaming and
 * non-streaming routes so both send Python the same fields.
 *
 * An assistant turn whose `chatMode` is `agent` / `agent:<mode>` runs on the
 * universal agent (`agentIdPlaceholder`); every other assistant turn runs on
 * `/chat`. The project's tool scope is applied after the request's own
 * `tools`, so a project always narrows what the caller asked for.
 */
/**
 * The answer to a tool approval card, for the agent paths (where MCP and toolset tools run), with the row of
 * the card it answers (`cardRowId`) that the turn guard bound it to: the AI backend runs the call only while
 * the history it is sent still gives the model that row.
 */
const assignToolApprovalToPayload = (
  payload: Record<string, unknown>,
  body: Record<string, unknown>,
): void => {
  if (body.toolApproval && typeof body.toolApproval === 'object') {
    payload.toolApproval = body.toolApproval;
  }
};

/**
 * The option ids a card reply picked (`answers`), on every path: the assistant's and an agent's chats both show
 * cards. Python checks them against the card it saved before it uses them.
 */
export const assignCardAnswersToPayload = (
  payload: Record<string, unknown>,
  body: Record<string, unknown>,
): void => {
  if (Array.isArray(body.answers) && body.answers.length > 0) {
    payload.answers = body.answers;
  }
  // Whether text typed after a card answers it, as the server decided when it stored the message (`keptCardReply`).
  if (typeof body.openCardReply === 'boolean') {
    payload.openCardReply = body.openCardReply;
  }
};

/**
 * A pick from an answer-choices block, as the server resolved it from the saved block (`answerChoiceTurn`): the AI
 * service gets the original question from the saved history in place of the client's text, and the pick, which makes
 * the turn a read-only re-answer.
 */
const assignAnswerChoiceToPayload = (
  payload: Record<string, unknown>,
  body: Record<string, unknown>,
): void => {
  const choice = chosenAnswerChoiceOf(body);
  if (choice === undefined) return;
  payload.query = choice.question;
  payload.answerChoice = { blockId: choice.blockId, options: choice.options };
};

export const buildAiChatRequest = (
  target: ChatTarget,
  body: Record<string, unknown>,
  context: AiChatTurnContext,
): AiChatRequest => {
  const payload: Record<string, unknown> = {
    query: body.query,
    previousConversations: context.previousConversations,
    ...(context.historyLabel !== undefined
      ? { historyLabel: context.historyLabel }
      : {}),
    ...(context.sourcesGiven !== undefined
      ? { sourcesGiven: sourcesGivenToRun(context.sourcesGiven) }
      : {}),
    filters: filtersWithRecordIds(body),
    attachments: body.attachments || [],
    modelKey: nullable(body.modelKey),
    modelName: nullable(body.modelName),
    modelFriendlyName: nullable(body.modelFriendlyName),
    reasoningEffort: nullable(body.reasoningEffort),
    timezone: nullable(body.timezone),
    currentTime: nullable(body.currentTime),
    conversationId: nullable(context.conversationId),
    runId: nullable(body.runId),
    ...context.extraPayload,
    ...resumeOf(body, context),
  };
  assignRetrievalContextToPayload(payload, body, context.measurementFrames);
  assignKeywordSearchBudgetToPayload(payload, body);
  assignTurnDatesToPayload(payload, body);
  assignCodeVectorScopeToPayload(payload, body);
  assignAnswerChoiceToPayload(payload, body);
  // A pick's own ids are the server's to use (above); they are not a card's answers.
  if (payload.answerChoice === undefined) {
    assignCardAnswersToPayload(payload, body);
  }

  let path: string;
  if (target.kind === 'agent') {
    path = `/api/v1/agent/${encodeURIComponent(target.agentKey)}/chat`;
    const brought = broughtWithQuestion(body);
    if (brought.length > 0) payload.askerSources = brought;
    payload.chatMode = context.guestAgent
      ? parseChatMode(body.chatMode as string | undefined).chatMode
      : body.chatMode || 'quick';
    if (context.isNewConversation) payload.quickMode = body.quickMode || false;
    if (!context.guestAgent) {
      assignToolsToPayload(payload, body.tools);
      assignCallerContextToAiPayload(payload, body);
      assignAgentCapabilitiesToPayload(payload, body);
    }
    assignToolApprovalToPayload(payload, body);
  } else {
    const { chatMode, agentMode } = parseChatMode(
      body.chatMode as string | undefined,
    );
    path = agentMode ? '/api/v1/agent/agentIdPlaceholder/chat' : '/api/v1/chat';
    payload.chatMode = chatMode;
    if (agentMode) {
      assignToolsToPayload(payload, body.tools);
      assignAgentCapabilitiesToPayload(payload, body);
      assignToolApprovalToPayload(payload, body);
    }
  }
  applyProjectScope(
    payload,
    context.project,
    asksNoSources(
      body.noSources,
      // A loaded project counts by itself.
      context.inProject || context.project !== undefined,
      body.appliedFilters,
    ),
  );
  return { path, payload };
};
