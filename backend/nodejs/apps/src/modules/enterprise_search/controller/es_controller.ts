import { shownTitle } from '../../../libs/utils/quoted-selection';
import { randomUUID } from 'node:crypto';
import { historyLabel } from '../../../libs/repositories/agent-harness/history-source/mongo';
import {
  sourcesGivenToRun,
  withUnnamedWords,
} from '../../agent-harness/domain/sources-given';
import { joinLabels } from '../../agent-harness/domain/turn-labels';
import { carriesThreadText } from '../../../libs/utils/thread-text';
import {
  openCardReply,
  rowsBefore,
} from '../../../libs/utils/card-options-access';
import { outsideUnit } from '../../../libs/db/uow';
import {
  checkOnView,
  citationsOfMessages,
} from '../services/citation-verification-triggers';
import {
  CITED_RECORDS_MAX,
  UNFINISHED_RECORDS_MAX,
  READ_RECORD_ROWS_MAX,
  withServedAssistantMode,
} from '../validators/es_validators';
import {
  asTurnSession,
  buildMessageSortOptions,
  deleteAgentConversation,
  replaceMessageWithError,
  initializeSSEResponse,
  sendSSEErrorEvent,
  sendSSECompleteEvent,
  searchDegradedMeta,
  handleRegenerationStreamData,
  handleRegenerationSuccess,
  updateUserQueryContent,
  editedTitles,
  isOwnersTurn,
  retireMessagesById,
  classifiedFailureReason,
  holdsAnswer,
  isClassifiedFailureAnswer,
  staleAskUserQuestionToolCallIds,
  handleRegenerationError,
  reloadForErrorFrame,
  streamFrameOf,
} from './../utils/utils';
import {
  assertRasterImage,
  RasterImageFormat,
  sharp,
} from '../../../libs/utils/image.utils';
import { Response, NextFunction } from 'express';
import { refuseIfDraining } from '../../../libs/repositories/drain';
import { textAsStored } from '../../../libs/repositories/strip-nul';
import { createScheduleStore } from '../../../libs/repositories/agent-harness/schedules';
import { detachAgentFromSlackBots } from '../../configuration_manager/controller/cm_controller';
import {
  getConversationRepository,
  type ChatSessionDto,
  type MessageDto,
  type ConversationListPart,
  type EditionRowFilter,
  type EditionSessionFilter,
  type ConversationRepository,
  type QuestionWriter,
  type RedactionRequestRef,
  type SessionScope,
} from '../../../libs/repositories/conversation';
import { earlierFileOwnersOf } from '../../../libs/repositories/conversation/chat-files';
import { idOf, isValidId, newObjectId } from '../../../libs/repositories/ids';
import { getUserRepository } from '../../../libs/repositories/user';
import { isUserOrgAdmin } from '../../user_management/services/user-admin.service';
import {
  getSemanticSearchRepository,
  type SearchQuery,
  type SemanticSearchRepository,
} from '../../../libs/repositories/semantic-search';
import {
  AuthenticatedUserRequest,
  AuthenticatedServiceRequest,
} from '../../../libs/middlewares/types';
import { Logger } from '../../../libs/services/logger.service';
import {
  ForbiddenError,
  BadRequestError,
  ConflictError,
  GatewayTimeoutError,
  InternalServerError,
  LargePayloadError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import {
  CHAT_ATTACHMENT_EXTENSION_TO_MIME,
  CHAT_ATTACHMENT_MAX_BYTES,
  CHAT_ATTACHMENT_MIME_TO_CANONICAL,
} from '../../storage/mimetypes/file-types.generated';
import { logLevelFor } from '../../../libs/utils/error.middleware.utils';
import { handleBackendError } from '../../../libs/errors/backend-error';
import { abortOnClientClose } from '../../../libs/utils/release-on-close';
import {
  AICommandOptions,
  AIServiceCommand,
} from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { upstreamFetch } from '../../../libs/http/upstream-call';
import { injectRequestHeaders } from '../../../libs/context/request-context';
import { mapAgentHandleError } from '../utils/agent-handle-error';
import {
  announceProjectMove,
  announceToReaders,
} from '../utils/chat-section-change';
import {
  FilePutBy,
  AIServiceResponse,
  AiSearchResponse,
  IAgentConversation,
  IAIResponse,
  IChatAttachmentRef,
  IChatSessionDocument,
  IMessage,
  IMessageDocument,
  TurnSession,
} from '../types/conversation.interfaces';
import { IConversation } from '../types/conversation.interfaces';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import {
  addComputedFields,
  attachSharedBy,
  attachSharedByIfRecipient,
  buildFiltersMetadata,
  buildConversationResponse,
  parseSessionQueryParams,
  dateRangeFilterOf,
  buildListQuery,
  buildMessageFilter,
  buildPaginationMetadata,
  buildSortOptions,
  extractModelInfo,
  getPaginationParams,
  olderMessagesWindow,
  sortMessages,
  getMessages,
  attachMessages,
  appendMessageFeedback,
  findSessionIdsMatchingContent,
  validateAndEscapeSearch,
  withoutSharedWith,
  withoutErrorStacks,
  withDisplayTitle,
  withoutErasureMarker,
  savePartialConversation,
  aliveDuring,
  keepRunAlive,
  releaseRun,
  reserveRun,
  type RunReservation,
  conversationForViewer,
} from '../utils/utils';
import {
  cardAccessUnchecked,
  historyCardAccess,
  historyForModel,
  newReadable,
  messageActor,
  redactMessagesFor,
  withoutProvenance,
  connectionLimitOf,
  readsWholeSearch,
  redactSearchesFor,
  redactWithTurns,
  givenWithPicks,
  sourcesGivenBy,
  viewerOf,
  withShownProvenance,
  startsTurn,
  type Readable,
  type ViewerMessage,
} from '../utils/viewer-redaction';
import {
  DEFAULT_CHECK_TIMEOUT_MS,
  idOf as idOfValue,
  rowAuthorOf,
  includableRows,
  readerView,
  repliedRowOf,
  unlabelledAnswers,
  withoutAbsent,
  type Reader,
  type ReaderSession,
} from '../services/conversation/privacy/visibility';
import {
  apiRecord,
  SHOWN_WHEN_READ_FIELDS,
} from '../utils/internal-record-fields';
import {
  IUserDirectory,
  MongoUserDirectory,
} from '../../user_management/services/user-directory.service';
import {
  AGUI_PROTOCOL,
  AGUIEventType,
  isAGUI,
  resolveProtocol,
} from '../utils/agui';
import {
  accessViewOf,
  conversationGrantOf,
  conversationContextOf,
  guardedProjectOf,
  editionKindOf,
  listScopeOf,
  readSessionOf,
  sharedListScopeOf,
  type ConversationRequestContext,
} from '../services/conversation/http/conversation-context';
import {
  ConversationExtensions,
  conversationExtensions,
  type ProjectPlacement,
  viewWriters,
} from '../services/conversation/conversation-extensions';
import { attachUpstreamAbort, runGuarded } from '../utils/stream-lifecycle';
import { ChatStreamRun, type StreamEnd } from '../utils/chat-stream-run';
import { AppConfig } from '../../tokens_manager/config/config';
import { SharedCitationService } from '../../agent-harness/application/shared-citations';
import { SharedArtifactService } from '../../agent-harness/application/shared-artifacts';
import { messageArtifactIds } from '../../agent-harness/projection/artifact-access';
import { messageSources } from '../../agent-harness/projection/citation-source';
import type { SessionParticipantRecorder } from '../../agent-harness/ports/session-participants';
import { SessionErasureQueue } from '../../agent-harness/ports/session-erasure';
import type { SessionRunStopperPort } from '../../agent-harness/application/session-run-stopper';
import type { RunFeedbackService } from '../../agent-harness/application/run-feedback';
import type { AgentDataEraser } from '../../agent-harness/ports/agent-erasures';
import type { AgentErasureQueue } from '../../agent-harness/ports/agent-erasures';
import { AGENT_DELETE_CONFIRM_AFTER_MS } from '../../agent-harness/domain/session-erasure';
import { revokeDeletedConversationAccess } from '../lifecycle/access-revocation';
import { principalRefFor } from '../../agent-harness/domain/run-spec';
import {
  addedByAnother,
  addedMessagesRefusal,
} from '../../agent-harness/application/ask-again';
import {
  ranApprovedCall,
  refuseRepeatedAction,
} from '../../agent-harness/application/started-actions';
import { withFailedTries } from '../../agent-harness/domain/started-actions';
import { resolvedProxyHeaders } from '../../agent-harness/transport/resolved-turn-header';
import {
  scheduledConversationOrigin,
  type ScheduledConversationOrigin,
} from '../../agent-harness/transport/scheduled-turn-mark';
import { shapedForViewer } from '../../agent-harness/domain/token-redaction';
import type { StoreSession } from '../../../libs/repositories/agent-harness/durable-transaction';
import {
  INDEX_STREAMS_MAX,
  type JournalRecordRedaction,
} from '../../agent-harness/application/journal-record-redaction';
import type {
  RecordApprovalExpiry,
  RunHistoryRecordRedaction,
} from '../../agent-harness/application/run-history-record-redaction';
import type { Tx } from '../../../libs/repositories/uow';
import {
  harnessSessionView,
  markErasureRequested,
} from '../../../libs/repositories/agent-harness/session-fields';
import { deleteConversationArtifacts } from '../../artifacts/services/conversation-artifacts.service';
import { callerIdentityOf } from '../../../libs/types/caller-identity';
import {
  ConversationSharing,
  IConversationSharing,
} from '../services/conversation/sharing/conversation-sharing';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import {
  agentChatNotInProjectError,
  applyProjectScope,
  asksNoSources,
  loadProjectForSession,
  projectCallerFromRequest,
  projectSearchFilters,
  resolveProjectLink,
  resolveMovedChatProjectVisibility,
} from '../utils/project-context';
import { buildFilterLogMetadata } from '../utils/ai-request-log';
import { ownerProjectOptions } from '../utils/follow-up-turn';
import {
  ANSWER_SAVED,
  CHAT_ERROR_MESSAGES,
  userFacingChatError,
} from '../utils/chat-error-messages';
import {
  copyArtifactsForFork,
  copySessionUpToMessage,
  redactMarkedCitationRows,
  ForkChatSessionResult,
  ForkSessionFields,
  resolveForkOrigin,
  resolveForks,
  resolveForkProjectId,
} from '../utils/fork-conversation';
import { TURN_DATE_KEYS } from '../../../libs/validators/turn-dates';
import { questionAskedAgain } from '../utils/question-asked-again';
import {
  isAskUserQuestionAnswer,
  isToolApprovalAnswer,
} from '../utils/card-answers';
import { comparedAnswers } from '../utils/compared-answers';
import {
  CARD_TURN_ROWS,
  type CardTurnQuestion,
  findQuestionBehindCard,
} from '../utils/question-card-turn';
import { ArtifactCopier, ArtifactCopyOutcome } from '../utils/fork-artifacts';
import { withForeignRunsDetached } from '../utils/copied-runs';
import { executeConnectorCommand } from '../../tokens_manager/utils/connector.utils';
import {
  resolveCallerTeamIds,
  resolveTeamUserIds,
} from '../../projects/utils/team-membership';
import { ProjectsFeature } from '../../projects/utils/projects-feature';
import { ProjectService } from '../../projects/services/project.service';
import {
  assignAgentCapabilitiesToPayload,
  assignToolsToPayload,
  assignCardAnswersToPayload,
  assignTurnDatesToPayload,
  parseChatMode,
  searchedScopeOf,
} from '../utils/ai-chat-payload';
import { broughtWithQuestion } from '../utils/stored-scope';
import { hydrateScopedRequestAsUser } from '../utils/scoped-request';
import { startAIStream } from '../utils/ai-stream';
import { isReplicaSet } from '../../../libs/utils/replica-set';
import { firstSendStream } from './first-send-stream.controller';
import { followUpStream } from './follow-up-stream.controller';
import { ConversationTurnDeps } from '../services/conversation/turn/turn-deps';
import {
  openTurnGate,
  reservedGate,
  outcomeForError,
  TurnGate,
} from '../services/conversation/turn/turn-gate';
import {
  outcomeForStatus,
  TurnOutcome,
} from '../services/conversation/turn/turn-lifecycle';
import {
  inShortTransaction,
  sentRunId,
  TurnRewrite,
  TurnRun,
  turnWrite,
} from '../services/conversation/turn/turn-run';
import type { TurnAnswerHooks } from '../services/conversation/turn/turn-extension';
import { LeaseLostError } from '../services/conversation/turn/run-lease';
import { ConversationNotFoundError } from '../services/conversation/domain/errors';
import {
  gateTellingLive,
  LiveCopies,
  RunWatchdog,
  REGENERATE_SHUTDOWN_FRAME,
  SHUTDOWN_FRAME,
  STOPPED_FRAME,
  stoppedAnswer,
  StreamedTranscript,
  TIMEOUT_FRAME,
} from '../utils/turn-stream';
import { CheckedRelay } from '../utils/checked-relay';
import { liveSourcesFor } from '../utils/own-answers';
import { refuseRunWhileShuttingDown, trackRun } from '../utils/active-runs';
import { catchAsync } from '../../../libs/middlewares/catch-async.middleware';
import { regenerateQuery } from '../utils/chat-command';
import { givesEarlierResults } from '../utils/earlier-turns';
import { keepsTypedOnly } from '../../agent-harness/domain/commands';
import { getCurrentOrgId } from '../../../libs/context/orgContext';
import {
  createUnitOfWork,
  unitsAreAtomic,
} from '../../../libs/repositories/doc-store';
import { envFlag } from '../../../libs/utils/env-flags';
import {
  assertNotTemporary,
  isTemporarySession,
} from '../utils/temporary-chat';
import { CONVERSATION_STATUS } from '../constants/constants';
import { purgeTemporaryChatSideEffects } from '../utils/temporary-chat-cleanup';
const logger = Logger.getInstance({ service: 'Enterprise Search Service' });

/** Node hand-builds the AI request body, so the protocol has to ride in it: a header alone never reaches Python. */
const convRepo = (): ConversationRepository => getConversationRepository();

/** `origin` on a conversation a schedule's firing made (ADR-SCH-02 D3); nothing on any other. */
const scheduleOriginField = (
  metadata: Map<string, unknown> | Record<string, unknown> | undefined,
): { origin?: ScheduledConversationOrigin } => {
  const origin = scheduledConversationOrigin(metadata);
  return origin === null ? {} : { origin };
};

const CHAT_SCOPE: SessionScope = { kind: 'chat' };

/**
 * A chat deleted or archived for everyone takes its Compare models branches with it. Run after the change commits:
 * a branch left behind by a failure is hidden everywhere, and must not undo the change itself.
 */
const discardCompareBranches = async (
  orgId: unknown,
  parentId: unknown,
): Promise<void> => {
  try {
    await convRepo().discardBranches(String(orgId), String(parentId));
  } catch (error) {
    logger.warn('Could not remove the Compare branches of a conversation', {
      parentId,
      error: error instanceof Error ? error.message : String(error),
    });
  }
};
const searches = (): SemanticSearchRepository => getSemanticSearchRepository();

const listViews = (): ConversationExtensions['lists'] =>
  conversationExtensions().lists;
const aclVersionBump = (): Record<string, unknown> =>
  conversationExtensions().acl.versionBump();

/** Whether the access policy keeps access versions on chats (`acl.versionBump` names a change). */
const keepsAclVersions = (): boolean =>
  Object.keys(aclVersionBump()).length > 0;

/** A chat's stored project and its visibility to it, as `acl.projectPlacement` compares them. */
const placementOf = (conversation: {
  projectId?: { toString(): string } | null;
  projectVisibility?: 'private' | 'project';
}): ProjectPlacement => ({
  ...(conversation.projectId != null && {
    projectId: String(conversation.projectId),
  }),
  ...(conversation.projectVisibility !== undefined && {
    visibility: conversation.projectVisibility,
  }),
});

/** What moving a chat between project placements also stores, as `$set` fields and a `$unset` document. */
const placementChange = (
  before: ProjectPlacement,
  after: ProjectPlacement,
): { set: Record<string, unknown>; unset: Record<string, ''> } => {
  const { set, unset } = conversationExtensions().acl.projectPlacement(
    before,
    after,
    new Date(),
  );
  return {
    set,
    unset: Object.fromEntries(unset.map((field) => [field, ''] as const)),
  };
};

const rsAvailable = isReplicaSet();

const unconfiguredCitations = new SharedCitationService(null, logger);
const unconfiguredArtifacts = new SharedArtifactService(null, logger);

/**
 * The harness's record of who may read a conversation (SS1), asked per
 * request; undefined while the harness is off. Given one, a share and its
 * record commit in one durable transaction, or neither does.
 */
export type ParticipantRecorderSource = () =>
  | SessionParticipantRecorder<StoreSession>
  | undefined
  | Promise<SessionParticipantRecorder<StoreSession> | undefined>;

const noParticipantRecorder: ParticipantRecorderSource = () => undefined;

/** The per-viewer checks of a conversation read; unbound ones hide everything they check. */
export interface ViewerChecks {
  citations?: SharedCitationService;
  artifacts?: SharedArtifactService;
}

/** Whose read it is, and whether its citation check could be made. */
interface ViewerRead {
  orgId: string;
  sessionId: string;
  checkFailed: boolean;
}

/** A message a collaborator sent, or their run answered (SS2). */
const sentByCollaborator = (message: unknown): boolean => {
  const sender = (message as { senderId?: unknown } | null)?.senderId;
  return sender !== undefined && sender !== null;
};

/**
 * Whether `message` is another person's for `viewer` in a chat `owner` owns: by the harness's sender (`senderId`,
 * `messageActor`) or by who wrote or asked for it, as the chat's own turns store it (`rowOwnerOf`). Either one
 * naming someone else is enough.
 */
const othersFor =
  (viewer: string, owner: string) =>
  (message: unknown): boolean =>
    messageActor(message, owner) !== viewer ||
    rowOwnerOf(owner)(message as object) !== viewer;

/**
 * A reader who does not own the conversation sees a cited record only when
 * they can read it now (P1b C-6), and an artifact only when they can read
 * every source it was derived from (SS0); the others become placeholders.
 * The owner reads a collaborator's turns the same way (SS2): an answer ran
 * with the collaborator's access, not theirs. One check of each per page
 * read, legacy and durable sessions alike: this GET is the only shared view
 * of a conversation's history. Every message that is not the viewer's own
 * leaves the server through the shared redactor (SEC4).
 */
async function withViewerChecks<
  T extends {
    messages: unknown[];
    access: { isOwner: boolean };
    initiator?: unknown;
  },
>(
  response: T,
  req: AuthenticatedUserRequest,
  checks: ViewerChecks,
  ids: ViewerRead,
): Promise<T> {
  const checked = await withAccessChecks(response, req, checks, ids);
  const viewer = String(req.user?.userId);
  const owner = String(response.initiator);
  const others = othersFor(viewer, owner);
  return {
    ...checked,
    messages: checked.messages.map((message) =>
      others(message) ? shapedForViewer(message) : message,
    ),
  };
}

async function withAccessChecks<
  T extends {
    messages: unknown[];
    access: { isOwner: boolean };
    initiator?: unknown;
  },
>(
  response: T,
  req: AuthenticatedUserRequest,
  checks: ViewerChecks,
  ids: ViewerRead,
): Promise<T> {
  if (response.access.isOwner) {
    // A collaborator's turn as the harness stores it, or as the chat's own turns store it: both ran with the
    // collaborator's access, and the per-record view leaves their citations to this check.
    const owner = String(response.initiator);
    const others = othersFor(String(req.user?.userId), owner);
    const foreign = response.messages.filter(
      (message) => sentByCollaborator(message) || others(message),
    );
    if (foreign.length === 0) return response;
    const checked = await checkedForViewer(foreign, req, checks, ids);
    const byOriginal = new Map(
      foreign.map((message, i) => [message, checked[i]]),
    );
    return {
      ...response,
      messages: response.messages.map(
        (message) => byOriginal.get(message) ?? message,
      ),
    };
  }
  return {
    ...response,
    messages: await checkedForViewer(response.messages, req, checks, ids),
  };
}

async function checkedForViewer(
  messages: unknown[],
  req: AuthenticatedUserRequest,
  checks: ViewerChecks,
  ids: ViewerRead,
): Promise<unknown[]> {
  const viewer = {
    authorization: req.headers.authorization,
    orgId: ids.orgId,
    sessionId: ids.sessionId,
    ...(req.context?.requestId !== undefined
      ? { requestId: req.context.requestId }
      : {}),
    surface: 'conversation' as const,
    // A read's own budget, as its reader check has: an authority that does not answer by then leaves the read's
    // citations and files hidden (`checkFailed`), never the read waiting.
    timeoutMs: DEFAULT_CHECK_TIMEOUT_MS,
  };
  const citations = checks.citations ?? unconfiguredCitations;
  const [access, withArtifacts] = await Promise.all([
    // Without a record-access port the citations are left to the conversation's record-access redaction
    // (redactMessagesFor), which asks for them itself: one access decision per citation, never two.
    citations.checksRecords()
      ? citations.decide(viewer, messageSources(messages))
      : null,
    (checks.artifacts ?? unconfiguredArtifacts).decide(
      viewer,
      messageArtifactIds(messages),
    ),
  ]);
  if (access?.unavailable === true) ids.checkFailed = true;
  // A placeholder for a source the check could not verify says so: the reader check words that answer as unconfirmed.
  return withArtifacts.messages(
    access?.messages(messages, { markUnverifiable: true }) ?? messages,
  );
}

/** Whether a session change writes fields beyond `own` (the access policy's placement fields or access version). */
const needsEditionUpdate = (
  update: Record<string, unknown>,
  own: readonly string[],
): boolean =>
  Object.entries(update).some(
    ([op, fields]) =>
      Object.keys(fields as Record<string, unknown>).some(
        (field) => !own.includes(field),
      ) ||
      (op !== '$set' && op !== '$unset'),
  );

/** `cause` is read through a cast: the compiler's lib target predates it. */
const causeCode = (error: unknown): string | undefined => {
  if (error === null || typeof error !== 'object') return undefined;
  const cause = (error as { cause?: unknown }).cause;
  if (cause === null || typeof cause !== 'object') return undefined;
  const code = (cause as { code?: unknown }).code;
  return typeof code === 'string' ? code : undefined;
};

/** Remove `id` from graph document clones (Neo4j vs Arango shape) before returning search to the client. */
export function omitId<T>(doc: T): T {
  if (!doc || typeof doc !== 'object' || Array.isArray(doc)) return doc;
  const o = { ...(doc as Record<string, unknown>) };
  delete o.id;
  return o as T;
}

export function buildSearchResponseForClient(
  data: AiSearchResponse & Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = { ...data };
  if (Array.isArray(data.records)) {
    out.records = (data.records as unknown[]).map((r: unknown) =>
      omitId(apiRecord(r)),
    );
  }
  // A date-bounded search also returns the best matches written outside its dates.
  const outside = data.outsideDates;
  if (
    outside !== null &&
    typeof outside === 'object' &&
    !Array.isArray(outside)
  ) {
    const { records } = outside as { records?: unknown };
    if (Array.isArray(records)) {
      out.outsideDates = {
        ...outside,
        records: (records as unknown[]).map((r: unknown) => apiRecord(r)),
      };
    }
  }
  const vmap = data.virtual_to_record_map;
  if (vmap && typeof vmap === 'object' && !Array.isArray(vmap)) {
    out.virtual_to_record_map = Object.fromEntries(
      Object.entries(vmap as Record<string, unknown>).map(([k, v]) => [
        k,
        omitId(apiRecord(v)),
      ]),
    );
  }
  if (Array.isArray(data.searchResults)) {
    out.searchResults = data.searchResults.map((item) => {
      const row = item as unknown as Record<string, unknown>;
      const meta = row.metadata;
      if (meta && typeof meta === 'object' && !Array.isArray(meta)) {
        return { ...row, metadata: omitId({ ...meta }) };
      }
      return item;
    });
  }
  return out;
}

const AGENT_LIST_PAGE_LIMIT = 200;
const AGENT_ARCHIVES_INITIAL_CHAT_LIMIT = 5;
const AGENT_ARCHIVES_INITIAL_AGENT_LIMIT = 5;

/**
 * Loads soft-deleted agent instance keys the user can still see via permissions
 * from the AI backend list-agents API (`isDeleted=true`). Callers should exclude
 * these keys in Mongo (e.g. `agentKey: { $nin: keys }`). Returns null when the AI
 * backend cannot be queried so callers can omit filtering instead of hiding all results.
 */
export async function fetchDeletedAgentKeysForUser(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
): Promise<string[] | null> {
  const keys: string[] = [];
  let page = 1;
  try {
    while (true) {
      const queryParams = new URLSearchParams();
      queryParams.set('page', String(page));
      queryParams.set('limit', String(AGENT_LIST_PAGE_LIMIT));
      queryParams.set('isDeleted', 'true');
      const uri = `${appConfig.aiBackend}/api/v1/agent/?${queryParams.toString()}`;
      const aiCommand = new AIServiceCommand({
        uri,
        method: HttpMethod.GET,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
      });
      const aiResponse = await aiCommand.execute();
      if (!aiResponse || aiResponse.statusCode !== 200) {
        logger.warn(
          'fetchDeletedAgentKeysForUser: AI backend returned non-200; skipping agent soft-delete filter',
          { statusCode: aiResponse?.statusCode },
        );
        return null;
      }
      const data = aiResponse.data as {
        agents?: Array<Record<string, unknown>>;
        pagination?: { hasNext?: boolean };
      };
      const agents = data.agents ?? [];
      for (const a of agents) {
        const raw = a._key ?? a.id;
        if (typeof raw === 'string' && raw.length > 0) {
          keys.push(raw);
        } else if (typeof raw === 'number' && !Number.isNaN(raw)) {
          keys.push(String(raw));
        }
      }
      if (!data.pagination?.hasNext) break;
      page += 1;
      if (page > 5000) {
        logger.warn('fetchDeletedAgentKeysForUser: page cap hit');
        break;
      }
    }
    return keys;
  } catch (e: unknown) {
    const message = e instanceof Error ? e.message : undefined;
    logger.warn(
      'fetchDeletedAgentKeysForUser failed; skipping agent soft-delete filter',
      {
        message,
      },
    );
    return null;
  }
}

/**
 * Parses the chatMode from request body and determines if agent mode is enabled.
 * Supports formats: 'agent:auto', 'agent:quick', 'agent' (defaults to 'quick' — Universal
 * Agent Mode has no strategy selector, so it always runs the fast flat-ReAct loop rather
 * than paying for the LLM tier-classifier round-trip 'auto' would trigger), or regular
 * modes like 'quick'.
 *
 * @param requestChatMode - The chatMode value from request body
 * @returns Object containing the parsed chatMode and agentMode flag
 */
export {
  assignAgentCapabilitiesToPayload,
  assignCallerContextToAiPayload,
  assignRetrievalContextToPayload,
  assignToolsToPayload,
  parseChatMode,
} from '../utils/ai-chat-payload';

export {
  addMessage,
  addMessageToAgentConversation,
  createAgentConversation,
  createConversation,
} from './non-streaming-chat.controller';
import {
  AGENT_DELETED,
  SEARCH_SHARED,
  SEARCH_UNSHARED,
  notifyAccess,
} from '../../notification/registry/access-events';
import { minuteBucket } from '../../notification/registry/audiences';
import { tellSharedUsersOfArchive } from '../services/conversation/sharing/shared-chat-archive-notice';

export { startAIStream };

export { hydrateScopedRequestAsUser } from '../utils/scoped-request';
export { isAskUserQuestionAnswer, isToolApprovalAnswer };

export { handleBackendError };

/** Rows read per step, and steps allowed, when a turn runs past the edge of a page. */
const TURN_READ_ROWS = 50;
const TURN_READ_STEPS = 10;

/**
 * The rows a page's first and last turns hold past its edges. A turn's rows go with its hidden answer wherever they
 * sit, and a turn can run past either edge of the page, so the rows back to the turn's question and forward to the
 * next one are read through the repository and judged with the page. Each side reads at most `TURN_READ_STEPS` steps
 * of `TURN_READ_ROWS`; past that the turn's rows on the page are hidden as unconfirmed, never shown. An edition's row
 * filter (`filter`) is read with them, so the rows around the page are the same rows its `skip` and `total` count.
 */
interface TurnEdges<M> {
  lead: M[];
  trail: M[];
  leadUnknown: boolean;
  trailUnknown: boolean;
}

const turnEdgesOf = async <M extends ViewerMessage>(
  conversation: { _id: string; orgId: string },
  messages: M[],
  // The same rows as stored, which have their places.
  stored: readonly object[],
  skip: number,
  total: number,
  filter?: EditionRowFilter,
): Promise<TurnEdges<M>> => {
  const placeOf = (row: object | undefined): number =>
    (row as { seq: number }).seq;
  // By place, not by count: others write while a page is read, and a counted window moves with their rows.
  const read = async (range: {
    afterSeq?: number;
    maxSeq?: number;
    sort: 1 | -1;
  }): Promise<M[]> =>
    (await getMessages(conversation._id, {
      orgId: conversation.orgId,
      ...range,
      limit: TURN_READ_ROWS,
      ...(filter !== undefined && { filter }),
    })) as M[];
  let lead: M[] = [];
  let leadUnknown = false;
  // A page that starts with a question still reads the turn before it: that turn says whether the question replies
  // to a card.
  if (
    skip > 0 &&
    messages.length > 0 &&
    (!startsTurn(messages[0] as M) ||
      (messages[0] as M).messageType === 'user_query')
  ) {
    let first = placeOf(stored[0]);
    for (let steps = 0; ; steps += 1) {
      const rows = await read({ maxSeq: first - 1, sort: -1 });
      if (rows.length === 0) break;
      if (steps >= TURN_READ_STEPS) {
        leadUnknown = true;
        break;
      }
      lead = [...rows.reverse(), ...lead];
      first = placeOf(rows[0]);
      if (rows.some(startsTurn)) break;
    }
  }
  const trail: M[] = [];
  let trailUnknown = false;
  if (messages.length > 0 && skip + messages.length < total) {
    let last = placeOf(stored[stored.length - 1]);
    for (let steps = 0; ; steps += 1) {
      const rows = await read({ afterSeq: last, sort: 1 });
      if (rows.length === 0) break;
      if (steps >= TURN_READ_STEPS) {
        trailUnknown = true;
        break;
      }
      const next = rows.findIndex(startsTurn);
      if (next >= 0) {
        trail.push(...rows.slice(0, next));
        break;
      }
      trail.push(...rows);
      last = placeOf(rows[rows.length - 1]);
    }
  }
  return { lead, trail, leadUnknown, trailUnknown };
};

/** The `select` of an archive list: the fields the edition names for its rows, else a list's default. */
const archiveSelect = (ctx: ConversationRequestContext): string => {
  const fields = conversationExtensions().archives.rowFields(ctx);
  return fields ? fields.join(' ') : listViews().select(ctx);
};

/**
 * Whose a stored row is, for the reader check: who wrote the question or note, or asked for the answer,
 * else who sent it (a collaborator's turn, SS2: `messageActor`), else (a row from before any of these was stored)
 * the chat's owner.
 */
const rowOwnerOf =
  (ownerId: string | undefined) =>
  (message: object): string | undefined => {
    const { messageType, authorUserId, requestedBy } = message as {
      messageType?: unknown;
      authorUserId?: { toString(): string } | null;
      requestedBy?: { toString(): string } | null;
    };
    const by =
      messageType === 'user_query' || messageType === 'note'
        ? authorUserId
        : requestedBy;
    if (by !== undefined && by !== null) return by.toString();
    return ownerId === undefined
      ? (
          message as { senderId?: { toString(): string } | null }
        ).senderId?.toString()
      : messageActor(message, ownerId);
  };

/** The person a request reads for: a member of the chat its guard let them read. */
const readerOfRequest = (req: AuthenticatedUserRequest): Reader => ({
  userId: String(req.user?.userId),
  orgId: String(req.user?.orgId),
  member: true,
  identity: callerIdentityOf(req),
});

/** The chat a guarded request reads, as the reader check needs it: who owns it and who it is shared with (`readSessionOf`). */
const readerSessionOf = (
  req: AuthenticatedUserRequest,
  fallback: {
    _id: string;
    orgId: string;
    userId?: string;
    sharedWith?: unknown;
  },
): ReaderSession => {
  // A route with no conversation guard (a list) has no grant: the chat as the handler read it.
  const granted = readSessionOf(req);
  return granted && idOfValue(granted._id) === fallback._id
    ? granted
    : fallback;
};

/**
 * Rows as the reader may see them (`readerView`): an answer is shown whole only to readers who can open everything
 * its label names, its text alone to those it was shared with, and to nobody else; another person's steps never.
 * The answers no label decided alone (an asker's own, and those from before labels) also pass the per-record view,
 * each with its whole turn: a labelled answer is judged by its label, which
 * names the chat's uploads it used, and those open for the chat's members (the chat's own file rule). Every chat is
 * read this way, shared or not: whether a chat is shared is no reason to show a reader more. Rows of several chats
 * (the archives) are judged chat by chat.
 */
const redactForViewer = async <M extends object>(
  req: AuthenticatedUserRequest,
  appConfig: AppConfig,
  messages: M[],
  ownerOf: (message: M) => string | undefined,
  chats: ReadonlyMap<
    string,
    { userId?: string; initiator?: string; agentKey?: string }
  > = new Map(),
  /** Who each chat is shared with and since when: a member added "from now on" reads its rows from then (the join cut). */
  sharedWithOf: (sessionId: string) => unknown = () => undefined,
): Promise<M[]> => {
  const bySession = new Map<string, number[]>();
  messages.forEach((m, i) => {
    const sid = idOfValue((m as { sessionId?: unknown }).sessionId) ?? '';
    const list = bySession.get(sid) ?? [];
    list.push(i);
    bySession.set(sid, list);
  });
  const out = [...messages];
  // One reader, one read: every chat's check shares what was settled and the read's one deadline.
  const known = newReadable();
  for (const [sid, indexes] of bySession) {
    const rows = indexes.map((i) => messages[i] as M);
    const chat = chats.get(sid);
    const { rows: shown } = await readerView(
      readerOfRequest(req),
      readerSessionOf(req, {
        _id: sid,
        orgId: String(req.user?.orgId),
        ...(chat?.userId !== undefined && { userId: chat.userId }),
        ...(chat?.agentKey != null && { agentKey: chat.agentKey }),
        ...(sharedWithOf(sid) !== undefined && {
          sharedWith: sharedWithOf(sid),
        }),
      }),
      rows,
      {
        member: true,
        appConfig,
        known,
        ...(chat?.initiator !== undefined && { ownerId: chat.initiator }),
        perRecordFor: unlabelledAnswers,
        perRecordView: async <R extends object>(
          list: R[],
          settled: Readable,
          _appConfig: AppConfig | undefined,
          chat: { agentChat: boolean; agentKey?: string },
        ) =>
          redactWithTurns(
            appConfig,
            viewerOf(
              req.user?.userId,
              req.user?.orgId,
              connectionLimitOf(req.user),
            ),
            list,
            ownerOf as unknown as (
              message: ViewerMessage,
            ) => string | undefined,
            { known: settled, run: rows, sessionId: sid, ...chat },
          ),
      },
    );
    const named = withAuthorsOf(rows, shown);
    indexes.forEach((i, n) => {
      out[i] = named[n] as M;
    });
  }
  return out;
};

/**
 * The rows the reader check gave back, with the author each had when it was handed over. The edition names rows on
 * the detail before the check, and the check rebuilds a hidden or shared answer from its stored fields alone; the
 * feed names rows after the check, so both reads give such a row its author (who asked it).
 */
const withAuthorsOf = <M extends object>(
  given: readonly M[],
  shown: M[],
): M[] =>
  shown.map((m, i) => {
    const author = (given[i] as { author?: unknown } | undefined)?.author;
    if (
      author === undefined ||
      (m as { author?: unknown }).author !== undefined
    ) {
      return m;
    }
    const named: M = { ...m, author };
    return named;
  });

/** `redactForViewer` for one page of a conversation, a turn that runs past either edge of it read with it. */
const pickFrom = <R extends object>(
  list: R[],
  all: readonly object[],
  judged: readonly object[],
): R[] => {
  const at = new Map(all.map((m, i) => [m, judged[i] ?? m]));
  return list.map((m) => (at.get(m) ?? m) as R);
};

const redactPageForViewer = async <M extends object>(
  req: AuthenticatedUserRequest,
  appConfig: AppConfig,
  conversation: {
    _id: string;
    orgId: string;
    userId?: string;
    initiator?: string;
  },
  messages: M[],
  // The same rows as stored: their places, and the steps a run's use is read off (`messages` are shaped for the viewer).
  stored: readonly object[],
  skip: number,
  total: number,
  ownerOf: (message: M) => string | undefined,
  citationsDecided = false,
  // The harness's citation check could not be made: another person's answers are unconfirmed.
  checkFailed = false,
  // The edition's row filter the page was read with: the rows around the page are read with it too.
  filter?: EditionRowFilter,
  // Set when the check got no answer for a card option's record, so the response can say some could not be checked.
  seen: { recordAccessUnchecked?: true } = {},
): Promise<M[]> => {
  // The reader check sees the page's first and last turns whole, as it sees a whole chat: a card goes with its
  // turn's answer, and an answer with its turn's question, wherever the page's edge falls.
  const edges = await turnEdgesOf(
    conversation,
    messages as unknown as ViewerMessage[],
    stored,
    skip,
    total,
    filter,
  );
  const lead = edges.lead as unknown as M[];
  const all = [...lead, ...messages, ...(edges.trail as unknown as M[])];
  const page = new Set<object>(messages);
  // One settled read for the check and the provenance pass after it.
  const settled = newReadable();
  settled.storedSteps = new Map(
    (stored as readonly ViewerMessage[]).flatMap((m) => {
      const id = idOfValue(m._id);
      return id === undefined ? [] : [[id, m.parts] as const];
    }),
  );
  settled.places = new Map(
    stored.flatMap((row) => {
      const { _id, seq } = row as { _id?: unknown; seq?: unknown };
      const id = idOfValue(_id);
      return id === undefined || typeof seq !== 'number'
        ? []
        : [[id, { sessionId: conversation._id, seq }] as const];
    }),
  );
  const { rows } = await readerView(
    readerOfRequest(req),
    readerSessionOf(req, conversation),
    all,
    {
      member: true,
      appConfig,
      known: settled,
      ...(conversation.initiator !== undefined && {
        ownerId: conversation.initiator,
      }),
      // The per-record view for the answers no label decided alone, each with its turn; the rest as their label and
      // the reader check have them.
      perRecordFor: unlabelledAnswers,
      perRecordView: async <R extends object>(
        list: R[],
        known: Readable,
        _appConfig: AppConfig | undefined,
        chat: { agentChat: boolean; agentKey?: string },
      ) =>
        pickFrom(
          list,
          all,
          await redactMessagesFor(
            appConfig,
            viewerOf(
              req.user?.userId,
              req.user?.orgId,
              connectionLimitOf(req.user),
            ),
            all as unknown as ViewerMessage[],
            ownerOf as unknown as (
              message: ViewerMessage,
            ) => string | undefined,
            {
              known,
              sessionId: conversation._id,
              leadUnknown: edges.leadUnknown,
              trailUnknown: edges.trailUnknown,
              checkFailed,
              provenance: true,
              ...chat,
              // The harness decided the citations of this page's messages for the viewer; rows read past its edges it never saw.
              ...(citationsDecided && {
                citationsDecided: (m: ViewerMessage) => page.has(m),
              }),
            },
          ),
        ),
    },
  );
  if (
    cardAccessUnchecked(settled, {
      ...(req.context?.requestId !== undefined && {
        requestId: req.context.requestId,
      }),
      conversationId: conversation._id,
    })
  )
    seen.recordAccessUnchecked = true;
  // Provenance on what the page shows, an answer its label decided included.
  return withShownProvenance(
    appConfig,
    viewerOf(req.user?.userId, req.user?.orgId, connectionLimitOf(req.user)),
    withAuthorsOf(
      messages,
      rows.slice(lead.length, lead.length + messages.length),
    ),
    settled,
  );
};

const RASTER_IMAGE_MIMES = new Set([
  'image/jpeg',
  'image/jpg',
  'image/png',
  'image/webp',
]);
// A decode allocates by pixel count, not file size: a 5 MiB PNG can hold
// hundreds of megapixels. 50 MP admits a 48 MP camera photo (8000 × 6000).
const MAX_ATTACHMENT_IMAGE_PIXELS = 50_000_000;
// The image types an attachment can be stored as, by what its bytes are.
const ATTACHMENT_MIME_BY_FORMAT: Partial<Record<RasterImageFormat, string>> = {
  jpeg: 'image/jpeg',
  png: 'image/png',
};

export interface NormalizedAttachmentFile {
  fileName: string;
  mimeType: string;
  size: number;
  buffer: Buffer;
}

/**
 * Rejects an image that does not decode as a raster or is over the pixel cap,
 * and forwards every file's bytes exactly as uploaded: the stored file is what
 * downloads, code and other apps receive, so it stays the user's original. The
 * query service shrinks only the copy the model reads.
 */
export const validateAttachmentFile = async (
  file: Express.Multer.File,
): Promise<NormalizedAttachmentFile> => {
  const passthrough: NormalizedAttachmentFile = {
    fileName: file.originalname,
    mimeType: file.mimetype,
    size: file.size,
    buffer: file.buffer,
  };
  if (!RASTER_IMAGE_MIMES.has((file.mimetype || '').toLowerCase())) {
    return passthrough;
  }

  // Magic bytes reject SVG, but they also accept a bare PNG signature.
  const invalidImageMessage = `${file.originalname} is not a valid JPEG, PNG or WebP image`;
  const format = assertRasterImage(
    file.buffer,
    ['jpeg', 'png', 'webp'],
    invalidImageMessage,
  );
  let pixels: number;
  try {
    const { width, height } = await sharp(file.buffer).metadata();
    pixels = width * height;
  } catch {
    throw new BadRequestError(invalidImageMessage);
  }
  if (pixels > MAX_ATTACHMENT_IMAGE_PIXELS) {
    throw new BadRequestError(
      `${file.originalname} is too large to attach: images can be at most 50 megapixels`,
    );
  }
  try {
    await sharp(file.buffer, { limitInputPixels: MAX_ATTACHMENT_IMAGE_PIXELS })
      .raw()
      .toBuffer();
  } catch {
    throw new BadRequestError(invalidImageMessage);
  }
  // A browser labels a file by its name, so a renamed screenshot arrives as
  // the wrong type: store the type its bytes are. A WebP keeps its label:
  // WebP is not an attachment type, so relabelling it would refuse an upload
  // that works today.
  const actualMime = ATTACHMENT_MIME_BY_FORMAT[format];
  return actualMime ? { ...passthrough, mimeType: actualMime } : passthrough;
};

export const SUPPORTED_CHAT_ATTACHMENT_MIMETYPES = new Set([
  'image/jpeg',
  'image/jpg',
  'image/png',
  'application/pdf',
  'text/plain',
  'text/markdown',
  'text/mdx',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document', // .docx
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', // .xlsx
  'text/csv',
  'text/tab-separated-values', // .tsv
  // PowerPoint, and the types that follow it into the file-type registry (`chat_max_bytes`).
  ...Object.values(CHAT_ATTACHMENT_MIME_TO_CANONICAL),
]);

/** Per file, unless the registry gives its type a cap of its own (a deck carries its pictures and fonts). */
export const CHAT_ATTACHMENT_DEFAULT_MAX_BYTES = 5 * 1024 * 1024;

/** The largest file any chat attachment type may be: what multer has to let through. */
export const CHAT_ATTACHMENT_UPLOAD_MAX_BYTES = Math.max(
  CHAT_ATTACHMENT_DEFAULT_MAX_BYTES,
  ...Object.values(CHAT_ATTACHMENT_MAX_BYTES),
);

/** What one upload may carry in all, as the query service enforces it: ten files at the default cap, or two decks. */
export const CHAT_ATTACHMENT_MAX_REQUEST_BYTES =
  10 * CHAT_ATTACHMENT_DEFAULT_MAX_BYTES;

/** The multipart framing and the conversationId field, on top of the files. */
export const CHAT_ATTACHMENT_FIELDS_BYTES = 1024 * 1024;

export const chatAttachmentMaxBytes = (mimeType: string): number => {
  // The internal route forwards the type as sent, so an alias is looked up by its canonical type.
  const declared = mimeType.trim().toLowerCase();
  const canonical = Object.prototype.hasOwnProperty.call(
    CHAT_ATTACHMENT_MIME_TO_CANONICAL,
    declared,
  )
    ? CHAT_ATTACHMENT_MIME_TO_CANONICAL[declared]
    : declared;
  return (
    (canonical && CHAT_ATTACHMENT_MAX_BYTES[canonical]) ||
    CHAT_ATTACHMENT_DEFAULT_MAX_BYTES
  );
};

/**
 * Refuses a file over its type's cap, or an upload over the total, from the bytes multer received (never the size a
 * client declares). Before base64: that copy is a third larger again.
 */
export const assertChatAttachmentSizes = (
  files: Pick<Express.Multer.File, 'originalname' | 'mimetype' | 'size'>[],
): void => {
  let total = 0;
  for (const file of files) {
    const max = chatAttachmentMaxBytes(file.mimetype || '');
    if (file.size > max) {
      throw new LargePayloadError(
        `${file.originalname} is larger than the ${Math.floor(max / (1024 * 1024))} MB a file attached to a message can be. Attach a smaller file, or add it to a knowledge base.`,
      );
    }
    total += file.size;
  }
  if (total > CHAT_ATTACHMENT_MAX_REQUEST_BYTES) {
    throw new LargePayloadError(
      'These attachments are too large to upload together. Attach fewer or smaller files.',
    );
  }
};

// Every extension a supported type is commonly saved with: a named file's type is decided by its extension, so a
// spelling missing here refuses a file the browser labels correctly (Windows saves web images as .jfif and labels
// .log text/plain).
const CHAT_ATTACHMENT_MIME_BY_EXTENSION: Record<string, string> = {
  pdf: 'application/pdf',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  jpe: 'image/jpeg',
  jfif: 'image/jpeg',
  png: 'image/png',
  txt: 'text/plain',
  text: 'text/plain',
  log: 'text/plain',
  md: 'text/markdown',
  markdown: 'text/markdown',
  mkd: 'text/markdown',
  mdx: 'text/mdx',
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  csv: 'text/csv',
  tsv: 'text/tab-separated-values',
  ...CHAT_ATTACHMENT_EXTENSION_TO_MIME,
};

/** Types a client sends when it does not know the real one (curl, SDKs, some browsers). */
const GENERIC_UPLOAD_MIMETYPES = new Set([
  '',
  'application/octet-stream',
  'binary/octet-stream',
  'application/x-binary',
  'application/binary',
]);

/** `image/jpg` and `image/jpeg` are one type with two spellings; a registry alias (application/x-mspowerpoint) is its canonical type. */
const canonicalChatMime = (mime: string): string => {
  if (mime === 'image/jpg') return 'image/jpeg';
  return Object.prototype.hasOwnProperty.call(
    CHAT_ATTACHMENT_MIME_TO_CANONICAL,
    mime,
  )
    ? (CHAT_ATTACHMENT_MIME_TO_CANONICAL[mime] ?? mime)
    : mime;
};

const REGISTRY_CHAT_MIMETYPES = new Set(
  Object.values(CHAT_ATTACHMENT_MIME_TO_CANONICAL),
);

/**
 * A file name's extension, lower-cased, or undefined when it has none. A leading dot (`.env`) starts a name, not an
 * extension, as Python's `Path.suffix` reads it. A trailing dot is an empty extension, which no type has: Windows
 * drops it, so `run.exe.` would save as `run.exe`.
 */
const chatAttachmentExtension = (name: string): string | undefined => {
  const dot = name.lastIndexOf('.');
  return dot <= 0 ? undefined : name.slice(dot + 1).toLowerCase();
};

/**
 * The supported attachment type for an upload, or null. A file name with an extension decides the type: a declared
 * type is honoured only when the extension maps to a supported type of the same kind, so a `run.exe` sent as
 * `text/plain` is not stored as text, and an unknown or disallowed extension is refused whatever the header claims. A generic or
 * missing declared type (curl, SDKs, some browsers) falls back to the extension, so `curl -F files=@x.xlsx` is not
 * refused for a type the error says is supported. A name without an extension (`README`) keeps a supported declared
 * type, as before.
 */
export const resolveChatAttachmentMimeType = (
  file: Pick<Express.Multer.File, 'mimetype' | 'originalname'>,
): string | null => {
  const declared = (file.mimetype || '').trim().toLowerCase();
  const extension = chatAttachmentExtension(file.originalname || '');
  // Own keys only: a file named "x.constructor" would otherwise resolve to Object.
  const fromExtension =
    extension !== undefined &&
    Object.prototype.hasOwnProperty.call(
      CHAT_ATTACHMENT_MIME_BY_EXTENSION,
      extension,
    )
      ? (CHAT_ATTACHMENT_MIME_BY_EXTENSION[extension] ?? null)
      : null;
  // A generic or missing type is the client saying "I don't know": trust the extension.
  if (GENERIC_UPLOAD_MIMETYPES.has(declared)) return fromExtension;
  const canonical = canonicalChatMime(declared);
  if (!SUPPORTED_CHAT_ATTACHMENT_MIMETYPES.has(canonical)) return null;
  if (extension === undefined) return canonical;
  if (!fromExtension) return null;
  // A browser labels .ppt and .pptx alike: which of the registry's types the bytes are is the reader's call.
  if (
    REGISTRY_CHAT_MIMETYPES.has(canonical) &&
    REGISTRY_CHAT_MIMETYPES.has(fromExtension)
  ) {
    return canonical;
  }
  // busboy labels a part sent without a Content-Type text/plain, so on a named file it says no more than a generic
  // type. Text labels are loose (a .md as text/plain, a .tsv as text/csv), and an image is stored as the type its
  // bytes are (validateAttachmentFile), so within text or images the extension decides.
  const family = canonical.slice(0, canonical.indexOf('/') + 1);
  return canonical === fromExtension ||
    canonical === 'text/plain' ||
    ((family === 'text/' || family === 'image/') &&
      fromExtension.startsWith(family))
    ? fromExtension
    : null;
};

export const uploadChatAttachments =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    let clientGone: AbortSignal | undefined;
    try {
      const files = (req.files as Express.Multer.File[]) || [];
      if (!Array.isArray(files) || files.length === 0) {
        throw new BadRequestError('At least one file is required');
      }

      for (const file of files) {
        const resolved = resolveChatAttachmentMimeType(file);
        if (!resolved) {
          const received = (file.mimetype || '').trim() || 'none';
          throw new BadRequestError(
            `Unsupported attachment type: ${file.originalname} (received content type: ${received}). Supported types: PDF, JPEG, PNG, TXT, MD, MDX, DOCX, XLSX, PPTX, PPT, CSV, TSV.`,
          );
        }
        file.mimetype = resolved;
      }
      assertChatAttachmentSizes(files);

      const conversationIdRaw = req.body?.conversationId;
      const conversationId =
        typeof conversationIdRaw === 'string' &&
        conversationIdRaw.trim().length > 0
          ? conversationIdRaw.trim()
          : null;

      const normalizedFiles = await Promise.all(
        files.map((file) => validateAttachmentFile(file)),
      );

      const aiPayload = {
        conversationId,
        attachments: normalizedFiles.map((file) => ({
          fileName: file.fileName,
          mimeType: file.mimeType,
          size: file.size,
          contentBase64: file.buffer.toString('base64'),
        })),
      };

      clientGone = abortOnClientClose(res);
      const aiCommandOptions: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/chat/attachments/upload`,
        method: HttpMethod.POST,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
        body: aiPayload,
        // Every attempt stores the files as new records, so a retry after a
        // slow first attempt leaves duplicates the user never sees.
        maxAttempts: 1,
        // The client left (a removed chip, a closed tab): the query service stops reading and storing the file.
        signal: clientGone,
      };

      const aiServiceCommand = new AIServiceCommand(aiCommandOptions);
      const aiResponse = await aiServiceCommand.execute();
      // Every refusal leaves in the error envelope, with Retry-After: the query service answers `{detail}`, and a
      // 5xx's words reach the reader only when they were written for one.
      if (aiResponse.statusCode >= 400) {
        throw handleBackendError(aiResponse, 'Upload Chat Attachments');
      }
      const statusCode = aiResponse?.statusCode || 500;
      const responseData = aiResponse?.data || {};

      res.status(statusCode).json(responseData);
    } catch (error: any) {
      // Nobody is waiting for an answer: an upload the client abandoned is not a server error.
      if (clientGone?.aborted && !res.writableFinished) return;
      next(handleBackendError(error, 'Upload Chat Attachments'));
    }
  };

/**
 * DELETE /api/v1/conversations/attachments/:recordId
 * DELETE /api/v1/agents/:agentKey/conversations/attachments/:recordId
 *
 * Fire-and-forget endpoint called by the frontend when the user removes an
 * attachment chip after its upload has completed. The Node.js layer simply
 * proxies to the Python Query service which handles graph cleanup.
 * A failure is answered with the query service's status, as it always was.
 * A 4xx also carries the service's reason, so an API caller can tell a missing
 * attachment from a refused delete; the web app asks for no error toast, since
 * the chip is already gone from the UI.
 */
export const deleteChatAttachment =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { recordId } = req.params as { recordId: string };

      // Use a raw fetch rather than AIServiceCommand.execute() because the
      // Python endpoint returns 204 No Content (empty body) and execute()
      // unconditionally calls response.json(), which throws on an empty body.
      const aiUrl = `${appConfig.aiBackend}/api/v1/chat/attachments/${encodeURIComponent(recordId.trim())}`;

      // Mirror the header-filtering that BaseCommand.sanitizeHeaders() applies.
      const allowedHeaders = new Set(['content-type', 'authorization']);
      const forwardHeaders: Record<string, string> = Object.fromEntries(
        Object.entries(req.headers as Record<string, string>).filter(([k]) =>
          allowedHeaders.has(k.toLowerCase()),
        ),
      );

      const aiRes = await upstreamFetch(aiUrl, {
        method: 'DELETE',
        headers: injectRequestHeaders(forwardHeaders),
      });
      if (!aiRes.ok) {
        // A bare status left API callers without a reason. A 5xx is answered as every relay answers a failing
        // service (a 500 is a 502, a 503 stays a 503), with a body; a 4xx carries its reason when the mapping keeps
        // its status, and is answered bare otherwise.
        const data: unknown = await aiRes.json().catch(() => undefined);
        const mapped = handleBackendError(
          { statusCode: aiRes.status, data },
          'Delete Chat Attachment',
        );
        if (
          aiRes.status >= 500 ||
          (mapped as { statusCode?: number }).statusCode === aiRes.status
        ) {
          throw mapped;
        }
      }
      res.status(aiRes.status || 204).end();
    } catch (error: any) {
      next(handleBackendError(error, 'Delete Chat Attachment'));
    }
  };

export const uploadChatAttachmentsInternal =
  (appConfig: AppConfig, keyValueStoreService?: KeyValueStoreService) =>
  async (
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ) => {
    let clientGone: AbortSignal | undefined;
    try {
      await hydrateScopedRequestAsUser(req, appConfig, keyValueStoreService);

      const files = (req.files as Express.Multer.File[]) || [];
      if (!Array.isArray(files) || files.length === 0) {
        throw new BadRequestError('At least one attachment is required');
      }

      assertChatAttachmentSizes(files);
      const normalizedFiles = await Promise.all(
        files.map((file) => validateAttachmentFile(file)),
      );

      const attachments = normalizedFiles.map((file) => ({
        fileName: file.fileName,
        mimeType: file.mimeType,
        size: file.size,
        contentBase64: file.buffer.toString('base64'),
      }));

      const conversationIdRaw = req.body?.conversationId;
      const conversationId =
        typeof conversationIdRaw === 'string' &&
        conversationIdRaw.trim().length > 0
          ? conversationIdRaw.trim()
          : null;

      const isServiceAgent =
        (req as AuthenticatedUserRequest).user?.isServiceAccount === true;

      const aiPayload = { conversationId, attachments, isServiceAgent };

      clientGone = abortOnClientClose(res);
      const aiCommandOptions: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/chat/attachments/upload`,
        method: HttpMethod.POST,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
        body: aiPayload,
        // Not retried, for the same reason as uploadChatAttachments.
        maxAttempts: 1,
        // The client left (a removed chip, a closed tab): the query service stops reading and storing the file.
        signal: clientGone,
      };

      const aiServiceCommand = new AIServiceCommand(aiCommandOptions);
      const aiResponse = await aiServiceCommand.execute();
      // In the error envelope, as on the public route.
      if (aiResponse.statusCode >= 400) {
        throw handleBackendError(
          aiResponse,
          'Upload Chat Attachments (Internal)',
        );
      }
      const statusCode = aiResponse?.statusCode || 500;
      const responseData = aiResponse?.data || {};

      res.status(statusCode).json(responseData);
    } catch (error: any) {
      // Nobody is waiting for an answer: an upload the client abandoned is not a server error.
      if (clientGone?.aborted && !res.writableFinished) return;
      next(handleBackendError(error, 'Upload Chat Attachments (Internal)'));
    }
  };

/** Adapts a user-facing stream controller to a service-account route: hydrates the scoped user, then runs it. */
const asInternal =
  (
    factory: ReturnType<typeof firstSendStream>,
    appConfig: AppConfig,
    keyValueStoreService?: KeyValueStoreService,
  ) =>
  async (
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      await hydrateScopedRequestAsUser(req, appConfig, keyValueStoreService);
      await factory(req, res, next);
    } catch (error) {
      next(error);
    }
  };

export const streamChat = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
): ReturnType<typeof firstSendStream> =>
  firstSendStream(appConfig, deps, 'assistant');

export const streamChatInternal = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
): ReturnType<typeof asInternal> =>
  asInternal(streamChat(appConfig, deps), appConfig);

export const addMessageStream = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
): ReturnType<typeof followUpStream> =>
  followUpStream(appConfig, deps, 'assistant');

export const addMessageStreamInternal = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
): ReturnType<typeof asInternal> =>
  asInternal(addMessageStream(appConfig, deps), appConfig);

/** The most pinned chats a list page reads to put them first. */
export const getAllConversations = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const startTime = Date.now();
  try {
    const userId = req.user?.userId;
    const orgId = req.user?.orgId;
    if (!userId || !orgId) {
      throw new BadRequestError('User ID and Organization ID are required');
    }
    const { conversationId } = req.query;
    logger.debug('Fetching conversations', {
      requestId,
      message: 'Fetching conversations',
      userId,
      conversationId: req.query.conversationId,
      queryParams: Object.keys(req.query),
    });

    const source = req.query.source ?? 'owned';
    if (source !== 'owned' && source !== 'shared') {
      throw new BadRequestError(
        "Query param 'source' must be 'owned' or 'shared'",
      );
    }

    const { skip, limit, page } = getPaginationParams(req);
    const isOwned = source === 'owned';
    // A pin belongs to its owner, so only the owner's own list is pinned-first.
    const sortOptions = buildSortOptions(req, { pinnedFirst: isOwned });
    const ctx = conversationContextOf(req);
    const { part, queryConstraints } = await buildListQuery(req, {
      orgId,
      part: {
        scope: listScopeOf(req),
        archived: 'no',
        // Chats shared with the user include agent chats, so the recipient can open them from the sidebar without first
        // finding the agent. Owned chats stay plain-chat only: agent chats are listed per agent.
        ...(isOwned && { chatsOnly: true }),
        // A Compare models branch is opened by its id, never listed.
        ...(typeof conversationId === 'string' && { id: conversationId }),
      },
    });
    // Other people's pins of a shared chat are theirs alone, so they order only their own shared list.
    const ownPinIds = isOwned
      ? undefined
      : await conversationExtensions().pins.ownIds(ctx);
    // The count is exact, as main's was; one row past the page tells whether another page follows.
    const { rows, total: totalCount } = await convRepo().listConversations({
      ...part,
      orgId,
      userId,
      sort: sortOptions as Record<string, 1 | -1>,
      skip,
      limit: limit + 1,
      countCap: 0,
      ...(ownPinIds !== undefined && { ownPinIds: ownPinIds.map(String) }),
      editionSelect: listViews().select(ctx),
    });
    const conversations = rows.slice(0, limit);
    const ownPinned = new Set(ownPinIds?.map(String));

    const views = await listViews().accessViews(ctx, conversations);
    const decorate = await listViews().rowDecorator(ctx, conversations);
    let processedConversations = conversations.map((conversation: any) => {
      const row = conversation as IConversation;
      const id = String(conversation._id);
      const listed = decorate(
        addComputedFields(
          isOwned ? row : withoutSharedWith(row),
          userId,
          views.get(id),
        ),
      );
      return ownPinned.has(id) ? { ...listed, isPinned: true } : listed;
    });
    if (!isOwned) {
      processedConversations = await attachSharedBy(
        processedConversations,
        orgId,
      );
    }

    const response = {
      conversations: processedConversations,
      source,
      pagination: {
        ...buildPaginationMetadata(totalCount, page, limit),
        hasNextPage: rows.length > limit,
      },
      filters: buildFiltersMetadata(queryConstraints, req.query),
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    };

    logger.debug('Successfully fetched conversations', {
      requestId,
      count: conversations.length,
      totalCount,
      duration: Date.now() - startTime,
    });

    res.status(200).json(response);
  } catch (error: any) {
    next(error);
  }
};

const defaultUsers = new MongoUserDirectory();

export const getConversationById =
  (
    appConfig: AppConfig,
    users: IUserDirectory = defaultUsers,
    checks: ViewerChecks = {},
  ) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    const { conversationId } = req.params;
    try {
      const { sortBy = 'createdAt', sortOrder = 'desc', ...query } = req.query;
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;

      logger.debug('Fetching conversation by ID', {
        requestId,
        conversationId,
        userId,
        timestamp: new Date().toISOString(),
      });
      // Get pagination parameters
      const { page, limit } = getPaginationParams(req);

      // Build message filter
      const messageFilter = buildMessageFilter(req);

      // Get sort options for messages
      const messageSortOptions = buildMessageSortOptions(
        sortBy as string,
        sortOrder as string,
      );

      const grant = conversationGrantOf(req);
      // Read before the rows: a change that lands while they are read moves `rev` past this value, so a reader that
      // resumes from it still gets that change.
      const session = await convRepo().findDetail(
        CHAT_SCOPE,
        String(grant.session._id),
        String(orgId),
        { liveOnly: true, editionFilter: editionKindOf(req) },
      );

      if (!session) {
        throw new NotFoundError('Conversation not found');
      }

      const sessionId = session._id;
      const harness = await harnessSessionView(sessionId, session.orgId);

      // Only the rows the caller is given count, and fill the pages.
      const rowFilter =
        (await conversationExtensions().details.rowFilter?.(req, sessionId)) ??
        {};
      const totalMessages = await convRepo().countMessages(
        sessionId,
        String(orgId),
        { rowFilter },
      );

      const { skip, limit: effectiveLimit } = olderMessagesWindow(
        totalMessages,
        page,
        limit,
      );

      // A fork written before forks detached their copies names the original's runs (FORKFIX).
      const messages = await withForeignRunsDetached(
        { _id: sessionId, metadata: harness.metadata },
        String(orgId),
        await getMessages(sessionId, {
          orgId,
          skip,
          limit: effectiveLimit,
          total: totalMessages,
          populateCitations: true,
          filter: rowFilter,
        }),
      );

      // MEM-V2-CIT-3b: the page's answer citations are checked after it is served; the page never waits for them.
      void checkOnView(String(orgId), citationsOfMessages(messages));

      await conversationExtensions().content.viewed({
        appConfig,
        conversationId: sessionId,
        ownerId: session.initiator ?? '',
        earlierOwnerIds: earlierFileOwnersOf(session),
        viewerId: String(userId),
        orgId: String(orgId),
        page,
        messages,
        requestId,
      });

      const conversationWithMessages = attachMessages(
        session,
        messages,
        userId,
        {
          asStored: true,
        },
      );

      // Whose read it is, and whether the harness's citation check could be made (set by withViewerChecks).
      const viewerRead = {
        orgId: String(orgId),
        sessionId: sessionId,
        checkFailed: false,
      };
      const baseResponse = await attachSharedByIfRecipient(
        await withViewerChecks(
          buildConversationResponse(
            withServedAssistantMode({
              ...conversationWithMessages,
              harnessVersion: harness.harnessVersion,
            }) as unknown as IChatSessionDocument & {
              harnessVersion?: string;
            },
            userId,
            {
              page,
              limit,
              skip,
              totalMessages,
              hasNextPage: skip > 0,
              hasPrevPage: skip + effectiveLimit < totalMessages,
            },
            conversationWithMessages?.messages || [],
            accessViewOf(req),
          ),
          req,
          checks,
          viewerRead,
        ),
        orgId,
      );

      const conversationResponse =
        await conversationExtensions().details.decorate(
          req,
          { ...baseResponse, rev: session.rev ?? 0 },
          messages,
          { users, ownerId: grant.session.userId.toString() },
        );
      // Hidden in stored order, then sorted as the client asked: a turn's tool rows follow their
      // answer, and `sortBy` must not separate them first.
      const initiatorId = session.initiator;
      const seen: { recordAccessUnchecked?: true } = {};
      const shown = await redactPageForViewer(
        req,
        appConfig,
        {
          _id: sessionId,
          orgId: session.orgId,
          initiator: initiatorId,
        },
        conversationResponse.messages,
        messages,
        skip,
        totalMessages,
        rowOwnerOf(initiatorId),
        checks.citations?.checksRecords() === true,
        viewerRead.checkFailed,
        rowFilter,
        seen,
      );
      // A row the caller is given none of (the reader check's `absent`) is left out, not even shown as hidden.
      const redacted = withoutAbsent(
        conversationExtensions().details.afterReaderCheck(
          conversationResponse.messages,
          shown,
          { req, response: conversationResponse, stored: messages },
        ),
      );
      conversationResponse.messages = sortMessages(
        viewWriters(redacted, String(userId)) as unknown as IMessageDocument[],
        messageSortOptions as { field: keyof IMessage },
      ) as unknown as typeof redacted;

      // Build filters metadata using existing helper
      const filtersMetadata = buildFiltersMetadata(
        messageFilter,
        query,
        messageSortOptions,
      );

      const forkView = {
        _id: sessionId,
        orgId: session.orgId,
        metadata: session.metadata,
        agentKey: session.agentKey,
      };
      const [forkedFrom, forks] = await Promise.all([
        resolveForkOrigin(forkView, String(userId)),
        resolveForks(forkView, String(userId)),
      ]);

      // Prepare response using existing format
      const response = {
        conversation: {
          ...conversationResponse,
          ...(forkedFrom && { forkedFrom }),
          ...(forks.length > 0 && { forks }),
          ...scheduleOriginField(session.metadata),
          ...(seen.recordAccessUnchecked && { recordAccessUnchecked: true }),
        },
        filters: filtersMetadata,
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
          conversationId,
          messageCount: totalMessages,
        },
      };

      logger.debug('Conversation fetched successfully', {
        requestId,
        conversationId,
        duration: Date.now() - startTime,
      });

      res.status(200).json(response);
    } catch (error: any) {
      logger[logLevelFor(error)]('Error fetching conversation', {
        requestId,
        conversationId,
        error: error.message,
        stack: error.stack,
        duration: Date.now() - startTime,
      });

      next(error);
    }
  };

/**
 * After a delete commits, its chat's run stops now rather than at the erasure job's first step (SLO #7, QA-LAT-9).
 * A failure is only logged: the erasure job's `cancel_runs` stops it, with the same command id.
 */
async function stopDeletedChatRun(
  stopper: SessionRunStopperPort | undefined,
  orgId: string,
  sessionId: string,
  userId: string,
  requestId: string | undefined,
): Promise<void> {
  if (stopper === undefined) return;
  try {
    await stopper.stop(orgId, sessionId, userId);
  } catch (error: unknown) {
    logger.warn('Deleted chat run not stopped; erasure stops it', {
      requestId,
      conversationId: sessionId,
      errorType: error instanceof Error ? error.name : typeof error,
    });
  }
}

const unitOfWork = createUnitOfWork(envFlag('REPLICA_SET_AVAILABLE'));

const TEMPORARY_STOP_ATTEMPTS = 3;
const TEMPORARY_STOP_WAIT_MS = 3_000;

/** Asks the AI service to stop the run the chat's last question started, as Stop does. A failure is only logged. */
const cancelLastQuestionRun = async (
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  conversationId: string,
  orgId: string,
): Promise<void> => {
  try {
    const [question] = await convRepo().listMessages(conversationId, {
      orgId,
      order: 'desc',
      limit: 1,
      messageTypes: ['user_query'],
    });
    const runId = question?.dto.runId;
    if (runId === undefined) return;
    const answer = await conversationExtensions().turns.cancelRun({
      req,
      appConfig,
      conversationId,
      runId,
    });
    if (answer && answer.statusCode !== 200) {
      throw handleBackendError(answer, 'Stop Temporary Chat');
    }
  } catch (error: unknown) {
    logger.warn('Closed temporary chat: its answer was not stopped', {
      conversationId,
      errorType: error instanceof Error ? error.name : typeof error,
    });
  }
};

/**
 * Stops the answer a temporary chat is still writing and waits for it to end, so the files it saves on its way out
 * are deleted with the chat. A temporary chat runs on today's loop only, never on the harness
 * (`isTemporaryConversation`), so there is no durable run to stop. Returns the hold that keeps a new turn out, or null
 * when the answer did not end in time: the chat is deleted all the same.
 */
const stopTemporaryChatAnswer = async (
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  conversationId: string,
  actor: { orgId: string; userId: string },
): Promise<RunReservation | null> => {
  for (let attempt = 0; attempt < TEMPORARY_STOP_ATTEMPTS; attempt += 1) {
    // Asked again each time: the AI service may not have started the run yet. Not awaited, so a slow answer to it
    // never holds up the close.
    void cancelLastQuestionRun(appConfig, req, conversationId, actor.orgId);
    try {
      return await reserveRun(
        CHAT_SCOPE,
        conversationId,
        actor,
        TEMPORARY_STOP_WAIT_MS,
      );
    } catch (error: unknown) {
      if (!(error instanceof ConflictError)) throw error;
    }
  }
  logger.warn('Closed temporary chat: its answer did not end in time', {
    conversationId,
  });
  return null;
};

export const purgeTemporaryConversation =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next?: NextFunction,
  ): Promise<void> => {
    const conversationId = req.params.conversationId ?? '';
    let hold: RunReservation | null = null;
    try {
      const userId = req.user?.userId as string | undefined;
      const orgId = req.user?.orgId as string | undefined;
      const actor = { orgId: String(orgId), userId: String(userId) };
      const existing = await convRepo().findOwned(
        { kind: 'chat' },
        conversationId,
        actor,
      );
      if (!existing) {
        throw new NotFoundError('Conversation not found');
      }
      if (!isTemporarySession(existing)) {
        throw new BadRequestError('Not a temporary chat');
      }
      if (existing.status === CONVERSATION_STATUS.INPROGRESS) {
        hold = await stopTemporaryChatAnswer(
          appConfig,
          req,
          conversationId,
          actor,
        );
      }
      // Its files first: if they cannot be deleted the chat stays, since its
      // messages are what the expiry sweep finds them by.
      await purgeTemporaryChatSideEffects(appConfig, conversationId, {
        authorization:
          typeof req.headers.authorization === 'string'
            ? req.headers.authorization
            : '',
        ...actor,
      });
      const result = await unitOfWork.run((tx) =>
        convRepo().hardDeleteTemporary(conversationId, actor, tx),
      );
      if (!result) {
        throw new NotFoundError('Conversation not found');
      }
      res.status(HTTP_STATUS.NO_CONTENT).end();
    } catch (error: unknown) {
      // The chat stays for a retry, so it must not read as still answering.
      await releaseRun(hold);
      if (next) next(error);
      else throw error;
    }
  };

const deleteConversation = async (
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
  erasures?: SessionErasureQueue<StoreSession>,
  stopper?: SessionRunStopperPort,
) => {
  const requestId = req.context?.requestId;
  const startTime = Date.now();
  const { conversationId } = req.params;

  try {
    const userId = req.user?.userId;
    const orgId = req.user?.orgId;

    logger.debug('Attempting to delete conversation', {
      requestId,
      message: 'Attempting to delete conversation',
      conversationId,
      userId,
      timestamp: new Date().toISOString(),
    });

    const grantedId = String(conversationGrantOf(req).session._id);

    // The chat's artifacts go first, outside the transaction (a network call
    // would hold it open): if they cannot be deleted the chat stays, so a
    // retry finishes the cleanup instead of orphaning them.
    if (!(await convRepo().findLive(CHAT_SCOPE, grantedId, String(orgId)))) {
      throw new NotFoundError('Conversation not found');
    }
    await deleteConversationArtifacts(appConfig, String(conversationId), req);

    const result = await inShortTransaction(async (tx) => {
      // Soft delete of the chat with the citations its messages carry; an access policy that keeps access versions
      // moves the chat's in the same write.
      const deleted = await convRepo().softDeleteGranted(
        grantedId,
        String(orgId),
        String(userId),
        { bumpAcl: keepsAclVersions() },
        tx,
      );
      if (!deleted) {
        throw new NotFoundError('Conversation not found');
      }
      if (erasures !== undefined) {
        // In the delete's own unit of work, so a lost enqueue is still found (E7B).
        await markErasureRequested(grantedId, String(orgId), Date.now(), tx);
        await erasures.enqueue(
          {
            orgId: String(orgId),
            sessionId: grantedId,
            reason: 'user_delete',
            by: principalRefFor(String(userId)),
          },
          tx,
        );
      }

      await conversationExtensions().events.conversationDeleted(
        req,
        conversationGrantOf(req),
        tx,
      );
      return {
        updatedConversation: deleted.session,
        citationIds: deleted.citationIds,
      };
    });
    await stopDeletedChatRun(
      stopper,
      String(orgId),
      String(conversationId),
      String(userId),
      requestId,
    );
    await discardCompareBranches(orgId, conversationId);
    await revokeDeletedConversationAccess(
      appConfig,
      result.updatedConversation,
    );

    const response = {
      id: conversationId,
      status: 'deleted',
      deletedAt: result.updatedConversation.updatedAt,
      deletedBy: userId,
      citationsDeleted: result.citationIds.length,
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    };

    logger.debug('Conversation deleted successfully', {
      requestId,
      message: 'Conversation deleted successfully',
      conversationId,
      duration: Date.now() - startTime,
    });

    res.status(200).json(response);
  } catch (error: any) {
    next(error);
  }
};

/**
 * DELETE a conversation: soft-deletes it and, in the same transaction,
 * enqueues the erasure of everything stored for it (E7); the response is
 * unchanged. Without a queue (the harness module unbound) only the soft
 * delete happens.
 */
export const deleteConversationByIdWith =
  (
    appConfig: AppConfig,
    erasures?: SessionErasureQueue<StoreSession>,
    stopper?: SessionRunStopperPort,
  ) =>
  (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> =>
    deleteConversation(appConfig, req, res, next, erasures, stopper);

export const deleteConversationById = (
  appConfig: AppConfig,
): ReturnType<typeof deleteConversationByIdWith> =>
  deleteConversationByIdWith(appConfig);

export const shareConversationById =
  (
    appConfig: AppConfig,
    sharing: IConversationSharing = new ConversationSharing(
      appConfig,
      rsAvailable,
    ),
    participants: ParticipantRecorderSource = noParticipantRecorder,
  ) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    const { conversationId } = req.params;
    const { userIds, accessLevel } = req.body;
    try {
      const recorder = await participants();
      logger.debug('Attempting to share conversation', {
        requestId,
        conversationId,
        userIds,
        accessLevel,
        timestamp: new Date().toISOString(),
      });
      if (!userIds || !Array.isArray(userIds) || userIds.length === 0) {
        throw new BadRequestError('userIds is required and must be an array');
      }

      const shared = await sharing.share(
        conversationGrantOf(req),
        callerIdentityOf(req),
        userIds,
        accessLevel === 'write' ? 'write' : 'read',
        recorder,
      );

      logger.debug('Conversation shared successfully', {
        requestId,
        conversationId,
        duration: Date.now() - startTime,
      });

      res.status(200).json({
        id: shared.id,
        isShared: shared.isShared,
        shareLink: shared.shareLink,
        sharedWith: shared.sharedWith,
        ...(accessLevel === 'write' &&
          shared.appliedAccessLevel !== 'write' && {
            warnings: [
              {
                code: 'ACCESS_LEVEL_DOWNGRADED',
                requested: 'write',
                applied: shared.appliedAccessLevel,
              },
            ],
          }),
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      });
    } catch (error: any) {
      next(error);
    }
  };

export const unshareConversationById =
  (
    appConfig: AppConfig,
    sharing: IConversationSharing = new ConversationSharing(
      appConfig,
      rsAvailable,
    ),
    participants: ParticipantRecorderSource = noParticipantRecorder,
  ) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    const { conversationId } = req.params;
    try {
      const { userIds } = req.body;
      const recorder = await participants();
      logger.debug('Attempting to unshare conversation', {
        requestId,
        conversationId,
        userId: req.user?.userId,
        timestamp: new Date().toISOString(),
      });
      if (!userIds || !Array.isArray(userIds) || userIds.length === 0) {
        throw new BadRequestError('userIds is required and must be an array');
      }

      const unshared = await sharing.unshare(
        conversationGrantOf(req),
        callerIdentityOf(req),
        userIds,
        recorder,
      );

      logger.debug('Conversation unshared successfully', {
        requestId,
        conversationId,
        duration: Date.now() - startTime,
      });

      res.status(200).json({
        id: unshared.id,
        isShared: unshared.isShared,
        shareLink: unshared.shareLink,
        sharedWith: unshared.sharedWith,
        unsharedUsers: userIds,
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      });
    } catch (error: any) {
      next(error);
    }
  };

/** An agent chat's share: read-only and owner-only with collaborative chats off (see `ConversationSharing`). */
export const shareAgentConversation = shareConversationById;

export const unshareAgentConversation = unshareConversationById;

/**
 * PUT /api/v1/conversations/:conversationId/project
 * PUT /api/v1/agents/:agentKey/conversations/:conversationId/project
 * @desc Link or unlink a chat/agent session to a project. Authorized by the
 * route's `linkProject` guard (owner only; a shared recipient cannot move
 * someone else's conversation between projects). `projectId: null` unlinks.
 * An agent chat can only be unlinked: linking one is refused (403). `ProjectService.assertAccess`
 * enforces the caller has at least viewer access to the target project
 * (cross-org / no-access -> 404, never a leak of the project's existence).
 */
export const setConversationProject = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
  // Passed by the router so a team member can move a chat into the project.
  appConfig?: AppConfig,
) => {
  try {
    const userId = req.user?.userId;
    const orgId = req.user?.orgId;
    const { agentKey } = req.params;
    const { projectId } = req.body as { projectId: string | null };
    // An agent chat can leave a project (unlink), never go in one.
    if (agentKey && projectId !== null) {
      throw agentChatNotInProjectError();
    }

    const scope: SessionScope = agentKey
      ? { kind: 'agent', agentKey }
      : CHAT_SCOPE;
    const grantedId = String(conversationGrantOf(req).session._id);

    const conversation = await convRepo().findLive(
      scope,
      grantedId,
      String(orgId),
    );
    if (!conversation) {
      throw new NotFoundError('Conversation not found or unauthorized');
    }

    let update: Record<string, unknown>;
    let link: {
      projectId: string;
      projectVisibility: 'private' | 'project';
    } | null = null;
    if (projectId === null) {
      const placed = placementChange(placementOf(conversation), {});
      update = {
        $unset: { projectId: '', projectVisibility: '', ...placed.unset },
        ...aclVersionBump(),
      };
    } else {
      await ProjectsFeature.assertEnabled();
      const { project } = await ProjectService.assertAccess(
        orgId,
        userId,
        projectId,
        'viewer',
        appConfig ? await resolveCallerTeamIds(req, appConfig) : [],
      );
      ProjectService.assertNotArchived(project);
      // A move keeps the chat's visibility setting (project readers become the target's members); the target's
      // default applies to new chats only.
      const projectVisibility = await resolveMovedChatProjectVisibility(
        String(orgId),
        conversation,
      );
      const placed = placementChange(placementOf(conversation), {
        projectId,
        visibility: projectVisibility,
      });
      link = { projectId, projectVisibility };
      update = {
        $set: {
          projectId,
          projectVisibility,
          ...placed.set,
        },
        ...(Object.keys(placed.unset).length > 0 && { $unset: placed.unset }),
        ...aclVersionBump(),
      };
      void ProjectService.touchActivity(projectId);
    }

    // An access policy that moves more than the link (placement fields, access versions) applies its whole change.
    const updated = needsEditionUpdate(update, [
      'projectId',
      'projectVisibility',
    ])
      ? await convRepo().applyEditionUpdate(
          scope,
          grantedId,
          String(orgId),
          update,
        )
      : await convRepo().setProjectLink(scope, grantedId, link);
    if (!updated) {
      throw new InternalServerError(
        'Failed to update conversation project link',
      );
    }
    await announceProjectMove({
      chat: {
        orgId: String(orgId),
        conversationId: String(conversationGrantOf(req).session._id),
        ...(agentKey && { agentKey }),
      },
      ownerId: conversation.userId,
      before: conversation,
      after: updated,
    });

    // Explicit nulls: an unlinked session has no projectId, and JSON would drop the key.
    res.status(200).json({
      conversationId: updated._id,
      projectId: updated.projectId ?? null,
      projectVisibility: updated.projectVisibility ?? null,
    });
  } catch (error: any) {
    next(error);
  }
};

/**
 * PATCH /api/v1/conversations/:conversationId/project-visibility
 * PATCH /api/v1/agents/:agentKey/conversations/:conversationId/project-visibility
 * @desc Override, per conversation, whether this chat is visible to other
 * members of its project ('project') or stays visible only to its owner
 * ('private', the default — see plan's "Chats in shared projects are
 * private by default"). Requires the session already be linked to a project.
 * Refused (403) on the agent route: agent chats are never in a project.
 */
export const setConversationProjectVisibility = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  try {
    const orgId = req.user?.orgId;
    const { agentKey } = req.params;
    const { visibility } = req.body as { visibility: 'private' | 'project' };
    // An agent chat is never in a project, so it has no visibility to one to set.
    if (agentKey) {
      throw agentChatNotInProjectError();
    }

    const scope: SessionScope = agentKey
      ? { kind: 'agent', agentKey }
      : CHAT_SCOPE;
    const grantedId = String(conversationGrantOf(req).session._id);

    const conversation = await convRepo().findLive(
      scope,
      grantedId,
      String(orgId),
    );
    if (!conversation) {
      throw new NotFoundError('Conversation not found or unauthorized');
    }
    if (!conversation.projectId) {
      throw new BadRequestError('Conversation is not linked to a project');
    }

    const before = placementOf(conversation);
    const placed = placementChange(before, { ...before, visibility });
    const update = {
      $set: { projectVisibility: visibility, ...placed.set },
      ...(Object.keys(placed.unset).length > 0 && { $unset: placed.unset }),
      ...aclVersionBump(),
    };
    // An access policy that moves more than the visibility applies its whole change.
    const updated = needsEditionUpdate(update, ['projectVisibility'])
      ? await convRepo().applyEditionUpdate(
          scope,
          grantedId,
          String(orgId),
          update,
        )
      : await convRepo().setProjectVisibility(scope, grantedId, visibility);
    if (!updated) {
      throw new InternalServerError('Failed to update conversation visibility');
    }
    // Readable by the project or not decides which section of its owner's project sidebar the chat is in.
    if (
      (conversation.projectVisibility === 'project') !==
      (visibility === 'project')
    ) {
      await announceToReaders(
        {
          orgId: String(orgId),
          conversationId: String(conversationGrantOf(req).session._id),
          ...(agentKey && { agentKey }),
        },
        conversation.projectId,
        [conversation.userId],
      );
    }

    res.status(200).json({
      conversationId: updated._id,
      projectVisibility: updated.projectVisibility,
    });
  } catch (error) {
    next(error);
  }
};

/**
 * Configuration for regeneration function
 */
interface RegenerationConfig {
  isAgentSession: boolean;
  /** The kind of conversation the route regenerates in, and the guard's own condition on it when it set one. */
  lookup: (
    req: AuthenticatedUserRequest,
    agentKey?: string,
  ) => { scope: SessionScope; editionFilter?: EditionSessionFilter };
  buildAIEndpoint: (appConfig: AppConfig, agentKey?: string) => string;
}

/** Whether two lists name the same files, whatever their order. */
export function sameAttachmentFiles(
  a: Array<{ recordId: string }> | undefined | null,
  b: Array<{ recordId: string }> | undefined | null,
): boolean {
  const key = (list: Array<{ recordId: string }> | undefined | null): string =>
    (list ?? [])
      .map((file) => file.recordId)
      .sort()
      .join('\n');
  return key(a) === key(b);
}

/** The files of a request once each file appears only once, in the order first named. */
export function uniqueAttachmentFiles<T extends { recordId: string }>(
  files: T[],
): T[] {
  const seen = new Set<string>();
  return files.filter((file) => {
    if (seen.has(file.recordId)) return false;
    seen.add(file.recordId);
    return true;
  });
}

/** Whether messages were added while the answer was written: they are in the chat only in its row. */
const hasAddedMessage = (row: Pick<IMessage, 'parts'>): boolean =>
  (row.parts ?? []).some((part) => part.type === 'user_input');

/** A row of the turn being regenerated, as the lean reads return it. */
type TurnRow = IMessage & { _id: string; seq: number };

/** What the regenerate request was checked against before the run starts. */
interface RegenerationValidation {
  conversation: TurnSession;
  userQuery: TurnRow;
  staleAskToolCallIds: string[];
  cardEdit: CardTurnQuestion | null;
  editBlocked: boolean;
  newerQuestion: boolean;
}

/** A row nobody asked or answered: a system line (a notice about the chat) or a `feedback` row. */
const isNotice = (row: Pick<IMessage, 'messageType'>): boolean =>
  row.messageType === 'system' || row.messageType === 'feedback';

/**
 * Regenerates the answer of a chat or an agent conversation in place. Under an extended
 * guard policy it runs under the lease `runLease()` acquired, on behalf of the caller (who the
 * guard proved asked the question); otherwise the same steps run unfenced.
 */
async function regenerateAnswersInternal(
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
  req: AuthenticatedUserRequest,
  res: Response,
  config: RegenerationConfig,
): Promise<void> {
  refuseRunWhileShuttingDown();
  const requestId = req.context?.requestId;
  const startTime = Date.now();
  const streamRun = new ChatStreamRun(req, res);
  // The stream outlives this request: its writes run in no unit of work of the request's.
  const session: Tx | null = null;
  const { conversationId, messageId, agentKey } = req.params;
  const userId = req.user?.userId;
  const orgId = req.user?.orgId;
  // The agent that wrote the answer being regenerated, when it is not the conversation's own.
  const turns = conversationExtensions().turns;
  const regenGuest = turns.respondingAgentKeyOf(req);
  // Changed answers to the card this reply followed; they take the place of the saved ones.
  const regenAnswersBody = req.body as { answers?: unknown } | undefined;
  const replacementAnswers: string | undefined =
    typeof regenAnswersBody?.answers === 'string'
      ? regenAnswersBody.answers
      : undefined;

  let existingConversation: TurnSession | null = null;
  let reservation: RunReservation | null = null;
  let run: TurnRun | undefined;
  /** Set once the AI service opened the stream: from here a failure is the run's, and replaces its answer. */
  let runStarted = false;

  const modelInfo = extractModelInfo(req.body);
  const protocol = resolveProtocol(
    req.body as Record<string, unknown>,
    req.query,
  );
  const frame = streamFrameOf(req);

  // Every way the turn can end claims it first, so exactly one of them writes the outcome and settles.
  let finished = false;
  const claim = (): boolean => {
    if (finished) return false;
    finished = true;
    live.stopWatching?.();
    return true;
  };
  let completeData: IAIResponse | null = null;
  const contentAccumulator = new StreamedTranscript();
  /** Set once streaming: writes the run's frames; the last frame waits for what it still holds. */
  let relayed: CheckedRelay | undefined;
  // Writes the stream handler starts without awaiting; the terminal write waits for them.
  const pendingWrites: Array<Promise<void>> = [];
  const live: {
    abort?: () => void;
    /** Finishes the run as the stream's end would, once its answer (or error) has arrived. */
    finalizeAnswered?: () => boolean;
    /** Set once streaming: the run's time limits stop counting. */
    stopWatching?: () => void;
    /**
     * Set once streaming: the run has ended, its last frame written (or, the browser gone, its save done). Until then a
     * shutdown waits for it, so it never cuts an answer being saved.
     */
    ended?: () => void;
    /** Set once streaming: what a stopped answer is saved through. */
    answer?: TurnAnswerHooks;
    /** Set once the request is accepted: what the new answer's own unit writes beside it (`rewriteTurn`). */
    rewriteTurn?: TurnRewrite;
    /** Takes back what a turn whose save failed had changed beside its answer. */
    undoRewrite?: () => Promise<void>;
  } = {};
  const endResponse = (): void => {
    res.end();
    live.ended?.();
  };

  /** The end line of a run stopped before its answer: what streamed is its stopped answer. */
  const stoppedEnding = (): StreamEnd => {
    streamRun.sawResult(stoppedAnswer(contentAccumulator));
    return { kind: 'answered' };
  };
  const stopped = async (): Promise<void> => {
    if (!claim()) return;
    streamRun.end(stoppedEnding());
    logger.warn('Run lost its lease; stopping the regeneration', {
      requestId,
      conversationId,
    });
    live.abort?.();
    await gate.settle('stopped');
    await relayed?.written();
    res.write(STOPPED_FRAME);
    endResponse();
  };
  let gate: TurnGate;
  try {
    gate = openTurnGate(req, () => void stopped());
  } catch (error) {
    if (error instanceof LeaseLostError) return;
    throw error;
  }
  /**
   * Ends a run the server gave up on; the user's own Stop never comes here. An answer it was to replace stays, and the
   * run is recorded as failed; a row that held none takes what streamed. Resolves to whether an answer stayed.
   */
  const saveStopped = async (
    ending: StreamEnd = { kind: 'abandoned' },
    failure: { message: string; type: string } = {
      message: CHAT_ERROR_MESSAGES.interrupted,
      type: 'interrupted',
    },
  ): Promise<boolean> => {
    let kept = false;
    try {
      if (existingConversation && messageId) {
        kept = await holdsAnswer(existingConversation, messageId);
      }
      if (kept && existingConversation && messageId) {
        await replaceMessageWithError(
          existingConversation,
          messageId,
          failure.message,
          null,
          failure.type,
          undefined,
          undefined,
          run,
        );
      } else if (existingConversation) {
        const streamed = {
          text: contentAccumulator.getText(),
          parts: contentAccumulator.getParts(),
        };
        const { text, parts } =
          live.answer?.redactStopped?.(streamed.text, streamed.parts) ??
          streamed;
        await savePartialConversation(existingConversation, text, null, {
          replaceMessageId: messageId,
          run,
          parts,
          // A partial answer was shown for the edited question, so the question is saved with it, or neither is.
          ...(text && { rewrite: live.rewriteTurn }),
          sourcesRead: contentAccumulator.getSourcesRead(),
        });
      }
      streamRun.end(ending);
    } catch (err: unknown) {
      streamRun.end({ kind: 'failed', error: err });
      await live.undoRewrite?.();
    }
    await gate.settle(
      kept ? 'failed' : existingConversation ? 'stopped' : 'unstarted',
    );
    return kept;
  };
  // Before any await, so a client that leaves during validation still releases the lease.
  const upstreamAbort = attachUpstreamAbort(res, () => {
    if (live.finalizeAnswered?.()) return;
    if (!claim()) return;
    void saveStopped().finally(() => live.ended?.());
  });
  live.abort = () => {
    upstreamAbort.abort();
  };
  /** The server ends the run (a time limit ran out, or this process is stopping), as `TurnStreamPump` does. */
  const endByServer = async (
    frame: string,
    timedOut = false,
  ): Promise<void> => {
    upstreamAbort.abort();
    if (live.finalizeAnswered?.()) return;
    if (!claim()) return;
    await Promise.all(pendingWrites);
    // A run that went quiet past its limit ended upstream; a shutdown stops it as a Stop would.
    const ending: StreamEnd = timedOut
      ? {
          kind: 'failed',
          error: new GatewayTimeoutError('The run reached its time limit'),
          fromStream: true,
        }
      : stoppedEnding();
    let lastFrame = frame;
    if (
      timedOut &&
      !contentAccumulator.hasContent() &&
      existingConversation &&
      messageId !== undefined
    ) {
      try {
        await replaceMessageWithError(
          existingConversation,
          messageId,
          CHAT_ERROR_MESSAGES.timedOut,
          null,
          'timeout',
          undefined,
          undefined,
          run,
        );
        streamRun.end(ending);
      } catch (err: unknown) {
        streamRun.end({ kind: 'failed', error: err });
      }
      await gate.settle('failed');
    } else if (timedOut) {
      await saveStopped(ending, {
        message: CHAT_ERROR_MESSAGES.timedOut,
        type: 'timeout',
      });
    } else if (await saveStopped(ending)) {
      lastFrame = REGENERATE_SHUTDOWN_FRAME;
    }
    await relayed?.written();
    res.write(lastFrame);
    endResponse();
  };

  // Helper function to validate and get conversation
  async function performRegenerateAnswersValidation(
    tx: Tx,
  ): Promise<RegenerationValidation> {
    if (!conversationId) {
      throw new BadRequestError('Conversation ID is required');
    }

    // The conversation the guard authorised, of the route's kind (or the guard's own).
    const { scope, editionFilter } = config.lookup(req, agentKey);
    const row = await convRepo().findLive(
      scope,
      String(conversationGrantOf(req).session._id),
      String(orgId),
      tx,
      { editionFilter },
    );

    if (!row) {
      throw new NotFoundError('Conversation not found or unauthorized');
    }
    const conversation = asTurnSession(row);

    const rowsOf = async (
      within: {
        messageTypes?: readonly string[];
        afterSeq?: number;
        maxSeq?: number;
      },
      sort: 1 | -1,
      limit: number,
    ): Promise<TurnRow[]> =>
      (
        await convRepo().listMessages(
          row._id,
          {
            orgId: row.orgId,
            ...within,
            order: sort === 1 ? 'asc' : 'desc',
            limit,
          },
          tx,
        )
      ).map((r) => r.dto as unknown as TurnRow);
    // The newest answer and its question, however many rows came after them. An ask_user_question
    // turn ends with `tool_call` rows saved after its answer, so the answer is not always the newest row.
    // A failed run's row stands in its answer's place: Try again redoes it there, and the new answer replaces it.
    const [lastBot] = await rowsOf(
      { messageTypes: ['bot_response', 'error'] },
      -1,
      1,
    );
    // Stored ids are lower case; the route takes either case.
    if (!lastBot || lastBot._id !== messageId?.toLowerCase()) {
      throw new BadRequestError(
        'Can only regenerate the last message in the conversation',
      );
    }
    const refuseIfActed = (answer: TurnRow): Promise<void> =>
      refuseRepeatedAction(
        deps.runJournal?.(),
        row.orgId,
        withFailedTries(answer, row.conversationErrors),
        tx,
      );
    await refuseIfActed(lastBot);
    // Nor when another model's answer to the same question acted, or may yet.
    await refuseRepeatedAction(
      deps.runJournal?.(),
      row.orgId,
      await comparedAnswers(row, lastBot.seq, tx),
      tx,
    );

    const [userQuery] = await rowsOf(
      { messageTypes: ['user_query'], maxSeq: lastBot.seq - 1 },
      -1,
      1,
    );
    if (!userQuery) {
      throw new BadRequestError('No user query found to regenerate response');
    }
    if (isToolApprovalAnswer(userQuery.content)) {
      throw new BadRequestError(
        'This reply came from your answer to an approval request, so it cannot be regenerated. Ask again instead.',
      );
    }
    // The stored question here is the card's answers, which the chat shows as part of the question
    // before it, so an edit goes to that question and the whole card turn is asked again.
    // Whether the request is an edit is decided by the caller; a missing question only matters then.
    const looksLikeCardAnswer = isAskUserQuestionAnswer(userQuery.content);
    const cardTurn = looksLikeCardAnswer
      ? await rowsOf({ maxSeq: lastBot.seq - 1 }, -1, CARD_TURN_ROWS)
      : [];
    const behindCard = looksLikeCardAnswer
      ? findQuestionBehindCard(cardTurn)
      : null;
    // Only a stored card makes a card turn: a question the reader typed with the same first words has none.
    const cardEdit = behindCard?.hasCard ? behindCard : null;
    const editBlocked = looksLikeCardAnswer && behindCard === null;
    // Unless only the card's answers change, the whole card turn is asked again: its earlier replies count too.
    if (cardEdit && !replacementAnswers) {
      const { seq } = cardEdit.question as TurnRow;
      for (const reply of await rowsOf(
        {
          messageTypes: ['bot_response', 'error'],
          afterSeq: seq,
          maxSeq: lastBot.seq - 1,
        },
        -1,
        CARD_TURN_ROWS,
      ))
        await refuseIfActed(reply);
    }
    // This loop asks one question again: the messages added to its answer, or to an earlier reply of the card
    // turn that is asked again whole, would leave the chat with it.
    if (
      hasAddedMessage(lastBot) ||
      (!replacementAnswers &&
        cardTurn.some(
          (row) =>
            cardEdit?.intermediateIds.includes(row._id) && hasAddedMessage(row),
        ))
    ) {
      const askedBy = [lastBot, userQuery]
        .map((asked) => rowAuthorOf(asked, idOfValue(asked.senderId)))
        .find((asker) => asker !== undefined);
      throw addedMessagesRefusal(
        (askedBy ?? String(conversation.userId)) === String(userId) &&
          ![lastBot, ...cardTurn].some((row) =>
            addedByAnother(row.parts, String(userId)),
          ),
      );
    }
    // A question after the newest answer has none of its own (a run that never got to answer), so
    // the answer found here belongs to an older question than the last one.
    const newerQuestion =
      (
        await rowsOf(
          { messageTypes: ['user_query'], afterSeq: lastBot.seq },
          1,
          1,
        )
      ).length > 0;
    // Only a stored card makes these answers: text that starts the same way has no card to re-answer.
    if (replacementAnswers && !cardEdit) {
      throw new BadRequestError(
        'Answers can only replace the answers to a question card.',
      );
    }

    logger.debug('Regenerate answers validation passed', {
      requestId,
      conversationId,
      messageId,
      timestamp: new Date().toISOString(),
    });

    // The turn as it stands before the regeneration overwrites it, oldest first.
    const staleAskToolCallIds = staleAskUserQuestionToolCallIds(
      await rowsOf({ afterSeq: userQuery.seq - 1 }, 1, CARD_TURN_ROWS),
      lastBot._id,
    );

    return {
      conversation,
      userQuery,
      staleAskToolCallIds,
      cardEdit,
      editBlocked,
      newerQuestion,
    };
  }

  /** The last frame of a failed turn, with the conversation as it now stands when the failure was recorded. */
  const sendErrorFrame = async (
    errorMessage: string,
    details: string | undefined,
    withConversation: boolean,
    /** The answer the run was to replace stayed: an earlier run's row, checked for its reader like any other. */
    kept = false,
    code?: string,
  ): Promise<void> => {
    let plainConversation: unknown;
    if (withConversation) {
      try {
        const reloaded = await reloadForErrorFrame(
          conversationId ?? '',
          messageId ?? '',
          run,
          frame,
          session,
        );
        // The conversation an error event carries is hidden for its reader as in a fetch; its error row is this
        // run's own, as an answer frame's new answer is.
        if (reloaded) {
          plainConversation = await conversationForViewer(
            appConfig,
            viewerOf(userId, orgId, connectionLimitOf(req.user)),
            reloaded as { messages?: unknown },
            {
              ...(messageId !== undefined &&
                !kept && { freshIds: [messageId] }),
              identity: callerIdentityOf(req),
              session: readSessionOf(req),
            },
          );
        }
      } catch (reloadError: unknown) {
        logger.error('Failed to reload conversation for error event', {
          requestId,
          error:
            reloadError instanceof Error
              ? reloadError.message
              : String(reloadError),
        });
      }
    }
    await sendSSEErrorEvent(
      res,
      errorMessage,
      details,
      plainConversation,
      protocol,
      code,
    );
  };

  try {
    // Initialize SSE response
    initializeSSEResponse(res, protocol, gate.lease?.runId);

    logger.debug('Attempting to regenerate answers via stream', {
      requestId,
      conversationId,
      messageId,
      timestamp: new Date().toISOString(),
    });

    if (!conversationId) {
      throw new BadRequestError('Conversation ID is required');
    }
    // A lease already holds the thread for this run.
    if (!gate.lease) {
      const { scope, editionFilter } = config.lookup(req, agentKey);
      reservation = await reserveRun(
        scope,
        conversationId,
        { orgId: String(orgId ?? ''), userId: String(userId ?? '') },
        undefined,
        { editionFilter },
      );
      // The chat was deleted or got another owner since the request was let in.
      if (!reservation) {
        throw new NotFoundError('Conversation not found or unauthorized');
      }
      gate = reservedGate(reservation);
    }

    // Validate conversation and message
    let validationResult: RegenerationValidation | null = null;
    validationResult = await inShortTransaction((tx) =>
      performRegenerateAnswersValidation(tx),
    );

    if (!validationResult) {
      throw new NotFoundError('Conversation or message not found');
    }
    streamRun.bind({
      conversationId: String(validationResult.conversation._id),
      agentKey,
    });
    const userQuery = validationResult.userQuery;
    // Only an edit carries these two; their types are not trusted until read.
    const editBody = req.body as { query?: unknown; attachments?: unknown };
    const requestedQuery =
      typeof editBody.query === 'string' ? editBody.query.trim() : '';
    if (
      requestedQuery &&
      (isToolApprovalAnswer(requestedQuery) ||
        isAskUserQuestionAnswer(requestedQuery))
    ) {
      throw new BadRequestError('This question cannot be used as an edit.');
    }
    // The question the chat shows: for a card turn, the first one, not the card's answers.
    const cardEdit = validationResult.cardEdit;
    const shownQuestion =
      (cardEdit?.question as TurnRow | undefined) ?? userQuery;
    const requestedAttachments: IChatAttachmentRef[] | undefined =
      Array.isArray(editBody.attachments)
        ? uniqueAttachmentFiles(editBody.attachments as IChatAttachmentRef[])
        : undefined;
    // Another person's question, as whoever asks now may take it; undefined: asked as stored.
    const asked = await questionAskedAgain(
      { userId: String(userId), orgId: String(orgId) },
      validationResult.conversation as unknown as ChatSessionDto,
      shownQuestion as unknown as MessageDto,
      (req.body as { filters?: Record<string, unknown> }).filters ?? {},
      {
        identity: callerIdentityOf(req),
        ownWords: requestedQuery !== '' || replacementAnswers !== undefined,
      },
    );
    if (asked !== undefined) {
      req.body = {
        ...(req.body as object),
        ...(asked.dates && {
          ...Object.fromEntries(TURN_DATE_KEYS.map((key) => [key, undefined])),
          ...asked.dates,
        }),
        filters: asked.filters,
      };
    }
    const shownText = asked?.query ?? shownQuestion.content;
    const shownFiles =
      (asked?.attachments as unknown as IChatAttachmentRef[] | undefined) ??
      shownQuestion.attachments;
    const textChanged =
      Boolean(requestedQuery) && requestedQuery !== shownText.trim();
    const attachmentsChanged =
      requestedAttachments !== undefined &&
      !sameAttachmentFiles(requestedAttachments, shownFiles);
    // An unchanged edit is a plain regenerate; only a real change rewrites the stored question.
    const isEdit = textChanged || attachmentsChanged;
    if (isEdit && replacementAnswers) {
      throw new BadRequestError(
        'An edit cannot also replace the answers to a question card.',
      );
    }
    if (isEdit && validationResult.editBlocked) {
      throw new BadRequestError(
        'This question cannot be edited. Ask again instead.',
      );
    }
    if (isEdit && validationResult.newerQuestion) {
      throw new BadRequestError(
        'Can only edit the last question in the conversation',
      );
    }
    const editedQuery = isEdit ? requestedQuery || shownText : null;
    // A card turn is asked again from its first question, edited or not: redoing only the reply to
    // the stored answers would keep the old card and its answers, with no way to choose again.
    // Changed answers (`replacementAnswers`) redo the reply to the card instead, so they keep the turn.
    const turnQuery =
      editedQuery ?? (cardEdit && !replacementAnswers ? shownText : null);
    // Another person's question becomes the editor's with the files it is asked with, not with one they can't open.
    const filesLeftOut =
      isEdit &&
      asked !== undefined &&
      !sameAttachmentFiles(shownFiles ?? [], shownQuestion.attachments);
    const editedAttachments = attachmentsChanged
      ? requestedAttachments
      : filesLeftOut
        ? (shownFiles ?? [])
        : undefined;
    const staleAskToolCallIds = validationResult.staleAskToolCallIds;
    // Set only once the request is accepted: an error that reaches the catch below with a
    // conversation in hand replaces the stored answer, which a refused edit must not do.
    existingConversation = validationResult.conversation;
    let turnRun: TurnRun = {
      lease: gate.lease,
      ...(gate.hold && { hold: gate.hold }),
      requestedBy: String(userId),
      inReplyTo: userQuery._id,
      ...sentRunId(req.body),
      ...(regenGuest !== undefined && { respondingAgentKey: regenGuest }),
      replaces: messageId,
      ranAction: () =>
        ranApprovedCall(contentAccumulator.getParts()) ||
        ranApprovedCall(completeData?.parts),
      ...(editedQuery !== null && { editedQuestion: editedQuery }),
      // Its question's: what the turn is kept to holds for every row it writes again.
      ...(userQuery.agentUsersOnly !== undefined && {
        agentUsersOnly: userQuery.agentUsersOnly,
      }),
    };
    run = turnRun;

    // The history is what came before the question being answered again; the turn itself (its
    // question, its answer and any `tool_call` rows beside them) is left out by position.
    // A card turn asked again starts from its first question, so its card rows are not history.
    const storedQuestion =
      turnQuery !== null && cardEdit ? shownQuestion : userQuery;
    const askedQuestion: TurnRow =
      asked === undefined
        ? storedQuestion
        : {
            ...storedQuestion,
            content: replacementAnswers ?? asked.query,
            attachments: shownFiles,
            appliedFilters: asked.appliedFilters,
            // What it replies to, and refers to, was its author's pick.
            ...{ replyTo: undefined, referenceData: undefined },
          };
    const regenHistory = await deps.feed.historyBefore(
      existingConversation._id,
      askedQuestion.seq,
      { orgId: String(existingConversation.orgId), withLabels: true },
    );
    // Compared as the stores compare it: words they keep as the same keep their stored decision here too.
    const newWords =
      editedQuery !== null &&
      textAsStored(editedQuery) !== textAsStored(storedQuestion.content);
    const newWordsOpenCardReply = newWords
      ? openCardReply(
          rowsBefore(regenHistory, regenHistory.length).rows,
          editedQuery,
          Date.now(),
        )
      : undefined;
    // Only the history that goes to the model is checked, not the turn being redone: a hidden answer is never repeated.
    const accessMemo = newReadable();
    const ofAgent = {
      agentKey:
        typeof existingConversation.agentKey === 'string' &&
        existingConversation.agentKey !== ''
          ? existingConversation.agentKey
          : undefined,
    };
    // The history filter first (it reads what each answer names), then only what the reader check lets reach
    // the asker's model, sealed with each row's version.
    const regenGiven = await includableRows(
      {
        userId: String(userId),
        orgId: String(orgId),
        member: true,
        identity: callerIdentityOf(req),
      },
      readSessionOf(req) ?? (existingConversation as unknown as ReaderSession),
      await historyForModel(
        appConfig,
        viewerOf(userId, orgId),
        regenHistory,
        accessMemo,
        { ...ofAgent, ownerId: String(existingConversation.userId) },
      ),
      {
        appConfig,
        known: accessMemo,
        // A service agent's answer the filter emptied for the agent's own sources goes by its label.
        unfiltered: regenHistory,
        ownerId: String(existingConversation.userId),
        ...(typeof existingConversation.agentKey === 'string' &&
          existingConversation.agentKey !== '' && {
            usableAgents: [existingConversation.agentKey],
          }),
        ...turns.regenerationOnRequest?.({
          req,
          run: turnRun,
          conversation: existingConversation,
          query: turnQuery ?? askedQuestion.content,
          rows: regenHistory,
        }),
        // As the follow-up it answers again: the row its question replies to is the sender's pick.
        ...(repliedRowOf(askedQuestion) !== undefined && {
          replyTargetId: repliedRowOf(askedQuestion),
        }),
        // And kept to what its question is: a row kept to anyone else is no part of its history.
        ...(gate.lease !== undefined && {
          keptTo: userQuery.agentUsersOnly ?? [],
        }),
      },
    );
    const regenContext = await turns.regenerationContext({
      req,
      deps,
      conversation: existingConversation,
      // As asked now: an edit's words and files, not the stored ones they replace.
      question:
        turnQuery === null
          ? askedQuestion
          : {
              ...askedQuestion,
              content: turnQuery,
              ...(editedAttachments && { attachments: editedAttachments }),
            },
      history: regenGiven,
      storedHistory: regenHistory,
      access: historyCardAccess(accessMemo),
      gate,
    });
    const previousConversations = regenContext.previousConversations;
    // Given what earlier turns' tools returned: the rows the new answer writes say so.
    if (givesEarlierResults(previousConversations)) {
      turnRun = { ...turnRun, earlierResults: true };
      run = turnRun;
    }
    // A project's own sources are no more its asker's pick than an agent's are.
    const agentChat =
      (typeof existingConversation.agentKey === 'string' &&
        existingConversation.agentKey !== '') ||
      existingConversation.projectId != null;
    turnRun = {
      ...turnRun,
      // The question is asked now, so what it picks is judged by what its asker can open now.
      sourcesGiven: await givenWithPicks(
        appConfig,
        viewerOf(userId, orgId),
        askedQuestion.appliedFilters,
        sourcesGivenBy(viewerOf(userId, orgId), regenHistory, regenGiven, {
          ownerId: String(existingConversation.userId),
          ...ofAgent,
          ...(agentChat && { agentChat }),
        }),
        {
          agentChat,
          sent: searchedScopeOf(req.body as Record<string, unknown>),
        },
      ),
    };
    // The question asked again repeats what a thread said, whether or not the answer it replaces says so.
    if (carriesThreadText(turnQuery ?? askedQuestion.content))
      turnRun = {
        ...turnRun,
        unnamedWords: true,
        ...(turnRun.sourcesGiven !== undefined && {
          sourcesGiven: withUnnamedWords(turnRun.sourcesGiven),
        }),
      };
    run = turnRun;

    // The title of a chat is its first question, so editing that question moves the title too,
    // unless the user already renamed the chat. Only the owner's edit does: where others may edit too,
    // as in a shared chat, one of them would otherwise rename it for everyone. A notice stored before the
    // question does not make it a later one.
    let editedTitle: string | undefined;
    if (
      editedQuery !== null &&
      regenHistory.every(isNotice) &&
      isOwnersTurn(turnRun, existingConversation)
    ) {
      const titleOf = await turns.titleRule({
        req,
        deps,
        question: shownQuestion,
      });
      // A chat titled before titles skipped a quoted excerpt has the question's first 100 characters. One shown as
      // untitled (`shownTitle`) never got its name from its owner.
      if (
        existingConversation.title === titleOf(shownQuestion.content) ||
        existingConversation.title === shownQuestion.content.slice(0, 100) ||
        shownTitle(existingConversation.title) !== existingConversation.title
      ) {
        editedTitle = titleOf(editedQuery);
      }
    }
    // The rows a card turn asked again leaves behind: its card, the card's answers, earlier replies.
    // They go with the new answer's save, so a failed one loses nothing.
    const replacedTurnIds =
      turnQuery !== null && cardEdit ? cardEdit.intermediateIds : [];
    const originalTitle = existingConversation.title;
    // The new words are whoever asks now's, with the picks this turn asks with.
    const asksNow: QuestionWriter = {
      userId: String(userId),
      appliedFilters: (asked ?? shownQuestion).appliedFilters,
      saidBy: String(userId),
    };
    const atomic = unitsAreAtomic(rsAvailable);
    const replacedCards = new Set(cardEdit?.toolRowIds.map(String));
    const retireReplaced = async (
      tx: Tx | null,
      which: (id: string) => boolean = () => true,
    ): Promise<void> => {
      const ids = replacedTurnIds.map(String).filter(which);
      if (!existingConversation || ids.length === 0) return;
      await retireMessagesById(
        ids,
        {
          sessionId: existingConversation._id,
          orgId: existingConversation.orgId,
        },
        tx,
        turnRun.requestedBy,
      );
    };
    const changeQuestion = async (
      tx: Tx | null,
      files = editedAttachments,
    ): Promise<void> => {
      if (!existingConversation) return;
      const { _id, orgId: chatOrgId } = existingConversation;
      if (editedQuery) {
        const edited = await updateUserQueryContent(
          shownQuestion._id,
          editedQuery,
          _id,
          chatOrgId,
          tx,
          files && { attachments: files, putBy: String(userId) },
          asksNow,
          { openCardReply: newWordsOpenCardReply },
        );
        if (!edited) {
          throw new InternalServerError('Failed to save the edited question');
        }
        if (editedTitle !== undefined) {
          existingConversation.title = editedTitle;
          editedTitles.set(existingConversation, editedTitle);
        }
      }
      if (atomic) await retireReplaced(tx, (id) => !replacedCards.has(id));
      // The answers the new reply is for replace the saved ones, so a reload shows the card as answered now.
      if (
        replacementAnswers &&
        !(await updateUserQueryContent(
          userQuery._id,
          replacementAnswers,
          _id,
          chatOrgId,
          tx,
          undefined,
          asksNow,
        ))
      ) {
        throw new InternalServerError('Failed to save the replacement answers');
      }
    };
    // A standalone MongoDB writes one row after the other, and any of them can be the last. The question names the files
    // of the old answer and of the new one while either may be stored, and the old rows go once the new answer is there.
    const storedFiles = shownQuestion.attachments ?? [];
    const filesOfBoth = editedAttachments && [
      ...storedFiles,
      ...editedAttachments.filter(
        (file) => !storedFiles.some((had) => had.recordId === file.recordId),
      ),
    ];
    /** The question's files only: its words stay as they are stored, whatever changed them since they were read. */
    const setQuestionFiles = async (
      tx: Tx | null,
      attachments: IChatAttachmentRef[],
      putBy: string | FilePutBy[],
    ): Promise<void> => {
      if (!existingConversation) return;
      const { _id, orgId: chatOrgId } = existingConversation;
      if (
        !(await updateUserQueryContent(
          shownQuestion._id,
          null,
          _id,
          chatOrgId,
          tx,
          { attachments, putBy },
        ))
      )
        throw new InternalServerError('Failed to save the edited question');
    };
    const answerRev = async (tx: Tx | null): Promise<unknown> => {
      const row = await getConversationRepository().findMessage(
        String(existingConversation?._id),
        String(existingConversation?.orgId),
        String(messageId),
        tx ?? undefined,
      );
      return row?.changeRev;
    };
    /** What the question's files and the answer were before the question was given the new answer's files as well. */
    let filesAdded: { putBy: FilePutBy[]; answerRev: unknown } | undefined;
    const addNewFiles = async (tx: Tx | null): Promise<void> => {
      if (!existingConversation || !filesOfBoth) return;
      if (filesOfBoth.length === storedFiles.length) return;
      const before = {
        putBy: await getConversationRepository().whoPutQuestionFiles(
          String(existingConversation.orgId),
          String(existingConversation._id),
          String(shownQuestion._id),
          tx ?? undefined,
        ),
        answerRev: await answerRev(tx),
      };
      // Set first: a write that is reported as failed may have been stored.
      filesAdded = before;
      await setQuestionFiles(tx, filesOfBoth, String(userId));
    };
    const changeQuestionAfterAnswer = async (tx: Tx | null): Promise<void> => {
      const rowsGo = replacedTurnIds.length > 0;
      // Another person's question changes what it was asked with too, so the rows judged by it go before it does.
      if (asked !== undefined) await retireReplaced(tx);
      await changeQuestion(tx, rowsGo ? filesOfBoth : editedAttachments);
      if (asked === undefined) await retireReplaced(tx);
      if (
        rowsGo &&
        editedAttachments &&
        filesOfBoth?.length !== editedAttachments.length
      )
        await setQuestionFiles(tx, editedAttachments, String(userId));
    };
    /**
     * What a turn asked again changes beside its answer: the edited question or the card's changed answers, and the rows
     * they replace. Written in the answer's own unit, both or neither where the store has transactions: every answer is
     * judged by the files and sources its question names, so none may stand beside a question that lacks what it used.
     */
    const rewriteTurn: TurnRewrite = {
      before: (tx) => (atomic ? changeQuestion(tx) : addNewFiles(tx)),
      // Where the unit is atomic, the rows go in the order a redaction of the chat takes them (`redactRecordText`): the
      // question and the answers by their place, then the cards. Otherwise each could wait for the other.
      after: (tx) =>
        atomic
          ? retireReplaced(tx, (id) => replacedCards.has(id))
          : changeQuestionAfterAnswer(tx),
    };
    /** After a failed save: the title in memory, and the question's own files unless the new answer is stored after all. */
    const undoRewrite = async (): Promise<void> => {
      if (!existingConversation) return;
      existingConversation.title = originalTitle;
      editedTitles.delete(existingConversation);
      const added = filesAdded;
      if (!added) return;
      filesAdded = undefined;
      try {
        await turnWrite(turnRun, session, async (tx) => {
          if ((await answerRev(tx)) === added.answerRev)
            await setQuestionFiles(tx, storedFiles, added.putBy);
        });
      } catch (err: unknown) {
        logger.error(
          "Failed to take an unsaved edit's files off its question",
          {
            requestId,
            error: err instanceof Error ? err.message : String(err),
          },
        );
      }
    };
    live.rewriteTurn = rewriteTurn;
    live.undoRewrite = undoRewrite;

    // For the assistant (non-agent-key) path, detect universal agent mode from chatMode
    // so the regenerate request is routed to the correct backend endpoint and carries tools.
    const { chatMode: parsedRegenChatMode, agentMode: regenIsAgentMode } =
      parseChatMode((req.body as { chatMode?: string }).chatMode);

    // A question stored as typed (`/review`) is asked as the route expanded it again (LC2FIX).
    const storedQuery = (question: {
      content: string;
      command?: IMessage['command'];
    }): string =>
      asked !== undefined && asked.query !== shownQuestion.content
        ? asked.query
        : ((keepsTypedOnly(question.command)
            ? regenerateQuery(res)
            : undefined) ?? question.content);

    // Prepare AI payload
    const aiPayload: Record<string, unknown> = {
      // An edit asks the edited question; a `/review` message keeps only what was typed: the route expanded it again (LC2FIX).
      query:
        editedQuery ??
        (turnQuery !== null ? storedQuery(shownQuestion) : undefined) ??
        replacementAnswers ??
        storedQuery(userQuery),
      previousConversations: previousConversations || [],
      historyLabel:
        turnRun.unnamedWords === true
          ? joinLabels([historyLabel(regenHistory), null])
          : historyLabel(regenHistory),
      ...(turnRun.sourcesGiven !== undefined && {
        sourcesGiven: sourcesGivenToRun(turnRun.sourcesGiven),
      }),
      filters: req.body.filters || {},
      // The files of the question being asked: the edit's, else those stored with it.
      attachments:
        editedAttachments ??
        (turnQuery !== null || asked !== undefined
          ? shownFiles
          : userQuery.attachments) ??
        [],
      // New fields for multi-model support
      modelKey: req.body.modelKey || null,
      modelName: req.body.modelName || null,
      modelFriendlyName: req.body.modelFriendlyName || null,
      reasoningEffort: req.body.reasoningEffort || null,
      chatMode: parsedRegenChatMode,
      conversationId: conversationId || null,
      // A new id per press, so the answer on screen is the newest id of the question.
      regenerationId: newObjectId(),
      timezone: req.body.timezone || null,
      currentTime: req.body.currentTime || null,
      runId:
        gate.lease?.runId ?? (req.body as { runId?: string }).runId ?? null,
      ...regenContext.aiPayload,
      ...(isAGUI(protocol) ? { protocol: AGUI_PROTOCOL } : {}),
    };
    assignTurnDatesToPayload(aiPayload, req.body as Record<string, unknown>);
    // A question asked again in its stored words (new files alone change none) keeps what was decided when it was
    // stored: the ids it picked and whether its text answered an open card. The clock now would call a reply to a
    // since-expired card a new request. New words are decided now, as a message sent now is, and stored so.
    if (replacementAnswers === undefined) {
      if (!newWords)
        assignCardAnswersToPayload(
          aiPayload,
          storedQuestion as unknown as Record<string, unknown>,
        );
      else if (newWordsOpenCardReply !== undefined)
        aiPayload.openCardReply = newWordsOpenCardReply;
    }
    if (regenGuest !== undefined || agentKey) {
      // As the turn it answers again (`buildAiChatRequest`), read off its stored question.
      const brought = broughtWithQuestion({
        appliedFilters: (asked ?? shownQuestion).appliedFilters as
          Record<string, unknown> | undefined,
        filters: aiPayload.filters,
        attachments: aiPayload.attachments,
      });
      if (brought.length > 0) aiPayload.askerSources = brought;
    }
    if (regenGuest === undefined && (agentKey || regenIsAgentMode)) {
      assignToolsToPayload(aiPayload, req.body.tools);
      assignAgentCapabilitiesToPayload(
        aiPayload,
        req.body as Record<string, unknown>,
      );
    }
    // With the lease the guard already proved the asker's own project access; without it the owner is the caller.
    const regenProject = gate.lease
      ? guardedProjectOf(req)
      : await loadProjectForSession(
          existingConversation.orgId.toString(),
          existingConversation.userId.toString(),
          existingConversation.projectId,
          ownerProjectOptions(req, deps, existingConversation._id),
        );
    applyProjectScope(
      aiPayload,
      regenProject,
      asksNoSources(
        (req.body as { noSources?: unknown }).noSources,
        existingConversation.projectId != null || regenProject !== undefined,
        // The body has no `appliedFilters`: the question says what it was asked with.
        (asked ?? shownQuestion).appliedFilters,
      ),
    );
    if (existingConversation.projectId) {
      void ProjectService.touchActivity(
        existingConversation.projectId.toString(),
      );
    }

    const regenEndpoint =
      regenGuest !== undefined
        ? `${appConfig.aiBackend}/api/v1/agent/${encodeURIComponent(regenGuest)}/chat/stream`
        : regenIsAgentMode
          ? `${appConfig.aiBackend}/api/v1/agent/agentIdPlaceholder/chat/stream`
          : config.buildAIEndpoint(appConfig, agentKey);

    const aiCommandOptions: AICommandOptions = {
      uri: regenEndpoint,
      method: HttpMethod.POST,
      headers: {
        // The agent the request goes to: a guest that answers, else the session's own (none in agent mode).
        ...(await resolvedProxyHeaders(req, {
          agentKey: regenGuest ?? (regenIsAgentMode ? null : agentKey),
          conversationId: conversationId,
        })),
        'Content-Type': 'application/json',
      },
      body: aiPayload,
    };

    // Variables to collect complete response data
    let askUserQuestionPayload: unknown = null;
    let buffer = '';
    /** True when the AI backend already sent a terminal error we forwarded and saved */
    let upstreamAiErrorEventForwarded = false;

    const stream = await aliveDuring(
      streamRun.open(() =>
        startAIStream(
          aiCommandOptions,
          'Regenerate Answers Stream',
          upstreamAbort.signal,
        ),
      ),
      existingConversation._id,
      reservation?.runId,
      gate.lease,
    );

    if (!stream) {
      if (upstreamAbort.isAborted()) return;
      // eslint-disable-next-line no-restricted-syntax -- our fault, not the caller's: answered as the 500 sentence
      throw new Error('Failed to get stream from AI service');
    }
    runStarted = true;
    upstreamAbort.bindStream(stream);
    keepRunAlive(
      stream,
      existingConversation._id,
      reservation?.runId,
      gate.lease,
    );
    const streamExtension = turns.streamFor(req, deps);
    live.answer = streamExtension.answer;
    // Others who read the chat see the new answer as it is written, as for any other turn.
    const liveAnswer = streamExtension.liveAnswer?.(
      turnRun,
      existingConversation,
    );
    if (liveAnswer) contentAccumulator.followNumberedCopies();
    const liveConversationId = existingConversation._id;
    const checked = new CheckedRelay(
      (text) => {
        res.write(text);
        (res as typeof res & { flush?: () => void }).flush?.();
      },
      liveSourcesFor(
        appConfig,
        viewerOf(userId, orgId, connectionLimitOf(req.user)),
        String(liveConversationId),
      ),
      () => {
        if (!finished) copies?.tell();
      },
    );
    const copies =
      liveAnswer &&
      new LiveCopies(
        liveAnswer,
        contentAccumulator,
        checked,
        liveConversationId,
      );
    relayed = checked;
    checked.given(turnRun.sourcesGiven);
    if (copies) gate = gateTellingLive(gate, copies);
    const watchdog = new RunWatchdog(
      streamExtension.runLimits(turnRun, existingConversation),
      (limit) => {
        logger.warn('Run reached its time limit; stopping the regeneration', {
          requestId,
          conversationId,
          limit,
        });
        void endByServer(TIMEOUT_FRAME, true);
      },
    );
    const untrack = trackRun((reason) => {
      if (reason === 'shutdown') return endByServer(SHUTDOWN_FRAME);
      // As the AI backend's own stop ends it: what streamed is saved as a stopped answer.
      upstreamAbort.abort();
      if (!finished && !upstreamAiErrorEventForwarded) {
        completeData ??= stoppedAnswer(contentAccumulator);
        streamRun.sawResult(completeData);
      }
      return finalizeRun();
    }, gate.lease?.runId);
    live.stopWatching = () => {
      watchdog.stop();
      checked.close();
    };
    live.ended = untrack;

    // Process SSE events, capture complete event, and forward non-complete events
    stream.on('data', (chunk: Buffer) => {
      streamRun.observe(chunk);
      watchdog.onChunk(chunk);
      if (finished) return;
      buffer = handleRegenerationStreamData(
        chunk,
        buffer,
        existingConversation,
        messageId || null,
        session,
        requestId || '',
        res,
        (data: IAIResponse) => {
          completeData = data;
          streamRun.sawResult(completeData);
        },
        protocol,
        contentAccumulator,
        (code: unknown) => {
          upstreamAiErrorEventForwarded = true;
          streamRun.sawRunError(code);
        },
        (payload: unknown) => {
          askUserQuestionPayload = payload;
        },
        turnRun,
        (write) => pendingWrites.push(write),
        streamExtension.answer,
        checked,
      );
      copies?.tell();
    });

    const writeAnswered = async (): Promise<void> => {
      let outcome: TurnOutcome = 'failed';
      let saved = false as boolean; // set in the transaction below
      let lastFrame = (): Promise<void> => Promise.resolve();
      try {
        await Promise.all(pendingWrites);
        // Save the AI response to the conversation, replacing the existing message
        // A failed save is handled once, by the catch below: one error frame, one saved reason.
        if (
          completeData &&
          existingConversation &&
          messageId &&
          completeData.status !== 'stopped' &&
          isClassifiedFailureAnswer(completeData) &&
          (await holdsAnswer(existingConversation, messageId, session))
        ) {
          // An error answer never replaces a real one: the run ends as failed, and the turn stays as it was.
          const { errorCode } = completeData;
          const code = errorCode || 'unknown_error';
          const reason = classifiedFailureReason(completeData);
          await replaceMessageWithError(
            existingConversation,
            messageId,
            reason,
            session,
            code,
            undefined,
            new Map([
              ['type', AGUIEventType.RUN_FINISHED],
              ['code', code],
            ]),
            turnRun,
          );
          lastFrame = () =>
            sendErrorFrame(reason, undefined, true, true, errorCode);
        } else if (completeData && existingConversation) {
          // A run that ended in an error answer, or in none, did not answer the edited question: it
          // stays as it was, with the rows of its card turn, and only the answer is replaced.
          const answered: IAIResponse = completeData;
          const answeredEdit =
            !isClassifiedFailureAnswer(answered) &&
            (Boolean(answered.answer?.trim()) ||
              Boolean(askUserQuestionPayload) ||
              answered.status === 'waiting_input');
          const { conversation: responseConversation, savedCitations } =
            await handleRegenerationSuccess(
              completeData,
              existingConversation,
              messageId || '',
              orgId || '',
              session,
              modelInfo,
              askUserQuestionPayload,
              staleAskToolCallIds,
              turnRun,
              frame,
              streamExtension.answer,
              () => {
                saved = true;
              },
              answeredEdit ? rewriteTurn : undefined,
            );
          outcome = outcomeForStatus(
            (responseConversation as { status?: string }).status,
          );
          const shownConversation = await conversationForViewer(
            appConfig,
            viewerOf(userId, orgId, connectionLimitOf(req.user)),
            responseConversation as { messages?: unknown },
            {
              known: accessMemo,
              freshIds: [messageId],
              identity: callerIdentityOf(req),
              session: readSessionOf(req),
            },
          );

          // Send final response event with the complete conversation data
          lastFrame = () => {
            sendSSECompleteEvent(
              res,
              shownConversation,
              savedCitations.length,
              requestId ?? '',
              startTime,
              protocol,
              searchDegradedMeta(completeData),
            );

            logger.debug(
              'Answer regenerated and conversation updated, sent custom complete event',
              {
                requestId,
                conversationId: existingConversation?._id,
                messageId,
                duration: Date.now() - startTime,
              },
            );
            return Promise.resolve();
          };
        } else if (!upstreamAiErrorEventForwarded) {
          // Mark as failed if no complete data received
          const errorMessage = CHAT_ERROR_MESSAGES.interrupted;
          if (
            existingConversation &&
            messageId !== undefined &&
            messageId !== ''
          ) {
            const kept = await replaceMessageWithError(
              existingConversation,
              messageId,
              errorMessage,
              session,
              'no_response',
              undefined,
              undefined,
              turnRun,
            );
            lastFrame = () =>
              sendErrorFrame(errorMessage, undefined, true, kept);
          } else {
            lastFrame = () => sendErrorFrame(errorMessage, undefined, false);
          }
        }
        streamRun.end({ kind: 'answered' });
      } catch (dbError: unknown) {
        if (saved) {
          // The answer is stored and only its frame failed: the turn stands, its question with it.
          logger.error('Failed to send the saved regenerated answer', {
            requestId,
            conversationId: existingConversation?._id,
            messageId,
            error: dbError instanceof Error ? dbError.message : String(dbError),
          });
          streamRun.end({ kind: 'answered' });
          outcome = outcomeForStatus(
            existingConversation?.status as string | undefined,
          );
          lastFrame = () =>
            sendErrorFrame(
              CHAT_ERROR_MESSAGES.savedNotShown,
              undefined,
              true,
              false,
              ANSWER_SAVED,
            );
        } else if (dbError instanceof LeaseLostError) {
          streamRun.end(stoppedEnding());
          outcome = 'stopped';
          lastFrame = () => {
            res.write(STOPPED_FRAME);
            return Promise.resolve();
          };
        } else {
          streamRun.end({ kind: 'failed', error: dbError });
          const dbMessage =
            dbError instanceof Error ? dbError.message : String(dbError);
          await undoRewrite();

          const errorMessage =
            causeCode(dbError) === 'ECONNREFUSED'
              ? CHAT_ERROR_MESSAGES.unavailable
              : CHAT_ERROR_MESSAGES.saveFailed;
          let recorded = false;
          let kept = false;

          // Try to replace message with error if we have the message id
          if (
            existingConversation &&
            messageId !== undefined &&
            messageId !== ''
          ) {
            try {
              kept = await replaceMessageWithError(
                existingConversation,
                messageId,
                errorMessage,
                session,
                'save_error',
                dbError instanceof Error ? dbError.stack : undefined,
                undefined,
                turnRun,
              );
              recorded = true;
            } catch (replaceError: unknown) {
              if (replaceError instanceof LeaseLostError) {
                outcome = 'stopped';
              } else {
                logger.error(
                  'Failed to replace message with error in dbError catch',
                  {
                    requestId,
                    error:
                      replaceError instanceof Error
                        ? replaceError.message
                        : String(replaceError),
                  },
                );
              }
            }
          }
          lastFrame =
            outcome === 'stopped'
              ? () => {
                  res.write(STOPPED_FRAME);
                  return Promise.resolve();
                }
              : () => sendErrorFrame(errorMessage, dbMessage, recorded, kept);
        }
      }

      // Release before the last frame: a browser that sends again on seeing it must not meet our lease.
      await gate.settle(outcome);
      await relayed?.written();
      await lastFrame();
      endResponse();
    };
    const finalizeRun = async (): Promise<void> => {
      if (!claim()) return;
      // However it goes, the run ends here: a shutdown waiting on it is not held to its stop time.
      await writeAnswered().finally(() => live.ended?.());
    };
    live.finalizeAnswered = () => {
      if (!completeData && !upstreamAiErrorEventForwarded) return false;
      runGuarded(finalizeRun);
      return true;
    };
    stream.on('end', () => {
      runGuarded(finalizeRun);
    });

    stream.on('error', async (error: Error) => {
      if (upstreamAbort.isAborted()) return;
      if (!claim()) return;
      streamRun.end({ kind: 'failed', error, fromStream: true });
      try {
        await Promise.all(pendingWrites);
        await relayed?.written();
        await handleRegenerationError(
          res,
          error,
          existingConversation,
          messageId || null,
          conversationId || '',
          session,
          requestId || '',
          'stream_error',
          protocol,
          turnRun,
          () => gate.settle('failed'),
          frame,
          {
            appConfig,
            userId,
            orgId,
            identity: callerIdentityOf(req),
            session: readSessionOf(req),
          },
        );
      } catch (dbError: unknown) {
        if (dbError instanceof LeaseLostError) {
          await gate.settle('stopped');
          res.write(STOPPED_FRAME);
        } else {
          logger.error('Failed to replace message with error', {
            requestId,
            conversationId: existingConversation?._id,
            error: dbError instanceof Error ? dbError.message : String(dbError),
          });
          await gate.settle('failed');
          await sendSSEErrorEvent(
            res,
            userFacingChatError(error),
            error.message,
            undefined,
            protocol,
          );
        }
      }
      await gate.settle('failed');
      endResponse();
    });
  } catch (error: unknown) {
    const failure = error instanceof Error ? error : new Error(String(error));
    streamRun.end({ kind: 'failed', error });
    if (!claim()) return;

    if (!res.headersSent) {
      res.writeHead(500, {
        'Content-Type': 'text/event-stream; charset=utf-8',
      });
    }

    // A run that never started (refused by the AI service, or the AI service out of reach) wrote nothing, so it
    // replaces nothing: the stored answer stands for everyone, and only the asker hears why. A lost lease ends as before.
    const neverRan = !runStarted && outcomeForError(error) === 'failed';
    const answerToReplace = neverRan ? null : existingConversation;
    // Nothing was replaced, so the session goes back to idle rather than failed.
    const outcome: TurnOutcome = answerToReplace
      ? outcomeForError(error)
      : 'unstarted';
    try {
      await relayed?.written();
      await handleRegenerationError(
        res,
        error,
        answerToReplace,
        messageId || null,
        conversationId || '',
        session,
        requestId || '',
        'regeneration_error',
        protocol,
        run,
        () => gate.settle(outcome),
        frame,
        {
          appConfig,
          userId,
          orgId,
          identity: callerIdentityOf(req),
          session: readSessionOf(req),
        },
      );
    } catch (dbError: unknown) {
      if (dbError instanceof LeaseLostError) {
        await gate.settle('stopped');
        res.write(STOPPED_FRAME);
      } else {
        logger.error('Failed to mark conversation as failed in catch block', {
          requestId,
          conversationId,
          error: dbError instanceof Error ? dbError.message : String(dbError),
        });
        await gate.settle(outcome);
        await sendSSEErrorEvent(
          res,
          userFacingChatError(error),
          failure.message,
          undefined,
          protocol,
        );
      }
    }
    await gate.settle(outcome);
    endResponse();
  }
}

export const regenerateAnswers = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
) =>
  catchAsync<AuthenticatedUserRequest>(async (req, res) => {
    if (await refuseIfDraining(res)) return;
    await regenerateAnswersInternal(appConfig, deps, req, res, {
      isAgentSession: false,
      lookup: (request) => ({
        scope: CHAT_SCOPE,
        editionFilter: editionKindOf(request),
      }),
      buildAIEndpoint: (appConfig) =>
        `${appConfig.aiBackend}/api/v1/chat/stream`,
    });
  });

/**
 * Cooperatively stop an in-flight `/conversations/:conversationId/stream` or
 * `/messages/stream` run. Same owner filter as `addMessageStream` (initiator
 * only, no `sharedWith` — a shared viewer never gets to stop someone else's
 * generation) so a caller can't probe/cancel a run on a conversation they
 * don't own; Python's `/chat/cancel` (`RunOwner` check against the registry
 * entry) is the second, independent check on the `runId` itself.
 *
 * `{ cancelled: false }` (not a 4xx) is the normal response for a `runId`
 * that already finished or was never registered — the UI only cares whether
 * the stream is now stopped, not why.
 */
export const cancelConversationStream =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const { conversationId } = req.params;
    const { runId } = req.body;
    const orgId = req.user?.orgId;
    try {
      const conversation = await convRepo().findLive(
        CHAT_SCOPE,
        String(conversationGrantOf(req).session._id),
        String(orgId),
        undefined,
        { editionFilter: editionKindOf(req) },
      );
      if (!conversation) {
        throw new NotFoundError('Conversation not found or unauthorized');
      }
      // conversationId is forwarded (not just runId) so Python can reject a
      // runId registered under a different conversation of the same user.
      const aiResponse = await conversationExtensions().turns.cancelRun({
        req,
        appConfig,
        conversationId: conversationId as string,
        runId: runId as string,
      });
      if (aiResponse === null) {
        res.status(HTTP_STATUS.OK).json({ cancelled: false });
        return;
      }
      if (!aiResponse) {
        throw new InternalServerError('Failed to get response from AI service');
      }
      if (aiResponse.statusCode !== 200) {
        throw handleBackendError(aiResponse, 'Cancel Conversation Stream');
      }
      res.status(HTTP_STATUS.OK).json(aiResponse.data);
    } catch (error: any) {
      const backendError = handleBackendError(
        error,
        'Cancel Conversation Stream',
      );
      logger[logLevelFor(backendError)](
        'Error cancelling conversation stream',
        {
          requestId,
          conversationId,
          runId,
          error: error.message,
        },
      );
      next(backendError);
    }
  };

export const updateTitle = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const startTime = Date.now();
  try {
    const { conversationId } = req.params;
    const userId = req.user?.userId;
    const orgId = req.user?.orgId;

    logger.debug('Attempting to update conversation title', {
      requestId,
      message: 'Attempting to update conversation title',
      conversationId: req.params.conversationId,
      userId,
      title: req.body.title,
      timestamp: new Date().toISOString(),
    });

    // Readers learn of a change by `rev`, a rename too.
    const conversation = await convRepo().renameSession(
      CHAT_SCOPE,
      String(conversationGrantOf(req).session._id),
      String(orgId),
      req.body.title,
    );
    if (!conversation) {
      throw new NotFoundError('Conversation not found');
    }
    await conversationExtensions().events.conversationRenamed(req);

    const response = {
      conversation: {
        ...conversationExtensions().views.viewRunFailures(
          withoutErrorStacks(conversation),
          userId,
        ),
        title: conversation.title,
      },
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    };

    logger.debug('Conversation title updated successfully', {
      requestId,
      message: 'Conversation title updated successfully',
      conversationId,
      duration: Date.now() - startTime,
    });

    res.status(HTTP_STATUS.OK).json(response);
  } catch (error: any) {
    next(error);
  }
};

interface ForkConversationBody {
  id: string;
  title: string | undefined;
  projectId: string | undefined;
  forkedFrom: { conversationId: string; messageId: string };
  messageCount: number;
  meta: { requestId: string | undefined; timestamp: string; duration: number };
}

const forkConversationResponse = (
  { conversation, messageCount }: ForkChatSessionResult,
  conversationId: string,
  messageId: string,
  requestId: string | undefined,
  startTime: number,
): ForkConversationBody => ({
  id: String(conversation._id),
  title: conversation.title,
  projectId: conversation.projectId
    ? String(conversation.projectId)
    : undefined,
  forkedFrom: { conversationId, messageId },
  messageCount,
  meta: {
    requestId,
    timestamp: new Date().toISOString(),
    duration: Date.now() - startTime,
  },
});

interface ForkTarget {
  /** Names the kind of chat in the error log. */
  label: string;
  fields: Omit<ForkSessionFields, 'projectId'>;
  findSource: (
    orgId: string,
    userId: string,
    conversationId: string,
  ) => Promise<TurnSession | null>;
  copyArtifacts: ArtifactCopier;
  /** Removes the artifacts copied under a fork that could not be created. */
  discardArtifacts: (forkId: string) => Promise<void>;
  runJournal: ConversationTurnDeps['runJournal'];
}

const FORK_ARTIFACT_COPY_BATCH = 50;
// Copying re-uploads every version's bytes, so allow far longer than a lookup.
const FORK_ARTIFACT_COPY_TIMEOUT_MS = 180_000;

/**
 * Asks the connectors service to copy artifacts as the caller. One attempt
 * only (`retries` counts attempts): a repeat after a timeout would leave a
 * second, unused copy.
 */
export const forkArtifactCopier =
  (appConfig: AppConfig, req: AuthenticatedUserRequest): ArtifactCopier =>
  async (conversationId, refs) => {
    const outcome: ArtifactCopyOutcome = { copies: [], failed: [] };
    for (let i = 0; i < refs.length; i += FORK_ARTIFACT_COPY_BATCH) {
      const response = await executeConnectorCommand<ArtifactCopyOutcome>(
        `${appConfig.connectorBackend}/api/v1/artifacts/copy`,
        HttpMethod.POST,
        req.headers as Record<string, string>,
        {
          conversationId,
          artifacts: refs.slice(i, i + FORK_ARTIFACT_COPY_BATCH),
        },
        { retries: 1, timeoutMs: FORK_ARTIFACT_COPY_TIMEOUT_MS },
      );
      if (
        response.statusCode < 200 ||
        response.statusCode >= 300 ||
        !response.data
      ) {
        throw handleBackendError(response, 'copy artifacts for fork');
      }
      outcome.copies.push(...response.data.copies);
      outcome.failed.push(...response.data.failed);
    }
    return outcome;
  };

/**
 * The chat the fork guard authorised, reloaded: still the caller's org and not deleted; `liveOnly` also refuses an
 * archived one (a plain chat is never forked from the archive). The guard checked its kind.
 */
const forkSourceOf = async (
  req: AuthenticatedUserRequest,
  // The auth layer's id may come in either form, hence `String` below.
  orgId: { toString(): string },
  opts: { liveOnly: boolean },
): Promise<TurnSession | null> => {
  const row = await convRepo().findById(
    String(conversationGrantOf(req).session._id),
  );
  return row &&
    row.orgId === String(orgId) &&
    row.isDeleted !== true &&
    !(opts.liveOnly && row.isArchived === true)
    ? asTurnSession(row)
    : null;
};

const runFork = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
  target: ForkTarget,
): Promise<void> => {
  const requestId = req.context?.requestId;
  const startTime = Date.now();
  const conversationId = req.params.conversationId ?? '';
  const messageId = req.params.messageId ?? '';
  // Allocated up front: the artifacts are copied under this id before the chat
  // exists, and a retried transaction must reuse them, not copy again.
  const forkId = newObjectId();
  const copy = { started: false };
  try {
    const userId = req.user?.userId as string | undefined;
    const orgId = req.user?.orgId as string | undefined;
    if (!conversationId || !messageId) {
      throw new BadRequestError('conversationId and messageId are required');
    }
    if (!userId || !orgId) {
      throw new BadRequestError('User ID and Organization ID are required');
    }

    const source = await target.findSource(orgId, userId, conversationId);
    if (!source) {
      throw new NotFoundError('Conversation not found');
    }

    const fields: ForkSessionFields = {
      ...target.fields,
      // The route names the kind: an agent chat's fork stays out of every project.
      projectId: await resolveForkProjectId(
        { projectId: source.projectId, sessionType: target.fields.sessionType },
        orgId,
        userId,
      ),
    };
    // A room's notes are its people's conversation with each other, not the chat being forked; and no row the forker is
    // given none of is in it, the fork point included.
    const rowFilter: Record<string, unknown> =
      conversationContextOf(req).extended === true
        ? {
            messageType: { $ne: 'note' },
            ...(await conversationExtensions().details.rowFilter?.(
              req,
              String(source._id),
            )),
          }
        : {};
    // Outside the transaction: this call can take minutes, longer than MongoDB
    // lets a transaction live.
    const artifacts = await copyArtifactsForFork(
      source,
      messageId,
      forkId,
      (id, refs) => {
        copy.started = true;
        return target.copyArtifacts(id, refs);
      },
      rowFilter,
    );
    const result: ForkChatSessionResult = await inShortTransaction((tx) =>
      copySessionUpToMessage(
        source,
        messageId,
        userId,
        orgId,
        fields,
        tx,
        artifacts,
        rowFilter,
        callerIdentityOf(req),
        target.runJournal?.(),
      ),
    );
    // After the commit: a redaction that cleared the source after the copy read it. A fork whose repair failed is
    // removed (its artifacts with it, below), never kept with what the copy read.
    try {
      await redactMarkedCitationRows(String(result.conversation._id), orgId);
    } catch (error) {
      await convRepo().discardSession(String(result.conversation._id), orgId);
      throw error;
    }
    const fork = {
      orgId,
      userId,
      sourceId: conversationId,
      messageId,
      forkId,
      messages: result.messageCount,
      artifacts: artifacts.copies.size,
    };
    // Not awaited: telling an extension of the fork must never hold up or fail it.
    void Promise.resolve()
      .then(() => conversationExtensions().events.conversationForked(req, fork))
      .catch((error: unknown) => {
        logger.error('Failed to report a fork', {
          requestId,
          forkId: fork.forkId,
          error: error instanceof Error ? error.message : String(error),
        });
      });

    res
      .status(HTTP_STATUS.CREATED)
      .json(
        forkConversationResponse(
          result,
          conversationId,
          messageId,
          requestId,
          startTime,
        ),
      );
  } catch (error) {
    if (copy.started) {
      // The artifacts live outside MongoDB, so no rollback reaches them.
      try {
        await target.discardArtifacts(forkId);
      } catch (cleanupError) {
        logger.warn('Could not remove the artifacts of a failed fork', {
          requestId,
          forkId,
          error:
            cleanupError instanceof Error
              ? cleanupError.message
              : String(cleanupError),
        });
      }
    }
    next(error);
  }
};

/**
 * Copy a conversation into a new private chat owned by the caller, including
 * every message up to and including `messageId`. The original is unchanged.
 *
 * Who may fork is the route's `fork` guard: the owner only without collaborative
 * chats, since a recipient's access to the original's attachments and artifacts is
 * revoked on unshare. A room's private and agent threads are chats of their own, so
 * a fork of the room never copies them.
 */
export const forkConversation =
  (appConfig: AppConfig, runJournal?: ConversationTurnDeps['runJournal']) =>
  (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> =>
    runFork(req, res, next, {
      label: 'conversation',
      fields: { sessionType: 'chat' },
      runJournal,
      copyArtifacts: forkArtifactCopier(appConfig, req),
      discardArtifacts: (forkId) =>
        deleteConversationArtifacts(appConfig, forkId, req),
      // An archived chat is out of the owner's list and cannot be forked (404).
      findSource: (orgId) => forkSourceOf(req, orgId, { liveOnly: true }),
    });

/** Guarded as `forkConversation` is. */
export const forkAgentConversation =
  (appConfig: AppConfig, runJournal?: ConversationTurnDeps['runJournal']) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const agentKey = req.params.agentKey ?? '';
    if (!agentKey) {
      next(new BadRequestError('agentKey is required'));
      return;
    }
    await runFork(req, res, next, {
      label: 'agent conversation',
      fields: { sessionType: 'agent', agentKey },
      runJournal,
      copyArtifacts: forkArtifactCopier(appConfig, req),
      discardArtifacts: (forkId) =>
        deleteConversationArtifacts(appConfig, forkId, req),
      findSource: (orgId) => forkSourceOf(req, orgId, { liveOnly: false }),
    });
  };

/** G-15: where a rating finds its run and agent version, and the rated-answer sink is told of it. */
export type FeedbackRuns = Pick<RunFeedbackService, 'link' | 'record'>;

/** A feedback request body as its validator passed it. */
type FeedbackBody = Record<string, unknown> & {
  metrics?: { userInteractionTime?: unknown; feedbackSessionId?: unknown };
};

/** The question the rated answer answered: the conversation's last question before it. */
async function questionBefore(
  message: { sessionId: string; orgId: string; seq: number },
  tx?: Tx,
): Promise<string> {
  const PAGE = 50;
  for (let skip = 0; ; skip += PAGE) {
    const rows = await convRepo().listMessages(
      message.sessionId,
      { orgId: message.orgId, skip, limit: PAGE, order: 'desc' },
      tx,
    );
    const question = rows.find(
      (row) =>
        row.dto.seq < message.seq && row.dto.messageType === 'user_query',
    );
    if (question !== undefined) return question.dto.content;
    if (rows.length < PAGE) return '';
  }
}

/** The durable run that wrote a message (UX5); the repository's row carries it untyped. */
const runIdOfMessage = (message: object): string | undefined => {
  const runId: unknown = (message as { runId?: unknown }).runId;
  return typeof runId === 'string' && runId !== '' ? runId : undefined;
};

async function performFeedbackUpdate(params: {
  /** The conversation the guard authorised, and the kind its route serves (the guard's own kind condition when it set one). */
  sessionId: string;
  scope: SessionScope;
  editionFilter?: EditionSessionFilter;
  orgId: string;
  conversationId: string;
  messageId: string;
  // `req.user.userId` as it came: not always a string, so the sink's copy is converted.
  userId: unknown;
  body: FeedbackBody;
  userAgent: string | undefined;
  tx?: Tx;
  /** Whether the caller sees the row; when not it is answered as missing, before anything tells what kind it is. */
  shown: (message: object) => Promise<boolean>;
  runs?: FeedbackRuns | undefined;
}): Promise<{ updatedConversation: any; feedbackEntry: any }> {
  const { messageId, userId, body, userAgent, tx, shown, runs } = params;

  // Reloaded by the id the guard authorised: still the caller's org, still live, still the route's kind.
  const conversation = await convRepo().findLive(
    params.scope,
    params.sessionId,
    params.orgId,
    tx,
    { editionFilter: params.editionFilter },
  );
  if (!conversation) {
    throw new NotFoundError('Conversation not found');
  }

  const message = await convRepo().findMessage(
    conversation._id,
    conversation.orgId,
    messageId,
    tx,
  );
  if (!message || !(await shown(message))) {
    throw new NotFoundError('Message not found');
  }

  if (message.messageType !== 'bot_response') {
    throw new BadRequestError('Feedback is only allowed for bot responses');
  }

  const orgId = conversation.orgId;
  const sessionId = conversation._id;
  const link =
    runs !== undefined
      ? await runs.link(orgId, sessionId, runIdOfMessage(message))
      : null;
  // Before the rating is stored, so a retried request tells the sink again.
  if (runs !== undefined) {
    await runs.record({
      orgId,
      userId: String(userId),
      sessionId,
      messageId,
      link,
      body: { ...body },
      question: () =>
        questionBefore({ sessionId, orgId, seq: message.seq }, tx),
      answer: message.content,
    });
  }

  const feedbackEntry = {
    ...body,
    ...(link !== null
      ? {
          runId: link.runId,
          ...(link.agentKey !== null ? { agentKey: link.agentKey } : {}),
          ...(link.agentVersion !== null
            ? { agentVersion: link.agentVersion }
            : {}),
        }
      : {}),
    feedbackProvider: userId,
    timestamp: Date.now(),
    metrics: {
      timeToFeedback: Date.now() - Number(message.createdAt),
      userInteractionTime: body.metrics?.userInteractionTime,
      feedbackSessionId: body.metrics?.feedbackSessionId,
      userAgent,
    },
  };

  const updatedMessage = await appendMessageFeedback(
    messageId,
    conversation.orgId,
    feedbackEntry,
    tx,
  );
  if (!updatedMessage) {
    throw new InternalServerError('Failed to update feedback');
  }

  // A reader rating another person's answer is told nothing of the asker's run: the stored entry keeps it.
  const asker = rowOwnerOf(conversation.initiator)(message);
  if (asker !== String(userId)) {
    const {
      runId: _runId,
      agentKey: _agentKey,
      agentVersion: _agentVersion,
      ...forReader
    } = feedbackEntry as typeof feedbackEntry & {
      runId?: unknown;
      agentKey?: unknown;
      agentVersion?: unknown;
    };
    return { updatedConversation: conversation, feedbackEntry: forReader };
  }
  return { updatedConversation: conversation, feedbackEntry };
}

export const updateFeedbackWith =
  (runs?: FeedbackRuns) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    try {
      const { conversationId, messageId } = req.params;
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;

      logger.debug('Attempting to update conversation feedback', {
        requestId,
        message: 'Attempting to update conversation feedback',
        conversationId: req.params.conversationId,
        userId,
        feedback: req.body.feedback,
        timestamp: new Date().toISOString(),
      });

      const feedbackArgs = {
        sessionId: String(conversationGrantOf(req).session._id),
        scope: CHAT_SCOPE,
        editionFilter: editionKindOf(req),
        orgId: String(orgId),
        conversationId: conversationId!,
        messageId: messageId!,
        userId,
        body: req.body as FeedbackBody,
        userAgent: req.headers['user-agent'],
        runs,
        shown: (message: object) =>
          conversationExtensions().views.rowShownTo(req, message),
      };
      const { updatedConversation, feedbackEntry } = await inShortTransaction(
        (tx) => performFeedbackUpdate({ ...feedbackArgs, tx }),
      );

      logger.debug('Feedback updated successfully', {
        requestId,
        conversationId,
        messageId,
        duration: Date.now() - startTime,
      });

      const response = {
        conversationId: updatedConversation._id,
        messageId,
        feedback: feedbackEntry,
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      };

      res.status(200).json(response);
    } catch (error: any) {
      logger[logLevelFor(error)]('Error updating conversation feedback', {
        requestId,
        message: 'Error updating conversation feedback',
        error: error.message,
        stack: error.stack,
        duration: Date.now() - startTime,
      });
      next(error);
    }
  };

export const updateFeedback = updateFeedbackWith();

/**
 * Archives or unarchives the conversation the guard authorised, in one unit of work: the access policy's own change
 * (an archive for one member) when it decides one, else the conversation-wide flag.
 */
async function archiveGranted(
  req: AuthenticatedUserRequest,
  scope: SessionScope,
  action: 'archive' | 'unarchive',
  words: { missing: string; unchanged: string },
): Promise<ChatSessionDto> {
  const orgId = String(req.user?.orgId);
  const userId = String(req.user?.userId);
  const grantedId = String(conversationGrantOf(req).session._id);
  const archives = conversationExtensions().archives;
  const ctx = conversationContextOf(req);
  return inShortTransaction(async (tx) => {
    const conversation = await convRepo().findLive(
      scope,
      grantedId,
      orgId,
      tx,
      {
        ...(archives.projection !== undefined && {
          editionFields: archives.projection,
        }),
      },
    );
    if (!conversation) {
      throw new NotFoundError(words.missing);
    }
    const state = archives.decide(
      ctx,
      asTurnSession(conversation),
      userId,
      action,
    );
    if (state.archived === (action === 'archive')) {
      throw new ConflictError(words.unchanged);
    }
    const updated = state.update
      ? await convRepo().applyEditionUpdate(
          scope,
          grantedId,
          orgId,
          state.update,
          tx,
        )
      : await convRepo().setArchived(
          scope,
          grantedId,
          orgId,
          action === 'archive' ? { by: userId } : null,
          tx,
        );
    if (!updated) {
      // The conversation-wide write is made only from the other state: a concurrent request got there first.
      if (!state.update) throw new BadRequestError(words.unchanged);
      throw new InternalServerError(
        action === 'archive'
          ? 'Failed to archive conversation'
          : 'Failed to unarchive conversation',
      );
    }
    return updated;
  });
}

export const archiveConversation = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const startTime = Date.now();
  try {
    const { conversationId } = req.params;
    const userId = req.user?.userId;
    const orgId = req.user?.orgId;

    logger.debug('Attempting to archive conversation', {
      requestId,
      message: 'Attempting to archive conversation',
      conversationId: req.params.conversationId,
      userId,
      timestamp: new Date().toISOString(),
    });

    const updatedConversation = await archiveGranted(
      req,
      CHAT_SCOPE,
      'archive',
      {
        missing: 'Conversation not found or no archive permission',
        unchanged: 'Conversation already archived',
      },
    );
    // A chat archived for one member only (`archivedFor`) keeps its branches.
    if (updatedConversation?.isArchived === true) {
      await discardCompareBranches(orgId, conversationId);
    }

    tellSharedUsersOfArchive(req, updatedConversation, 'archive');

    // Prepare response
    const response = {
      id: updatedConversation?._id,
      status: 'archived',
      archivedBy: userId,
      archivedAt: updatedConversation?.updatedAt,
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    };

    logger.debug('Conversation archived successfully', {
      requestId,
      conversationId,
      duration: Date.now() - startTime,
    });

    res.status(HTTP_STATUS.OK).json(response);
  } catch (error: any) {
    next(error);
  }
};

export const unarchiveConversation = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const startTime = Date.now();
  try {
    const { conversationId } = req.params;
    const userId = req.user?.userId;

    logger.debug('Attempting to unarchive conversation', {
      requestId,
      message: 'Attempting to unarchive conversation',
      conversationId: req.params.conversationId,
      userId,
      timestamp: new Date().toISOString(),
    });

    const updatedConversation = await archiveGranted(
      req,
      CHAT_SCOPE,
      'unarchive',
      {
        missing: 'Conversation not found or no unarchive permission',
        unchanged: 'Conversation is not archived',
      },
    );

    tellSharedUsersOfArchive(req, updatedConversation, 'unarchive');

    // Prepare response
    const response = {
      id: updatedConversation?._id,
      status: 'unarchived',
      unarchivedBy: userId,
      unarchivedAt: updatedConversation?.updatedAt,
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    };

    logger.debug('Conversation un-archived successfully', {
      requestId,
      conversationId,
      duration: Date.now() - startTime,
    });

    res.status(HTTP_STATUS.OK).json(response);
  } catch (error: any) {
    next(error);
  }
};

/**
 * Pin is the caller's own ordering of their chat list: the creator's pin is the
 * chat's `isPinned`, and anyone else's is the extension's (`pins.setOwn`), so a
 * pin never re-sorts someone else's list. Re-pinning a pinned chat (or
 * unpinning an unpinned one) succeeds without change, so a double click or a
 * retry after a dropped response is safe.
 */
const setConversationPinned =
  (
    pinned: boolean,
  ): ((
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ) => Promise<void>) =>
  async (req, res, next) => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    try {
      const userId = req.user?.userId as string | undefined;
      const orgId = req.user?.orgId as string | undefined;
      if (!userId || !orgId) {
        throw new BadRequestError('User ID and Organization ID are required');
      }

      // The guard proves the caller can see the chat; this pin is its creator's.
      const grant = conversationGrantOf(req);
      assertNotTemporary(grant.session);
      const updated = await convRepo().setPinned(
        String(grant.session._id),
        { orgId, userId },
        pinned,
      );

      if (
        !updated &&
        !(await conversationExtensions().pins.setOwn(
          conversationContextOf(req),
          grant,
          pinned,
        ))
      ) {
        // A reader the guard let in is refused as every denial of a chat is.
        throw new ConversationNotFoundError();
      }

      res.status(HTTP_STATUS.OK).json({
        id: updated?._id ?? grant.session._id,
        isPinned: pinned,
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      });
    } catch (error: unknown) {
      next(error);
    }
  };

export const pinConversation = setConversationPinned(true);
export const unpinConversation = setConversationPinned(false);

export const listAllArchivesConversation =
  (appConfig: AppConfig) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    try {
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;
      if (!userId || !orgId) {
        throw new BadRequestError('User ID and Organization ID are required');
      }
      const { conversationId } = req.query;

      logger.debug('Fetching all archived conversations', {
        requestId,
        userId,
      });

      const { skip, limit, page } = getPaginationParams(req);
      const ctx = conversationContextOf(req);
      const editionState = listViews().archivedStateFilter(ctx);
      const { part, queryConstraints } = await buildListQuery(req, {
        orgId,
        part: {
          scope: listScopeOf(req),
          archived: 'only',
          ...(editionState !== undefined && { editionState }),
          // A Compare models branch is opened by its id, never listed.
          ...(typeof conversationId === 'string' && { id: conversationId }),
        },
      });
      const sortOptions = buildSortOptions(req);

      const { rows: conversations, total: totalCount } =
        await convRepo().listConversations({
          ...part,
          orgId,
          userId,
          sort: sortOptions as Record<string, 1 | -1>,
          skip,
          limit,
          countCap: 0,
          editionSelect: archiveSelect(ctx),
        });

      // Every message of the page in one read, grouped by session: never a per-row query.
      const pageIds = conversations.map((c) => c._id);
      const bySession = await convRepo().listMessagesOfSessions(pageIds, {
        orgId: String(orgId),
      });
      const storedMessages = pageIds.flatMap((id) =>
        (bySession.get(id) ?? []).map((row) => row.dto),
      );
      const ownerBySession = new Map(
        conversations.map((c) => [c._id, c.initiator]),
      );
      const chatOwnerBySession = new Map(
        conversations.map((c) => [c._id, c.userId]),
      );
      // Who each chat is shared with and since when: a member added "from now on" reads its rows from then (the join cut).
      const sharedWithBySession = new Map(
        conversations.map((c) => [
          c._id,
          (c as { sharedWith?: unknown }).sharedWith,
        ]),
      );
      // Each archived chat's rows as its detail shows them to the caller, sources included; none they are given none of.
      const allMessages = await conversationExtensions().views.viewSources(
        withoutAbsent(
          await redactForViewer(
            req,
            appConfig,
            storedMessages,
            (m) => rowOwnerOf(ownerBySession.get(m.sessionId))(m),
            new Map(
              conversations.map((c) => [
                c._id,
                {
                  userId: c.userId,
                  initiator: c.initiator,
                  agentKey: c.agentKey,
                },
              ]),
            ),
            (sid) => sharedWithBySession.get(sid),
          ),
        ),
        viewerOf(userId, orgId),
        (m) => chatOwnerBySession.get(m.sessionId) ?? '',
        storedMessages,
      );
      const messagesBySession = new Map<string, any[]>();
      for (const message of viewWriters(allMessages, String(userId))) {
        const key = message.sessionId;
        const bucket = messagesBySession.get(key);
        if (bucket) {
          bucket.push(message);
        } else {
          messagesBySession.set(key, [message]);
        }
      }

      const views = await listViews().accessViews(ctx, conversations);

      // Process results with computed fields and restructured citations
      const processedConversations = conversations.map((conversation: any) => {
        const sessionMessages =
          messagesBySession.get(conversation._id.toString()) || [];
        const conversationWithMessages = attachMessages(
          conversation,
          sessionMessages,
          userId,
          { asStored: true },
        );
        // Redacted last: the computed fields read the caller's own access level from `sharedWith`.
        const conversationWithComputedFields = listViews().redactRecipients(
          ctx,
          addComputedFields(
            conversationWithMessages as IConversation,
            userId,
            views.get(String(conversation._id)),
          ),
        );

        return {
          ...conversationWithComputedFields,
          archivedAt: conversation.updatedAt,
          archivedBy: conversation.archivedBy,
        };
      });

      // Build response with metadata
      const response = {
        conversations: processedConversations,
        pagination: buildPaginationMetadata(totalCount, page, limit),
        filters: buildFiltersMetadata(queryConstraints, req.query),
        summary: {
          totalArchived: totalCount,
          oldestArchive: processedConversations[0]?.archivedAt,
          newestArchive:
            processedConversations[processedConversations.length - 1]
              ?.archivedAt,
        },
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      };

      logger.debug('Successfully fetched archived conversations', {
        requestId,
        count: conversations.length,
        totalCount,
        duration: Date.now() - startTime,
      });

      res.status(HTTP_STATUS.OK).json(response);
    } catch (error: any) {
      next(error);
    }
  };

/**
 * Search across all archived conversations — both assistant (Conversation)
 * and agent (AgentConversation) collections — and return a unified,
 * paginated result sorted by lastActivityAt desc.
 *
 * Query params: `search` (required), `page`, `limit`
 *
 * GET /api/v1/conversations/show/archives/search?search=foo&page=1&limit=20
 */
export const searchArchivedConversations =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    try {
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;

      if (!userId || !orgId) {
        throw new BadRequestError('User ID and Organization ID are required');
      }

      const deletedAgentKeys = await fetchDeletedAgentKeysForUser(
        appConfig,
        req,
      );

      // ── Search parameter (required) ────────────────────────────────
      const rawSearch = req.query.search;
      if (!rawSearch || typeof rawSearch !== 'string' || !rawSearch.trim()) {
        throw new BadRequestError('search query parameter is required');
      }
      const searchValue = rawSearch.trim();
      const escapedSearch = validateAndEscapeSearch(searchValue, {
        formatSpecifiers: true,
      });

      // ── Pagination ─────────────────────────────────────────────────
      const { skip, limit, page } = getPaginationParams(req);

      logger.debug('Searching archived conversations (assistant + agent)', {
        requestId,
        userId,
        search: searchValue,
        page,
        limit,
      });

      const ctx = conversationContextOf(req);
      const editionState = listViews().archivedStateFilter(ctx);
      const ownArchived = listViews().ownArchivedClause(ctx);
      const assistantPart: ConversationListPart = {
        scope: listScopeOf(req),
        archived: 'only',
        ...(editionState !== undefined && { editionState }),
      };
      // Agent chats stay owner-only here: this route has no agentKey, which the access filter needs.
      const agentPart: ConversationListPart = {
        scope: {
          access: {
            kind: 'agent',
            owned: true,
            shareRows: false,
            projectIds: [],
          },
        },
        archived: 'only',
        ...(editionState !== undefined && { editionState }),
        ...(ownArchived !== undefined && { editionClause: ownArchived }),
        ...(deletedAgentKeys !== null && {
          agentKeysExcluded: deletedAgentKeys,
        }),
      };

      // Message content lives with the messages; matching sessions are resolved within the accessible sessions only,
      // so the content cap cannot hide accessible results behind other users' matches.
      const contentMatchIds = await findSessionIdsMatchingContent(
        orgId,
        escapedSearch,
        {
          ownerId: String(userId),
          parts: [assistantPart, agentPart],
          identity: callerIdentityOf(req),
        },
      );
      const search = { escaped: escapedSearch, contentMatchIds };
      const {
        rows: aggregateResult,
        counts: [assistantCount = 0, agentCount = 0],
      } = await convRepo().listConversationUnion({
        orgId: String(orgId),
        userId: String(userId),
        parts: [
          { ...assistantPart, search },
          { ...agentPart, search },
        ],
        skip,
        limit,
        rowFields: conversationExtensions().archives.rowFields(ctx),
        editionFieldsShown: ctx.extended === true,
      });

      const totalCount = assistantCount + agentCount;

      // ── Tag and apply computed fields (bounded to `limit` docs) ──────
      const views = await listViews().accessViews(ctx, aggregateResult);
      const paginatedResults = aggregateResult.map((c: any) => ({
        ...listViews().redactRecipients(
          ctx,
          addComputedFields(
            c as IConversation,
            userId,
            views.get(String(c._id)),
          ),
        ),
        archivedAt: c.updatedAt,
        archivedBy: c.archivedBy,
        source: c.source as 'assistant' | 'agent',
        ...(c.source === 'agent' ? { agentKey: c.agentKey } : {}),
      }));

      const response = {
        conversations: paginatedResults,
        pagination: buildPaginationMetadata(totalCount, page, limit),
        summary: {
          totalMatches: totalCount,
          assistantMatches: assistantCount,
          agentMatches: agentCount,
          searchQuery: searchValue,
        },
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      };

      logger.debug('Successfully searched archived conversations', {
        requestId,
        totalMatches: totalCount,
        assistantMatches: assistantCount,
        agentMatches: agentCount,
        duration: Date.now() - startTime,
      });

      res.status(HTTP_STATUS.OK).json(response);
    } catch (error: any) {
      next(error);
    }
  };

/** Optional date bounds on `POST /search`, checked and applied by the AI service. */
const SEARCH_DATE_BOUNDS = [
  'createdAfter',
  'createdBefore',
  'modifiedAfter',
  'modifiedBefore',
] as const;

export const search =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const aiBackendUrl = appConfig.aiBackend;
    const orgId = req.user?.orgId;
    const userId = req.user?.userId;
    try {
      const { query, limit, rewriteQuery, timeline, codeVectorScope } =
        req.body;
      let filters: unknown = (req.body as Record<string, unknown>).filters;
      // Only the bounds the caller set, so a search without dates sends what it always did.
      const body = req.body as Record<string, unknown>;
      const dateBounds: Record<string, string> = {};
      for (const key of SEARCH_DATE_BOUNDS) {
        const value = body[key];
        if (typeof value === 'string') dateBounds[key] = value;
      }

      // The query is free text, like a chat question: "<id>" and "%s" are
      // allowed here as they are in chat. It is not rendered as HTML (see
      // findQuestionField in libs/middlewares/xss-sanitization.middleware.ts)
      // and never used as a format string.

      // A search run inside a project reaches only the project's sources, as a
      // chat in the project does: the same access check (and the same errors)
      // as starting a chat there, then the project's scope, which the request's
      // filters can only narrow. Without a projectId the search is unchanged.
      if (typeof body.projectId === 'string') {
        // A search is never an agent's chat, so the agent refusal never applies here.
        const { project } = await resolveProjectLink(
          { kind: 'assistant' },
          String(orgId),
          String(userId),
          { projectId: body.projectId },
          projectCallerFromRequest(req, appConfig),
        );
        // Only an empty id resolves to no project, and the validator refuses one; never search unscoped.
        if (!project) throw new BadRequestError('Invalid project ID format');
        filters = projectSearchFilters(
          filters,
          project,
          body.noSources === true,
        );
      }

      logger.debug('Attempting to search', {
        requestId,
        queryLength: typeof query === 'string' ? query.length : 0,
        limit,
        ...buildFilterLogMetadata(filters),
        timestamp: new Date().toISOString(),
      });

      const aiCommand = new AIServiceCommand({
        uri: `${aiBackendUrl}/api/v1/search`,
        method: HttpMethod.POST,
        headers: req.headers as Record<string, string>,
        body: {
          query,
          limit,
          filters,
          ...dateBounds,
          // Sent only when the caller set it, so other searches send what they always did.
          ...(typeof rewriteQuery === 'boolean' ? { rewriteQuery } : {}),
          ...(typeof timeline === 'string' ? { timeline } : {}),
          ...(typeof codeVectorScope === 'string' ? { codeVectorScope } : {}),
        },
      });

      let aiResponse;
      try {
        aiResponse =
          (await aiCommand.execute()) as AIServiceResponse<AiSearchResponse>;
      } catch (error: unknown) {
        throw handleBackendError(error, 'Search');
      }

      // A search that found nothing, or could not check access, says why as codes the client words. The error is
      // mapped as for any other failure, so the body keeps its envelope (code, message, requestId); only the codes are added.
      // An error answer that was not JSON has no data: its status is still mapped below.
      const noticed = (
        aiResponse?.data as { accessNotices?: unknown } | undefined
      )?.accessNotices;
      if (
        (aiResponse.statusCode === 404 || aiResponse.statusCode === 503) &&
        Array.isArray(noticed)
      ) {
        const mapped = handleBackendError(aiResponse, 'Search');
        throw Object.assign(mapped, {
          metadata: {
            ...(mapped as { metadata?: object }).metadata,
            accessNotices: noticed,
          },
        });
      }
      if (aiResponse.statusCode !== 200) {
        throw handleBackendError(aiResponse, 'Search');
      }
      if (!aiResponse.data) {
        throw new InternalServerError('Failed to get response from AI service');
      }

      // An agent searching on a user's behalf sends false: its searches are not
      // the user's history, and saving one stores a citation for every hit.
      // Not saved by design: an answer with no searchResults that storage left incomplete (records matched by name
      // only). A saved copy keeps neither the flag nor the name-only matches, so it would read back as a search that
      // matched nothing, and a faithful copy would be a snapshot of an outage that is stale when read.
      const storageLeftNothing =
        (aiResponse.data as AiSearchResponse & { storageIncomplete?: unknown })
          .storageIncomplete === true && !aiResponse.data.searchResults?.length;
      if (body.saveHistory === false || storageLeftNothing) {
        res.status(HTTP_STATUS.OK).json({
          searchResponse: buildSearchResponseForClient(
            aiResponse.data as AiSearchResponse & Record<string, unknown>,
          ),
        });
        return;
      }

      const results = aiResponse.data.searchResults;
      // The hits are saved in one ordered insert (a search can return hundreds,
      // and one round trip per hit was costly), so the saved ids line up with
      // searchResults.
      const hits = results
        ? results.map((result: AiSearchResponse['searchResults'][number]) => ({
            content: result.content,
            chunkIndex: result.chunkIndex ?? 0, // fallback to 0 if not present
            citationType: result.citationType,
            // Provenance is worked out per viewer when read; a saved search never stores it.
            metadata: {
              ...withoutProvenance(
                result.metadata as unknown as Record<string, unknown>,
              ),
              // The organization, as an answer's citations have it.
              orgId: String(orgId),
            },
          }))
        : undefined;

      const recordsArray = aiResponse.data?.records || {};
      const recordsMap = new Map();

      if (Array.isArray(recordsArray)) {
        recordsArray.forEach((record) => {
          // Use either _id or _key as the unique key for each record
          const key = record._id || record._key;
          // `linkedRecords` was filtered for the user who ran this search. A
          // saved search can be shared, and its records are returned as
          // stored, so the links are kept out of what is saved.
          // Provenance (the searcher's own trail among it) is worked out per reader; a saved copy never stores it.
          const stored: Record<string, unknown> = withoutProvenance(
            apiRecord({ ...(record as Record<string, unknown>) }),
          );
          delete stored.linkedRecords;
          for (const field of SHOWN_WHEN_READ_FIELDS) delete stored[field];
          // Convert the record object to a string since your schema expects Map<string, string>
          recordsMap.set(key, JSON.stringify(stored));
        });
      }
      // Save the entire search operation as a single document
      const searchRecord = await searches().create({
        query,
        limit,
        orgId: String(orgId),
        userId: String(userId),
        hits,
        records: recordsMap,
      });

      logger.debug('Saved search operation', {
        requestId,
        searchId: searchRecord._id,
        resultCount: Array.isArray(aiResponse.data)
          ? aiResponse.data.length
          : 1,
      });

      // Return the response (strip Neo4j duplicate `id` === `_key` for client parity with Arango)
      res.status(HTTP_STATUS.OK).json({
        searchId: searchRecord._id,
        searchResponse: buildSearchResponseForClient(
          aiResponse.data as AiSearchResponse & Record<string, unknown>,
        ),
      });
    } catch (error: any) {
      logger[logLevelFor(error)]('Error searching query', {
        requestId,
        message: 'Error searching query',
        error: error.message,
      });
      next(error);
    }
  };

/**
 * A record page link (`/record/<id>`) as a full URL on the web app. The AI
 * service links uploaded files and records without a source URL to their page
 * in the web app by path; a retrieve caller is not the web app and cannot open
 * a bare path. Full URLs and anything else are returned as they are.
 */
const absoluteRecordUrl = (
  url: unknown,
  frontendUrl: string | undefined,
): unknown => {
  if (typeof url !== 'string' || !url.startsWith('/') || url.startsWith('//')) {
    return url;
  }
  const base = (frontendUrl ?? '').trim().replace(/\/+$/, '');
  return /^https?:\/\//i.test(base) ? `${base}${url}` : url;
};

const withAbsoluteRecordUrls = (
  chunks: unknown[],
  frontendUrl: string | undefined,
): unknown[] =>
  chunks.map((chunk) => {
    if (chunk === null || typeof chunk !== 'object') return chunk;
    const citation = (chunk as { citation?: unknown }).citation;
    if (citation === null || typeof citation !== 'object') return chunk;
    const { url, recordUrl } = citation as {
      url?: unknown;
      recordUrl?: unknown;
    };
    return {
      ...chunk,
      citation: {
        ...citation,
        url: absoluteRecordUrl(url, frontendUrl),
        recordUrl: absoluteRecordUrl(recordUrl, frontendUrl),
      },
    };
  });

/**
 * POST /api/v1/retrieve: ranked chunks with citations, for a developer's own
 * RAG or agent. Unlike `search`, nothing is stored: no citation documents and
 * no search history, since an app may call this on every request it serves.
 */
export const retrieve =
  (
    appConfig: AppConfig,
  ): ((
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ) => Promise<void>) =>
  async (req, res, next) => {
    const requestId = req.context?.requestId;
    try {
      const body = req.body as Record<string, unknown>;
      // Only the fields the caller set, so the AI service's defaults apply.
      const forwarded: Record<string, unknown> = {};
      for (const key of [
        'query',
        'filters',
        'limit',
        'maxChunksPerRecord',
        'rewriteQuery',
        'codeVectorScope',
        ...SEARCH_DATE_BOUNDS,
      ]) {
        if (body[key] !== undefined) forwarded[key] = body[key];
      }

      // The body may be missing on a broken upstream answer, so it is typed so.
      const aiCommand = new AIServiceCommand<
        Record<string, unknown> | undefined
      >({
        uri: `${appConfig.aiBackend}/api/v1/retrieve`,
        method: HttpMethod.POST,
        headers: req.headers as Record<string, string>,
        body: forwarded,
      });
      let aiResponse: AIServiceResponse<Record<string, unknown> | undefined>;
      try {
        aiResponse = await aiCommand.execute();
      } catch (error: unknown) {
        throw handleBackendError(error, 'Retrieve');
      }
      const data = aiResponse.data;
      if (aiResponse.statusCode !== 200) {
        throw handleBackendError(aiResponse, 'Retrieve');
      }
      if (data === undefined) {
        throw new InternalServerError('Failed to get response from AI service');
      }
      res.status(HTTP_STATUS.OK).json({
        requestId,
        ...data,
        ...(Array.isArray(data.chunks)
          ? {
              chunks: withAbsoluteRecordUrls(
                data.chunks,
                appConfig.frontendUrl,
              ),
            }
          : {}),
      });
    } catch (error: unknown) {
      logger[logLevelFor(error)]('Error retrieving chunks', {
        requestId,
        error: error instanceof Error ? error.message : String(error),
      });
      next(error);
    }
  };

export const searchHistory =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();

    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;
      if (!userId || !orgId) {
        throw new BadRequestError('User ID and Organization ID are required');
      }
      const { page, limit, skip } = getPaginationParams(req);
      const sortOptions = buildSortOptions(req);
      const queryParts = parseSessionQueryParams(req);
      const filter = dateRangeFilterOf(queryParts);
      const [sortField] = Object.keys(sortOptions);

      logger.debug('Attempting to get search history', {
        requestId,
        timestamp: new Date().toISOString(),
      });

      const { rows: plain, total: totalCount } = await searches().listVisible(
        String(orgId),
        String(userId),
        {
          owned: true,
          shared: true,
          search: queryParts.search,
          startDate: queryParts.startDate,
          endDate: queryParts.endDate,
          isShared: queryParts.isSharedFilter,
          sort: {
            field: sortField as 'createdAt' | 'lastActivityAt' | 'title',
            direction: sortOptions[sortField as keyof typeof sortOptions] as
              1 | -1,
          },
          skip,
          limit,
        },
      );

      const response = {
        searchHistory: await redactSearchesFor(
          appConfig,
          viewerOf(userId, orgId, connectionLimitOf(req.user)),
          plain,
        ),
        pagination: buildPaginationMetadata(totalCount, page, limit),
        filters: buildFiltersMetadata(filter, req.query),
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      };
      res.status(HTTP_STATUS.OK).json(response);
    } catch (error: any) {
      next(error);
    }
  };

/** What the request's query string narrows a search read or change to (the same filters the list takes). */
const searchNarrowing = (
  q: ReturnType<typeof parseSessionQueryParams>,
): SearchQuery => ({
  search: q.search,
  startDate: q.startDate,
  endDate: q.endDate,
  isShared: q.isSharedFilter,
});

// A user a search was shared with may read it, but only its owner may change or delete it.
const ownedSearchNarrowing = (req: AuthenticatedUserRequest): SearchQuery => ({
  ...searchNarrowing(parseSessionQueryParams(req)),
  owned: true,
  shared: false,
});

export const getSearchById =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const searchId = req.params.searchId;

    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;
      const narrowing = searchNarrowing(parseSessionQueryParams(req));

      logger.debug('Attempting to get search', {
        requestId,
        searchId,
        timestamp: new Date().toISOString(),
      });
      // The by-id read has always answered with a list (empty when nothing matched).
      const found = await searches().findVisible(
        String(orgId),
        String(userId),
        searchId as string,
        { populateCitations: true, query: narrowing },
      );
      const search = found ? [found] : [];
      if (!search) {
        throw new NotFoundError('Search Id not found');
      }

      res
        .status(HTTP_STATUS.OK)
        .json(
          await redactSearchesFor(
            appConfig,
            viewerOf(userId, orgId, connectionLimitOf(req.user)),
            search,
          ),
        );
    } catch (error: any) {
      next(error);
    }
  };

export const deleteSearchById = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const searchId = req.params.searchId;

  try {
    const orgId = req.user?.orgId;
    const userId = req.user?.userId;
    const narrowing = ownedSearchNarrowing(req);

    logger.debug('Attempting to delete search', {
      requestId,
      searchId,
      timestamp: new Date().toISOString(),
    });

    const search = await searches().delete(
      String(orgId),
      String(userId),
      searchId as string,
      narrowing,
    );
    if (!search) {
      throw new NotFoundError('Search Id not found');
    }

    res.status(HTTP_STATUS.OK).json({ message: 'Search deleted successfully' });
  } catch (error: any) {
    next(error);
  }
};

/**
 * Refuses any id `GET /users/:id` would not show this caller: unknown here, removed, or a service account to
 * someone who is no admin. Read from the store, because asking that route with the caller's own token needs
 * `user:read`, which a token that may share does not have. Answers the ids as the store writes them, each once.
 */
async function assertKnownPeople(
  userIds: string[],
  orgId: string,
  callerId: string,
  options: { readonly refuseSwitchedOff?: boolean } = {},
): Promise<string[]> {
  const malformed = userIds.find((id) => !isValidId(id));
  if (malformed !== undefined) {
    throw new BadRequestError(`Invalid user ID format: ${malformed}`);
  }
  // Ids are hex and accepted in either case; the store answers them in lower case.
  const ids = [...new Set(userIds.map((id) => id.toLowerCase()))];
  const people = await getUserRepository().listLiveByIds(orgId, ids);
  const hidesServiceAccounts =
    people.some((person) => person.kind === 'service') &&
    !(await isUserOrgAdmin(callerId, orgId));
  const known = new Set(
    people
      .filter((person) => person.kind !== 'service' || !hidesServiceAccounts)
      // Nothing new goes to an account that is switched off; it can still be taken off.
      .filter((person) => !(options.refuseSwitchedOff && person.isDisabled))
      .map((person) => idOf(person._id)),
  );
  const unknown = userIds.find((id) => !known.has(id.toLowerCase()));
  if (unknown !== undefined) {
    throw new BadRequestError(`User not found: ${unknown}`);
  }
  return ids;
}

export const shareSearch =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const searchId = req.params.searchId;
    const { userIds, accessLevel } = req.body;

    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;
      const narrowing = ownedSearchNarrowing(req);

      logger.debug('Attempting to share search', {
        requestId,
        searchId,
        userIds,
        accessLevel,
        timestamp: new Date().toISOString(),
      });

      if (accessLevel && !['read', 'write'].includes(accessLevel)) {
        throw new BadRequestError(
          "Invalid access level. Must be 'read' or 'write'",
        );
      }

      const search = await searches().findVisible(
        String(orgId),
        String(userId),
        searchId as string,
        // With its hits: a deleted record is gone from the list of records, while its hit stays.
        { populateCitations: true, query: narrowing },
      );
      if (!search) {
        throw new NotFoundError('Search Id not found');
      }

      // Whoever it is shared with reads the whole of it, the text included: a limited token gives no more than it reads.
      const viewer = viewerOf(userId, orgId, connectionLimitOf(req.user));
      if (!(await readsWholeSearch(appConfig, viewer, search))) {
        throw new ForbiddenError(
          'This token is limited to some knowledge and cannot read all of this search, so it cannot share it',
        );
      }

      const shareLink = `${appConfig.frontendUrl}/api/v1/search/${search._id}`;

      const recipientIds = await assertKnownPeople(
        userIds as string[],
        String(orgId),
        String(userId),
        { refuseSwitchedOff: true },
      );
      const validUsers = recipientIds.map((id) => ({
        userId: id,
        accessLevel: accessLevel || 'read',
      }));

      // Get existing shared users
      const existingSharedWith = search.sharedWith || [];

      // Create a map of existing users for quick lookup
      const existingUserMap = new Map(
        existingSharedWith.map((share: any) => [
          share.userId.toString(),
          share,
        ]),
      );

      // Merge existing and new users, updating access levels for existing users if they're in the new list
      const mergedSharedWith = [...existingSharedWith];

      for (const newUser of validUsers) {
        const existingUser = existingUserMap.get(newUser.userId);
        if (existingUser) {
          // Update access level if user already exists
          existingUser.accessLevel = newUser.accessLevel;
        } else {
          // Add new user if they don't exist
          mergedSharedWith.push(newUser);
        }
      }

      // Update the search
      const updatedSearch = await searches().setSharing(searchId as string, {
        isShared: true,
        shareLink,
        sharedWith: mergedSharedWith,
      });

      if (!updatedSearch) {
        throw new InternalServerError(
          'Failed to update search sharing settings',
        );
      }

      notifyAccess(
        SEARCH_SHARED,
        orgId,
        validUsers
          .map((u: { userId: string }) => u.userId)
          .filter((id) => !existingUserMap.has(id)),
        userId,
        { subjectId: String(searchId) },
      );

      const shared = updatedSearch as unknown as Record<string, unknown> & {
        toJSON?: () => Record<string, unknown>;
      };
      // The stored row is from when the search ran: what its owner may read now decides, as when it is opened.
      const [sharedView] = await redactSearchesFor(appConfig, viewer, [
        shared.toJSON?.() ?? shared,
      ]);
      res.status(HTTP_STATUS.OK).json(sharedView);
    } catch (error: any) {
      next(error);
    }
  };

export const unshareSearch =
  (_appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const searchId = req.params.searchId;
    const startTime = Date.now();
    const { userIds } = req.body;
    try {
      if (!userIds || !Array.isArray(userIds) || userIds.length === 0) {
        throw new BadRequestError(
          'userIds is required and must be a non-empty array',
        );
      }

      const orgId = req.user?.orgId;
      const userId = req.user?.userId;
      const narrowing = ownedSearchNarrowing(req);

      logger.debug('Attempting to unshare search', {
        requestId,
        searchId,
        userId,
        timestamp: new Date().toISOString(),
      });

      const search = await searches().findVisible(
        String(orgId),
        String(userId),
        searchId as string,
        { query: narrowing },
      );
      if (!search) {
        throw new NotFoundError('Search Id not found or unauthorized');
      }

      const removedIds = await assertKnownPeople(
        userIds as string[],
        String(orgId),
        String(userId),
      );

      // Get existing shared users
      const existingSharedWith = search.sharedWith || [];

      // Remove specified users from sharedWith array
      const updatedSharedWith = existingSharedWith.filter(
        (share) => !removedIds.includes(idOf(share.userId)),
      );

      // With nobody left the search stops being shared and loses its link;
      // the response reports the stored state after the change.
      const updatedSearch = await searches().unshare(
        searchId as string,
        updatedSharedWith,
      );

      if (!updatedSearch) {
        throw new InternalServerError(
          'Failed to update search sharing settings',
        );
      }
      notifyAccess(
        SEARCH_UNSHARED,
        orgId,
        removedIds.filter((id) =>
          existingSharedWith.some((share) => idOf(share.userId) === id),
        ),
        userId,
        { subjectId: String(searchId) },
      );

      // Prepare response
      const response = {
        id: updatedSearch._id,
        isShared: updatedSearch.isShared,
        shareLink: updatedSearch.shareLink,
        sharedWith: updatedSearch.sharedWith,
        unsharedUsers: userIds,
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      };

      res.status(200).json(response);
    } catch (error: any) {
      next(error);
    }
  };

export const archiveSearch = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const searchId = req.params.searchId;
  const startTime = Date.now();
  try {
    const orgId = req.user?.orgId;
    const userId = req.user?.userId;
    if (!userId || !orgId) {
      throw new BadRequestError('User ID and Organization ID are required');
    }
    const narrowing = ownedSearchNarrowing(req);

    logger.debug('Attempting to archive search', {
      requestId,
      message: 'Attempting to archive search',
      searchId,
      userId,
      timestamp: new Date().toISOString(),
    });

    const search = await searches().findVisible(
      String(orgId),
      String(userId),
      searchId as string,
      { archived: 'any', query: narrowing },
    );
    if (!search) {
      throw new NotFoundError('Search Id not found or no archive permission');
    }

    if (search.isArchived) {
      throw new ConflictError('Search already archived');
    }

    const updatedSearch = await searches().archive(
      searchId as string,
      String(userId),
    );

    if (!updatedSearch) {
      throw new InternalServerError('Failed to archive search');
    }

    // Prepare response
    const response = {
      id: updatedSearch?._id,
      status: 'archived',
      archivedBy: userId,
      archivedAt: updatedSearch?.updatedAt,
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    };

    logger.debug('Search archived successfully', {
      requestId,
      searchId,
      duration: Date.now() - startTime,
    });

    res.status(HTTP_STATUS.OK).json(response);
  } catch (error: any) {
    next(error);
  }
};

export const unarchiveSearch = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const searchId = req.params.searchId;
  const startTime = Date.now();
  try {
    const orgId = req.user?.orgId;
    const userId = req.user?.userId;
    if (!userId || !orgId) {
      throw new BadRequestError('User ID and Organization ID are required');
    }
    const narrowing = ownedSearchNarrowing(req);

    logger.debug('Attempting to unarchive conversation', {
      requestId,
      message: 'Attempting to unarchive search',
      searchId,
      userId,
      timestamp: new Date().toISOString(),
    });
    const search = await searches().findVisible(
      String(orgId),
      String(userId),
      searchId as string,
      { archived: 'any', query: narrowing },
    );
    if (!search) {
      throw new NotFoundError('Search Id not found or no unarchive permission');
    }

    if (!search.isArchived) {
      throw new ConflictError('Search is not archived');
    }

    const updatedSearch = await searches().unarchive(
      String(orgId),
      String(userId),
      searchId as string,
      narrowing,
    );

    if (!updatedSearch) {
      throw new InternalServerError('Failed to unarchive search');
    }

    // Prepare response
    const response = {
      id: updatedSearch?._id,
      status: 'unarchived',
      unarchivedBy: userId,
      unarchivedAt: updatedSearch?.updatedAt,
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    };

    logger.debug('Search un-archived successfully', {
      requestId,
      searchId,
      duration: Date.now() - startTime,
    });

    res.status(HTTP_STATUS.OK).json(response);
  } catch (error: any) {
    next(error);
  }
};

export const deleteSearchHistory = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  try {
    const orgId = req.user?.orgId;
    const userId = req.user?.userId;
    if (!userId || !orgId) {
      throw new BadRequestError('User ID and Organization ID are required');
    }
    const deleteQuery = parseSessionQueryParams(req);

    logger.debug('Attempting to delete search history', {
      requestId,
      timestamp: new Date().toISOString(),
    });

    const deleted = await searches().deleteVisible(
      String(orgId),
      String(userId),
      {
        owned: true,
        shared: false,
        search: deleteQuery.search,
        startDate: deleteQuery.startDate,
        endDate: deleteQuery.endDate,
        isShared: deleteQuery.isSharedFilter,
      },
    );

    if (!deleted) {
      throw new NotFoundError('Search history not found');
    }

    res.status(HTTP_STATUS.OK).json({
      message: 'Search history deleted successfully',
    });
  } catch (error: any) {
    next(error);
  }
};

/////////////////////// AGENT ///////////////////////

/** Creates an agent. */
export const createAgent =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;

      if (!orgId) {
        throw new BadRequestError('Organization ID is required');
      }
      if (!userId) {
        throw new BadRequestError('User ID is required');
      }

      const aiCommandOptions: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/agent/create`,
        method: HttpMethod.POST,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
        body: req.body,
      };
      const aiCommand = new AIServiceCommand(aiCommandOptions);
      const aiResponse = await aiCommand.execute();
      if (!aiResponse) {
        throw new InternalServerError('Failed to get response from AI service');
      }
      if (aiResponse.statusCode !== 200) {
        throw (
          mapAgentHandleError(aiResponse) ??
          handleBackendError(aiResponse, 'Create Agent')
        );
      }
      const agent = aiResponse.data;
      conversationExtensions().agents.changed(
        callerIdentityOf(req),
        (agent as { agent?: { _key?: string } } | undefined)?.agent?._key,
      );
      res.status(HTTP_STATUS.CREATED).json(agent);
    } catch (error: any) {
      const backendError = handleBackendError(error, 'Create Agent');
      next(backendError);
    }
  };

export const getAgent =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;
      const agentKey = req.params.agentKey as string;
      if (!orgId) {
        throw new BadRequestError('Organization ID is required');
      }
      if (!userId) {
        throw new BadRequestError('User ID is required');
      }
      const aiCommandOptions: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/agent/${encodeURIComponent(agentKey)}`,
        method: HttpMethod.GET,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
      };
      const aiCommand = new AIServiceCommand(aiCommandOptions);
      const aiResponse = await aiCommand.execute();
      if (!aiResponse) {
        throw new InternalServerError('Failed to get response from AI service');
      }
      if (aiResponse.statusCode !== 200) {
        throw handleBackendError(aiResponse, 'Get Agent');
      }
      const responsePayload = aiResponse.data as Record<string, unknown>;
      if (
        responsePayload &&
        typeof responsePayload === 'object' &&
        responsePayload.agent &&
        typeof responsePayload.agent === 'object' &&
        !Array.isArray(responsePayload.agent)
      ) {
        const normalizedAgent = {
          ...(responsePayload.agent as Record<string, unknown>),
        };
        delete normalizedAgent.id;
        res.status(HTTP_STATUS.OK).json({
          ...responsePayload,
          agent: normalizedAgent,
        });
        return;
      }
      res.status(HTTP_STATUS.OK).json(responsePayload);
    } catch (error: any) {
      const backendError = handleBackendError(error, 'Get Agent');
      next(backendError);
    }
  };

export const getWebSearchProviderUsage =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const orgId = req.user?.orgId;
      if (!orgId) {
        throw new BadRequestError('Organization ID is required');
      }
      const { provider } = req.params;
      if (!provider) {
        throw new BadRequestError('Provider is required');
      }
      const aiCommandOptions: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/agent/web-search-usage/${encodeURIComponent(provider)}`,
        method: HttpMethod.GET,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
      };
      const aiCommand = new AIServiceCommand(aiCommandOptions);
      const aiResponse = await aiCommand.execute();
      // A check that failed is not "no agents": the UI would offer the delete as safe.
      if (aiResponse.statusCode !== 200) {
        throw handleBackendError(
          aiResponse,
          'check which agents use this web search provider',
        );
      }
      res.status(HTTP_STATUS.OK).json(aiResponse.data);
    } catch (error: any) {
      const backendError = handleBackendError(
        error,
        'check which agents use this web search provider',
      );
      next(backendError);
    }
  };

export const getModelUsage =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const orgId = req.user?.orgId;
      if (!orgId) {
        throw new BadRequestError('Organization ID is required');
      }
      const { model_key: modelKey } = req.params;
      if (!modelKey) {
        throw new BadRequestError('Model key is required');
      }
      const aiCommandOptions: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/agent/model-usage/${encodeURIComponent(modelKey)}`,
        method: HttpMethod.GET,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
      };
      const aiCommand = new AIServiceCommand(aiCommandOptions);
      const aiResponse = await aiCommand.execute();
      if (aiResponse.statusCode !== 200) {
        throw handleBackendError(
          aiResponse,
          'check which agents use this model',
        );
      }
      res.status(HTTP_STATUS.OK).json(aiResponse.data);
    } catch (error: any) {
      if (error instanceof BadRequestError) {
        next(error);
        return;
      }
      const backendError = handleBackendError(
        error,
        'check which agents use this model',
      );
      next(backendError);
    }
  };

export const listAgents =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;
      if (!orgId) {
        throw new BadRequestError('Organization ID is required');
      }
      if (!userId) {
        throw new BadRequestError('User ID is required');
      }
      // Forward pagination/search params
      const { page, limit, search, sort_by, sort_order } = req.query as Record<
        string,
        string | undefined
      >;
      const queryParams = new URLSearchParams();
      if (page) queryParams.set('page', page);
      if (limit) queryParams.set('limit', limit);
      if (search) queryParams.set('search', search);
      if (sort_by) queryParams.set('sort_by', sort_by);
      if (sort_order) queryParams.set('sort_order', sort_order);
      const qs = queryParams.toString();
      const aiCommandOptions: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/agent/${qs ? `?${qs}` : ''}`,
        method: HttpMethod.GET,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
      };
      const aiCommand = new AIServiceCommand(aiCommandOptions);
      const aiResponse = await aiCommand.execute();
      // The query service answers 404 for a user it does not hold yet (signed in before the user sync): no agents.
      if (aiResponse.statusCode === 404) {
        res.status(HTTP_STATUS.OK).json({
          success: true,
          agents: [],
          pagination: {
            currentPage: Number(page ?? 1),
            limit: Number(limit ?? 20),
            totalItems: 0,
            totalPages: 0,
            hasNext: false,
            hasPrev: false,
          },
        });
        return;
      }
      if (aiResponse.statusCode !== 200) {
        throw handleBackendError(aiResponse, 'load your agents');
      }
      const responsePayload = aiResponse.data as Record<string, unknown>;
      if (
        responsePayload &&
        typeof responsePayload === 'object' &&
        Array.isArray(responsePayload.agents)
      ) {
        const agents = responsePayload.agents.map((agent) =>
          omitId(agent),
        ) as Array<Record<string, unknown>>;
        res.status(HTTP_STATUS.OK).json({
          ...responsePayload,
          agents,
        });
        return;
      }
      res.status(HTTP_STATUS.OK).json(aiResponse.data);
    } catch (error) {
      next(handleBackendError(error, 'load your agents'));
    }
  };

export const updateAgent =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;
      const agentKey = req.params.agentKey as string;
      if (!orgId) {
        throw new BadRequestError('Organization ID is required');
      }
      if (!userId) {
        throw new BadRequestError('User ID is required');
      }
      const aiCommandOptions: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/agent/${encodeURIComponent(agentKey)}`,
        method: HttpMethod.PUT,
        body: req.body,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
      };
      const aiCommand = new AIServiceCommand(aiCommandOptions);
      const aiResponse = await aiCommand.execute();
      if (!aiResponse) {
        throw new InternalServerError('Failed to get response from AI service');
      }
      if (aiResponse.statusCode !== 200) {
        throw (
          mapAgentHandleError(aiResponse) ??
          handleBackendError(aiResponse, 'Update Agent')
        );
      }
      const agent = aiResponse.data;
      conversationExtensions().agents.changed(callerIdentityOf(req), agentKey);
      res.status(HTTP_STATUS.OK).json(agent);
    } catch (error: any) {
      const backendError = handleBackendError(error, 'Update Agent');
      next(backendError);
    }
  };

export type AgentVersionAction = 'list' | 'get' | 'publish' | 'rollback';

const AGENT_VERSION_ACTIONS: Record<
  AgentVersionAction,
  { method: HttpMethod; path: (version: string) => string; label: string }
> = {
  list: {
    method: HttpMethod.GET,
    path: () => '/versions',
    label: 'List Agent Versions',
  },
  get: {
    method: HttpMethod.GET,
    path: (v) => `/versions/${encodeURIComponent(v)}`,
    label: 'Get Agent Version',
  },
  publish: {
    method: HttpMethod.POST,
    path: () => '/versions',
    label: 'Publish Agent',
  },
  rollback: {
    method: HttpMethod.POST,
    path: (v) => `/versions/${encodeURIComponent(v)}/rollback`,
    label: 'Roll Back Agent',
  },
};

/**
 * An agent's published versions (OWD-14), answered by the agent authority with the caller's own
 * credential: it decides who may read, publish or roll back. A publish that changed nothing answers 200, a
 * new version 201.
 */
export const agentVersions =
  (appConfig: AppConfig, action: AgentVersionAction) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const route = AGENT_VERSION_ACTIONS[action];
    try {
      if (!getCurrentOrgId() || !req.user?.userId) {
        throw new BadRequestError('Organization and user are required');
      }
      const agentKey = encodeURIComponent(req.params.agentKey as string);
      const aiResponse = await new AIServiceCommand({
        uri: `${appConfig.aiBackend}/api/v1/agent/${agentKey}${route.path(req.params.version ?? '')}`,
        method: route.method,
        ...(route.method === HttpMethod.POST
          ? { body: (req.body as unknown) ?? {} }
          : {}),
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
      }).execute();
      if (aiResponse.statusCode !== 200 && aiResponse.statusCode !== 201) {
        throw handleBackendError(aiResponse, route.label);
      }
      res.status(aiResponse.statusCode).json(aiResponse.data);
    } catch (error: unknown) {
      next(handleBackendError(error, route.label));
    }
  };

export const deleteAgent =
  (
    appConfig: AppConfig,
    agentData: AgentDataEraser | null = null,
    retries: AgentErasureQueue | null = null,
  ) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const requestId = req.context?.requestId;
    try {
      const orgId = req.user?.orgId as string | undefined;
      const userId = req.user?.userId as string | undefined;
      const agentKey = req.params.agentKey as string;
      if (!orgId) {
        throw new BadRequestError('Organization ID is required');
      }
      if (!userId) {
        throw new BadRequestError('User ID is required');
      }
      const aiCommandOptions: AICommandOptions = {
        uri: `${appConfig.aiBackend}/api/v1/agent/${encodeURIComponent(agentKey)}`,
        method: HttpMethod.DELETE,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
      };
      // The intent goes first (H5): a crash anywhere after it leaves an entry the retention sweeper confirms with
      // the query service, so the memories of a deleted agent are erased whatever happens to this request.
      if (agentKey && retries) {
        try {
          await retries.intend(orgId, agentKey, AGENT_DELETE_CONFIRM_AFTER_MS);
        } catch (error) {
          logger.warn('memory.agent_erase_unrecorded', {
            requestId,
            orgId,
            agentKey,
            errorType: error instanceof Error ? error.name : typeof error,
          });
          throw new ServiceUnavailableError(
            'The agent could not be deleted right now. Please try again.',
            { reasonCode: 'agent_erasure_unrecorded' },
          );
        }
      }
      // Asked while the agent can still say who may use it; a build that keeps none of its chats gets ready nothing.
      const keeping = agentKey
        ? await chatsToKeep(req, agentKey, requestId)
        : undefined;
      const aiCommand = new AIServiceCommand(aiCommandOptions);
      const aiResponse = await aiCommand.execute();
      if (!aiResponse) {
        throw new InternalServerError('Failed to get response from AI service');
      }
      if (aiResponse.statusCode !== 200) {
        throw handleBackendError(aiResponse, 'Delete Agent');
      }
      const { notifyUsers, notifyTeams, name, ...agent } = (aiResponse.data ??
        {}) as Record<string, unknown>;
      const told = {
        subjectId: agentKey,
        name: typeof name === 'string' ? name : undefined,
        bucket: minuteBucket(),
      };
      notifyAccess(AGENT_DELETED, getCurrentOrgId(), notifyUsers, userId, told);
      void resolveTeamUserIds(req, appConfig, notifyTeams).then((members) => {
        notifyAccess(AGENT_DELETED, getCurrentOrgId(), members, userId, told);
      });
      conversationExtensions().agents.changed(callerIdentityOf(req), agentKey);
      // Every member's chats go with the agent, but those the build keeps; the agent purge task repeats this before it
      // removes the agent for good.
      if (agentKey) {
        try {
          const kept = await keptAfterDelete(
            keeping,
            orgId,
            agentKey,
            requestId,
          );
          const chats = await convRepo().softDeleteByAgent(
            orgId,
            agentKey,
            userId,
            undefined,
            kept,
          );
          logger.info('agent.chats_deleted', {
            requestId,
            orgId,
            agentKey,
            chats,
          });
        } catch (error) {
          logger.warn('agent.chats_delete_failed', {
            requestId,
            orgId,
            agentKey,
            errorType: error instanceof Error ? error.name : typeof error,
          });
        }
      }
      // After the delete: only the query service decides who may delete an agent (C-14 AGENT_DATA_STORES).
      try {
        const erased = agentKey
          ? await agentData?.eraseAgent(orgId, agentKey)
          : undefined;
        if (erased !== undefined) {
          logger.info('memory.agent_erased', {
            requestId,
            orgId,
            agentKey,
            erased,
          });
          if (agentKey) await retries?.settle(orgId, agentKey);
        }
      } catch (error) {
        // The agent is gone, so its memories are never recalled again; the retention sweeper retries the erasure.
        const errorType = error instanceof Error ? error.name : typeof error;
        let choice = retries ? 'confirm_by_lookup' : 'left_for_admin';
        if (agentKey && retries) {
          try {
            await retries.enqueue(orgId, agentKey, errorType);
            choice = 'retry_queued';
          } catch {
            // The intent written before the delete stays: the sweeper confirms the delete, then erases.
          }
        }
        logger.warn('memory.agent_erase_failed', {
          requestId,
          orgId,
          agentKey,
          errorType,
          choice,
        });
      }
      res.status(HTTP_STATUS.OK).json(agent);
    } catch (error: any) {
      const backendError = handleBackendError(error, 'Delete Agent');
      next(backendError);
    }
  };

/**
 * What the build gets ready to keep of an agent's chats before the agent is deleted. A failure keeps none: the chats go
 * with the agent, as they always did.
 */
const chatsToKeep = async (
  req: AuthenticatedUserRequest,
  agentKey: string,
  requestId: string | undefined,
): Promise<(() => Promise<readonly string[]>) | undefined> => {
  try {
    return await conversationExtensions().agents.deleting(
      callerIdentityOf(req),
      agentKey,
    );
  } catch (error) {
    logger.warn('agent.chats_keep_unready', {
      requestId,
      agentKey,
      errorType: error instanceof Error ? error.name : typeof error,
    });
    return undefined;
  }
};

/** The ids of the agent's chats to keep, once it is deleted; none when they can't be told. */
const keptAfterDelete = async (
  keeping: (() => Promise<readonly string[]>) | undefined,
  orgId: string,
  agentKey: string,
  requestId: string | undefined,
): Promise<readonly string[]> => {
  if (!keeping) return [];
  try {
    const kept = await keeping();
    if (kept.length > 0)
      logger.info('agent.chats_kept', {
        requestId,
        orgId,
        agentKey,
        chats: kept.length,
      });
    return kept;
  } catch (error) {
    logger.warn('agent.chats_keep_failed', {
      requestId,
      orgId,
      agentKey,
      errorType: error instanceof Error ? error.name : typeof error,
    });
    return [];
  }
};

/** The agent purge, before it removes a deleted agent for good: every chat of that agent in the token's org. */
export const deleteAgentChatsInternal =
  (keyValueStoreService?: KeyValueStoreService) =>
  async (
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const orgId = req.tokenPayload?.orgId as string | undefined;
      const agentKey = req.params.agentKey;
      if (!orgId) throw new BadRequestError('Organization ID is required');
      if (!agentKey) throw new BadRequestError('Agent key is required');
      // A chat the delete kept stays: an unreadable list fails the purge, which runs again, rather than delete it.
      const kept = await conversationExtensions().agents.keptChats(
        orgId,
        agentKey,
      );
      const deleted = await convRepo().softDeleteByAgent(
        orgId,
        agentKey,
        null,
        undefined,
        kept,
      );
      // Only the agent purge calls this: the schedules the delete disabled go with the agent.
      const schedules = await createScheduleStore().purgeAgent(orgId, agentKey);
      let slackBots = 0;
      try {
        if (keyValueStoreService)
          slackBots = await detachAgentFromSlackBots(
            keyValueStoreService,
            agentKey,
          );
      } catch (error) {
        // Unreadable bot settings must not keep the agent forever; a bot still naming it finds no agent.
        logger.warn('agent.slack_bots_detach_failed', {
          orgId,
          agentKey,
          errorType: error instanceof Error ? error.name : typeof error,
        });
      }
      res.status(HTTP_STATUS.OK).json({ deleted, schedules, slackBots });
    } catch (error) {
      next(error);
    }
  };

/** The artifact sweep: which of the named conversations of the token's org exist, deleted ones included. */
export const conversationsExistInternal = async (
  req: AuthenticatedServiceRequest,
  res: Response,
  next: NextFunction,
): Promise<void> => {
  try {
    const orgId = req.tokenPayload?.orgId as string | undefined;
    if (!orgId) throw new BadRequestError('Organization ID is required');
    const { ids } = req.body as { ids: string[] };
    const states = await convRepo().sessionDeletionStates(orgId, ids);
    res
      .status(HTTP_STATUS.OK)
      .json({ existing: states.map((s) => s.sessionId) });
  } catch (error) {
    next(error);
  }
};

/** The journal side of a record delete (`JournalRecordRedaction`); absent where no harness is composed. */
export type JournalRecords = Pick<
  JournalRecordRedaction<unknown>,
  'redact' | 'recordIds' | 'indexOlderStreams'
>;

/** The run histories and memories side of a record delete (`RunHistoryRecordRedaction`); absent where no harness is composed. */
export type RunHistoryRecords = Pick<
  RunHistoryRecordRedaction<unknown>,
  'redact'
>;

/** The pending approvals side of a record delete (`RecordApprovalExpiry`); absent where no harness is composed. */
export type RecordApprovals = Pick<RecordApprovalExpiry, 'expire'>;

/** The artifacts side of a record delete (the query service's artifacts a run that read the record published). */
export interface RecordArtifacts {
  redactRecords(
    orgId: string,
    recordIds: readonly string[],
    runIds: readonly string[],
  ): Promise<{ artifacts: number }>;
}

/** The steps of a record delete beside the conversations' own; the harness's are absent where none is composed. */
export interface RecordDeleteSteps {
  journal?: JournalRecords;
  runHistory?: RunHistoryRecords;
  approvals?: RecordApprovals;
  artifacts?: RecordArtifacts;
}

/**
 * Every step of a record delete, for the redact route and for a run admitted while one was unfinished: the records'
 * text leaves the journal, the saved searches, the conversations, the run histories and memories, and the pending
 * approvals of the runs that read them. Marked finished (`finishRedaction`) only once every step ran: a failure raises
 * and leaves the records unfinished, so the deleted-record sweep runs them again. What changed.
 */
export async function redactRecordsEverywhere(
  orgId: string,
  recordIds: string[],
  steps: RecordDeleteSteps,
  // The request of a redaction run again, already recorded (`reopenRedactions`); absent for a new delete.
  reopened?: string,
): Promise<Record<string, unknown>> {
  const { journal, runHistory, approvals, artifacts } = steps;
  // The journal and the saved searches first: the citations are redacted last, as an unredacted one is how the
  // sweep finds what a failed call left (the journal's own index rows go last within its step too). The saved
  // searches again just before the citations are marked: a search saved while the rows were cleared has its hits
  // among the citations about to be marked, which the sweep then no longer lists.
  // One request of this call: `finishRedaction` marks the records finished only while no later request replaced it.
  const request = reopened ?? randomUUID();
  // Requested before any step reads a store: a delete of another source of the same answer counts this one as gone
  // in its journal pass, and a run admitted meanwhile finds the records requested (`admittedHistoryCheck`).
  if (reopened === undefined)
    await convRepo().requestRedaction(orgId, recordIds, request);
  // The journal's refs stay until the steps below have used the runs they name (memories, approvals): a failure leaves
  // them, so a retry finds those runs again.
  const journalChanged: { events: number; forget?: () => Promise<void> } =
    journal
      ? await journal.redact(orgId, recordIds, { keepRefs: true })
      : { events: 0 };
  let searchesChanged = await searches().dropRecords(orgId, recordIds);
  const changed = await convRepo().redactRecordText(orgId, recordIds, {
    request,
    ...(reopened !== undefined && { stillRequested: true }),
    beforeMarking: async () => {
      // The histories runs of these conversations were admitted with, and the memories their turns proposed: a
      // failure leaves the citations unmarked, so the sweep runs the redaction again. Outside the redaction's own unit
      // (PostgreSQL): these steps run their own transactions, which cannot start inside it, and are idempotent.
      const runIds = runHistory
        ? (await outsideUnit(() => runHistory.redact(orgId, recordIds))).runIds
        : [];
      // A pending approval of such a run may quote the record: nobody can decide it any more.
      if (approvals) await outsideUnit(() => approvals.expire(orgId, runIds));
      // The artifacts such a run published, or whose label names the record: their content goes, a tombstone stays.
      if (artifacts) await artifacts.redactRecords(orgId, recordIds, runIds);
      searchesChanged += await searches().dropRecords(orgId, recordIds);
    },
  });
  await journalChanged.forget?.();
  // A saved call of a card this redaction expired is settled by the caller (it keeps those calls), which then finishes
  // the records (`/internal/records/finish`): until then they stay unfinished, so the sweep runs them again.
  const claims = (changed.approvals ?? []).some(
    (a) => typeof a.approvalId === 'string',
  );
  if (!claims) await convRepo().finishRedaction(orgId, recordIds, request);
  return {
    ...changed,
    searches: searchesChanged,
    journalEvents: journalChanged.events,
    ...(claims ? { finish: request } : {}),
  };
}

/** Clock skew between this process and the stores' stamps a run's admission start is compared with. */
const ADMISSION_CLOCK_MARGIN_MS = 60_000;

/**
 * The check of a newly admitted run (`AdmittedHistoryCheck`): when a redaction of the org is unfinished, or finished
 * since the admission started, the records the conversation's rows name that a redaction was requested for are
 * redacted again everywhere (`redactRecordsEverywhere`), which rewrites the history the run was just given. Any other
 * time it reads one flag. Raises when a store cannot answer; the harness then cancels the run.
 */
export const admittedHistoryCheck =
  (steps: RecordDeleteSteps) =>
  async (admitted: {
    orgId: string;
    sessionId: string;
    runId: string;
    sinceMs: number;
  }): Promise<void> => {
    if (
      !(await convRepo().redactionsSince(
        admitted.orgId,
        admitted.sinceMs - ADMISSION_CLOCK_MARGIN_MS,
      ))
    )
      return;
    await redactMarkedCitationRows(
      admitted.sessionId,
      admitted.orgId,
      convRepo(),
      (orgId, recordIds, request) =>
        redactRecordsEverywhere(orgId, recordIds, steps, request),
    );
  };

/**
 * A record delete: the records' text leaves the journal and the conversations of the token's org; what changed.
 */
export const redactRecordsInternal =
  (
    journal?: JournalRecords,
    runHistory?: RunHistoryRecords,
    approvals?: RecordApprovals,
    artifacts?: RecordArtifacts,
  ) =>
  async (
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const orgId = req.tokenPayload?.orgId as string | undefined;
      if (!orgId) throw new BadRequestError('Organization ID is required');
      const { recordIds } = req.body as { recordIds: string[] };
      res.status(HTTP_STATUS.OK).json(
        await redactRecordsEverywhere(orgId, recordIds, {
          journal,
          runHistory,
          approvals,
          artifacts,
        }),
      );
    } catch (error) {
      next(error);
    }
  };

/**
 * A record delete whose redaction expired approval cards (`finish` in its answer): once the caller settled their saved
 * calls, the records are marked finished for that request, in the token's org.
 */
export const finishRecordsInternal = async (
  req: AuthenticatedServiceRequest,
  res: Response,
  next: NextFunction,
): Promise<void> => {
  try {
    const orgId = req.tokenPayload?.orgId as string | undefined;
    if (!orgId) throw new BadRequestError('Organization ID is required');
    const { recordIds, request } = req.body as {
      recordIds: string[];
      request: string;
    };
    await convRepo().finishRedaction(orgId, recordIds, request);
    res.status(HTTP_STATUS.OK).json({ finished: recordIds.length });
  } catch (error) {
    next(error);
  }
};

/**
 * The deleted-record sweep: a page of the records whose redaction a request left unfinished, or an older release
 * finished, in the token's org; it runs them again (`redactRecordsEverywhere`). With `finished`, the other requested
 * records: it takes back those asked for something that still exists.
 */
export const unfinishedRecordsInternal = async (
  req: AuthenticatedServiceRequest,
  res: Response,
  next: NextFunction,
): Promise<void> => {
  try {
    const orgId = req.tokenPayload?.orgId as string | undefined;
    if (!orgId) throw new BadRequestError('Organization ID is required');
    const { after, limit, finished } = req.body as {
      after?: string | null;
      limit?: number;
      finished?: boolean;
    };
    res
      .status(HTTP_STATUS.OK)
      .json(
        await convRepo().listUnfinishedRedactions(
          orgId,
          after ?? null,
          limit ?? UNFINISHED_RECORDS_MAX,
          { finished: finished === true },
        ),
      );
  } catch (error) {
    next(error);
  }
};

/**
 * The deleted-record sweep, in an org whose graph holds no record: which of these records a redaction was already asked
 * for (cited or only read), so their text is cleared again and no other record's is; `requests` gives each one's last
 * request. And which of them an unredacted citation still names (`cited`): redacting one of those empties the answers
 * that cite it.
 */
export const redactedRecordsInternal = async (
  req: AuthenticatedServiceRequest,
  res: Response,
  next: NextFunction,
): Promise<void> => {
  try {
    const orgId = req.tokenPayload?.orgId as string | undefined;
    if (!orgId) throw new BadRequestError('Organization ID is required');
    const { recordIds } = req.body as { recordIds: string[] };
    const requests = await convRepo().listRedactionRequests(orgId, recordIds);
    const redacted = requests.map((r) => r.recordId);
    const cited: string[] = [];
    let after: string | null = null;
    do {
      const page: { recordIds: string[]; next: string | null } =
        await convRepo().listCitedRecordIds(
          orgId,
          after,
          CITED_RECORDS_MAX,
          recordIds,
        );
      cited.push(...page.recordIds);
      after = page.next;
    } while (after !== null);
    res.status(HTTP_STATUS.OK).json({ redacted, requests, cited });
  } catch (error) {
    next(error);
  }
};

/**
 * The deleted-record sweep: these redactions were asked for something that still exists, so they are taken back in the
 * token's org, each only while no later request replaced the one the sweep read.
 */
export const withdrawRecordsInternal = async (
  req: AuthenticatedServiceRequest,
  res: Response,
  next: NextFunction,
): Promise<void> => {
  try {
    const orgId = req.tokenPayload?.orgId as string | undefined;
    if (!orgId) throw new BadRequestError('Organization ID is required');
    const { requests } = req.body as { requests: RedactionRequestRef[] };
    const withdrawn = await convRepo().withdrawRedactions(orgId, requests);
    res.status(HTTP_STATUS.OK).json({ withdrawn });
  } catch (error) {
    next(error);
  }
};

/** The deleted-record sweep: a page of the records the token's org's answers say their tools read. */
export const readRecordsInternal = async (
  req: AuthenticatedServiceRequest,
  res: Response,
  next: NextFunction,
): Promise<void> => {
  try {
    const orgId = req.tokenPayload?.orgId as string | undefined;
    if (!orgId) throw new BadRequestError('Organization ID is required');
    const { after, limit } = req.body as {
      after?: string | null;
      limit?: number;
    };
    res
      .status(HTTP_STATUS.OK)
      .json(
        await convRepo().listReadRecordIds(
          orgId,
          after ?? null,
          limit ?? READ_RECORD_ROWS_MAX,
        ),
      );
  } catch (error) {
    next(error);
  }
};

/**
 * The deleted-record sweep: a page of the records the token's org still holds text of. `citations` (the default):
 * those its unredacted citations name. `journal`: those its journal's record index names. `journalIndex`: indexes
 * the org's journal streams begun before the index and answers the records they name; `next` is non-null while such
 * streams remain (`after` is not read).
 */
export const citedRecordsInternal =
  (journal?: JournalRecords) =>
  async (
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const orgId = req.tokenPayload?.orgId as string | undefined;
      if (!orgId) throw new BadRequestError('Organization ID is required');
      const { after, limit, source } = req.body as {
        after?: string | null;
        limit?: number;
        source?: 'citations' | 'journal' | 'journalIndex';
      };
      const max = limit ?? CITED_RECORDS_MAX;
      let page: { recordIds: string[]; next: string | null };
      if (source === 'journal') {
        page = journal
          ? await journal.recordIds(orgId, after ?? null, max)
          : { recordIds: [], next: null };
      } else if (source === 'journalIndex') {
        const indexed = journal
          ? await journal.indexOlderStreams(
              orgId,
              Math.min(max, INDEX_STREAMS_MAX),
            )
          : { recordIds: [], more: false };
        page = {
          recordIds: indexed.recordIds,
          next: indexed.more ? JOURNAL_INDEX_MORE : null,
        };
      } else {
        page = await convRepo().listCitedRecordIds(orgId, after ?? null, max);
      }
      res.status(HTTP_STATUS.OK).json(page);
    } catch (error) {
      next(error);
    }
  };

/** `next` of a `journalIndex` page while older journal streams remain: any non-null value asks again. */
export const JOURNAL_INDEX_MORE = 'more';

export const streamAgentConversation = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
): ReturnType<typeof firstSendStream> =>
  firstSendStream(appConfig, deps, 'agent');

export const streamAgentConversationInternal = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
  keyValueStoreService?: KeyValueStoreService,
): ReturnType<typeof asInternal> =>
  asInternal(
    streamAgentConversation(appConfig, deps),
    appConfig,
    keyValueStoreService,
  );

export const addMessageStreamToAgentConversation = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
): ReturnType<typeof followUpStream> =>
  followUpStream(appConfig, deps, 'agent');

export const addMessageStreamToAgentConversationInternal = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
  keyValueStoreService?: KeyValueStoreService,
): ReturnType<typeof asInternal> =>
  asInternal(
    addMessageStreamToAgentConversation(appConfig, deps),
    appConfig,
    keyValueStoreService,
  );

export const regenerateAgentAnswers = (
  appConfig: AppConfig,
  deps: ConversationTurnDeps,
) =>
  catchAsync<AuthenticatedUserRequest>(async (req, res) => {
    if (await refuseIfDraining(res)) return;
    await regenerateAnswersInternal(appConfig, deps, req, res, {
      isAgentSession: true,
      lookup: (request, agentKey) => ({
        scope: { kind: 'agent', agentKey },
        editionFilter: editionKindOf(request, { agentKey }),
      }),
      buildAIEndpoint: (appConfig, agentKey) =>
        `${appConfig.aiBackend}/api/v1/agent/${encodeURIComponent(agentKey as string)}/chat/stream`,
    });
  });

/**
 * Agent-conversation counterpart of `cancelConversationStream`: forwards to
 * the SAME Python `/chat/cancel` endpoint (registry is keyed by `runId`
 * alone, not by which route created it).
 */
export const cancelAgentConversationStream =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const { runId } = req.body;
    try {
      const grantedId = conversationGrantOf(req).session._id;
      const aiResponse = await conversationExtensions().turns.cancelRun({
        req,
        appConfig,
        conversationId: String(grantedId),
        runId: runId as string,
      });
      if (aiResponse === null) {
        res.status(HTTP_STATUS.OK).json({ cancelled: false });
        return;
      }
      if (!aiResponse) {
        throw new InternalServerError('Failed to get response from AI service');
      }
      if (aiResponse.statusCode !== 200) {
        throw handleBackendError(
          aiResponse,
          'Cancel Agent Conversation Stream',
        );
      }
      res.status(HTTP_STATUS.OK).json(aiResponse.data);
    } catch (error: any) {
      const backendError = handleBackendError(
        error,
        'Cancel Agent Conversation Stream',
      );
      next(backendError);
    }
  };

export const getAllAgentConversations = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const startTime = Date.now();
  try {
    const userId = req.user?.userId;
    const orgId = req.user?.orgId;
    if (!userId || !orgId) {
      throw new BadRequestError('User ID and Organization ID are required');
    }
    const { conversationId, agentKey } = req.params;
    logger.debug('Fetching conversations', {
      requestId,
      message: 'Fetching conversations',
      userId,
      agentKey,
      conversationId: req.params.conversationId,
      queryParams: Object.keys(req.query),
    });

    const { skip, limit, page } = getPaginationParams(req);
    const ctx = conversationContextOf(req);
    const { part, queryConstraints } = await buildListQuery(req, {
      orgId,
      part: {
        scope: listScopeOf(req),
        // Sidebar / chat list: omit archived threads (archived view uses a dedicated route).
        archived: 'notTrue',
        // A Compare models branch is opened by its id, never listed.
        ...(conversationId !== undefined && { id: conversationId }),
      },
      formatSpecifiers: true,
    });
    const sortOptions = buildSortOptions(req) as Record<string, 1 | -1>;
    const page_ = { orgId, userId, sort: sortOptions, skip };

    const [{ rows, total: totalCount }, { rows: sharedWithMeConversations }] =
      await Promise.all([
        convRepo().listConversations({
          ...part,
          ...page_,
          limit: limit + 1,
          // The count is exact.
          countCap: 0,
          editionSelect: listViews().select(ctx),
        }),
        // Shared with me
        convRepo().listConversations({
          scope: sharedListScopeOf(req),
          archived: 'notTrue',
          ...(typeof req.query.status === 'string' && {
            status: req.query.status,
          }),
          ...page_,
          limit,
          editionSelect: listViews().select(ctx),
        }),
      ]);
    const conversations = rows.slice(0, limit);

    const views = await listViews().accessViews(ctx, [
      ...conversations,
      ...sharedWithMeConversations,
    ]);
    const decorate = await listViews().rowDecorator(ctx, [
      ...conversations,
      ...sharedWithMeConversations,
    ]);
    const processedConversations = conversations.map((conversation: any) =>
      decorate(
        addComputedFields(
          // A project member sees another user's project-visible chat here; who it was shared
          // with is the owner's business.
          listViews().redactRecipients(
            ctx,
            String(conversation.initiator) === String(userId)
              ? conversation
              : withoutSharedWith(conversation),
          ) as IAgentConversation,
          userId,
          views.get(String(conversation._id)),
        ),
      ),
    );
    const processedSharedWithMeConversations = await attachSharedBy(
      sharedWithMeConversations.map((sharedWithMeConversation: any) =>
        decorate(
          addComputedFields(
            withoutSharedWith(sharedWithMeConversation) as IAgentConversation,
            userId,
            views.get(String(sharedWithMeConversation._id)),
          ),
        ),
      ),
      orgId as string,
    );

    // Build response metadata
    const response = {
      conversations: processedConversations,
      sharedWithMeConversations: processedSharedWithMeConversations,
      pagination: {
        ...buildPaginationMetadata(totalCount, page, limit),
        hasNextPage: rows.length > limit,
      },
      filters: buildFiltersMetadata(queryConstraints, req.query),
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    };

    logger.debug('Successfully fetched conversations', {
      requestId,
      count: conversations.length,
      totalCount,
      duration: Date.now() - startTime,
    });

    res.status(200).json(response);
  } catch (error: any) {
    next(error);
  }
};

export const getAgentConversationById =
  (appConfig: AppConfig, checks: ViewerChecks = {}) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    const { conversationId, agentKey } = req.params;
    try {
      const { sortBy = 'createdAt', sortOrder = 'desc', ...query } = req.query;
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;

      logger.debug('Fetching conversation by ID', {
        requestId,
        conversationId,
        userId,
        timestamp: new Date().toISOString(),
      });
      // Get pagination parameters
      const { page, limit } = getPaginationParams(req);

      const grantedId = conversationGrantOf(req).session._id;

      // Build message filter
      const messageFilter = buildMessageFilter(req);

      // Get sort options for messages
      const messageSortOptions = buildMessageSortOptions(
        sortBy as string,
        sortOrder as string,
      );

      // Read before the rows, for the same reason as in getConversationById.
      const session = await convRepo().findDetail(
        { kind: 'agent', agentKey },
        String(grantedId),
        String(orgId),
        { editionFilter: editionKindOf(req, { agentKey }) },
      );

      if (!session) {
        throw new NotFoundError('Conversation not found');
      }

      const sessionId = session._id;
      const harness = await harnessSessionView(sessionId, session.orgId);

      // Only the rows the caller is given count, and fill the pages.
      const rowFilter =
        (await conversationExtensions().details.rowFilter?.(req, sessionId)) ??
        {};
      const totalMessages = await convRepo().countMessages(
        sessionId,
        String(orgId),
        { rowFilter },
      );

      const { skip, limit: effectiveLimit } = olderMessagesWindow(
        totalMessages,
        page,
        limit,
      );

      // A fork written before forks detached their copies names the original's runs (FORKFIX).
      const messages = await withForeignRunsDetached(
        { _id: sessionId, metadata: harness.metadata },
        String(orgId),
        await getMessages(sessionId, {
          orgId,
          skip,
          limit: effectiveLimit,
          total: totalMessages,
          populateCitations: true,
          filter: rowFilter,
        }),
      );

      // MEM-V2-CIT-3b: the page's answer citations are checked after it is served; the page never waits for them.
      void checkOnView(String(orgId), citationsOfMessages(messages));

      // A recipient may be on the conversation only through a share, so what the owner
      // created since sharing is granted as they read.
      const initiatorId = session.initiator ?? '';
      await conversationExtensions().content.viewed({
        appConfig,
        conversationId: sessionId,
        ownerId: initiatorId,
        earlierOwnerIds: earlierFileOwnersOf(session),
        viewerId: String(userId),
        orgId: String(orgId),
        page,
        messages,
        requestId,
      });

      const conversationWithMessages = attachMessages(
        session,
        messages,
        userId,
        {
          asStored: true,
        },
      );

      // Build conversation response using existing helper
      // Whose read it is, and whether the harness's citation check could be made (set by withViewerChecks).
      const viewerRead = {
        orgId: String(orgId),
        sessionId: sessionId,
        checkFailed: false,
      };
      const baseResponse = await withViewerChecks(
        buildConversationResponse(
          {
            ...conversationWithMessages,
            harnessVersion: harness.harnessVersion,
          },
          userId,
          {
            page,
            limit,
            skip,
            totalMessages,
            hasNextPage: skip > 0,
            hasPrevPage: skip + effectiveLimit < totalMessages,
          },
          conversationWithMessages?.messages || [],
          accessViewOf(req),
        ),
        req,
        checks,
        viewerRead,
      );

      // The recipient list is the owner's business: a viewer is told who shared
      // the chat, never who else can read it.
      const sharedResponse = await attachSharedByIfRecipient(
        initiatorId === String(userId)
          ? baseResponse
          : { ...baseResponse, sharedWith: undefined },
        orgId as unknown as string,
      );
      const conversationResponse =
        await conversationExtensions().details.decorate(
          req,
          { ...sharedResponse, rev: session.rev ?? 0 },
          messages,
          {
            users: defaultUsers,
            ownerId: conversationGrantOf(req).session.userId.toString(),
          },
        );
      // Hidden in stored order, then sorted as the client asked: a turn's tool rows follow their
      // answer, and `sortBy` must not separate them first.
      const seen: { recordAccessUnchecked?: true } = {};
      const shown = await redactPageForViewer(
        req,
        appConfig,
        {
          _id: sessionId,
          orgId: session.orgId,
          initiator: initiatorId,
        },
        conversationResponse.messages,
        messages,
        skip,
        totalMessages,
        rowOwnerOf(initiatorId),
        checks.citations?.checksRecords() === true,
        viewerRead.checkFailed,
        rowFilter,
        seen,
      );
      // A row the caller is given none of (the reader check's `absent`) is left out, not even shown as hidden.
      const redacted = withoutAbsent(
        conversationExtensions().details.afterReaderCheck(
          conversationResponse.messages,
          shown,
          { req, response: conversationResponse, stored: messages },
        ),
      );
      conversationResponse.messages = sortMessages(
        viewWriters(redacted, String(userId)) as unknown as IMessageDocument[],
        messageSortOptions as { field: keyof IMessage },
      ) as unknown as typeof redacted;

      // Build filters metadata using existing helper
      const filtersMetadata = buildFiltersMetadata(
        messageFilter,
        query,
        messageSortOptions,
      );

      const forkView = {
        _id: sessionId,
        orgId: session.orgId,
        metadata: session.metadata,
        agentKey: agentKey as string,
      };
      const [forkedFrom, forks] = await Promise.all([
        resolveForkOrigin(forkView, String(userId)),
        resolveForks(forkView, String(userId)),
      ]);

      // Prepare response using existing format
      const response = {
        conversation: {
          ...conversationResponse,
          ...(forkedFrom && { forkedFrom }),
          ...(forks.length > 0 && { forks }),
          ...scheduleOriginField(session.metadata),
          ...(seen.recordAccessUnchecked && { recordAccessUnchecked: true }),
        },
        filters: filtersMetadata,
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
          conversationId,
          messageCount: totalMessages,
        },
      };

      logger.debug('Conversation fetched successfully', {
        requestId,
        conversationId,
        duration: Date.now() - startTime,
      });

      res.status(200).json(response);
    } catch (error: any) {
      logger[logLevelFor(error)]('Error fetching conversation', {
        requestId,
        conversationId,
        error: error.message,
        stack: error.stack,
        duration: Date.now() - startTime,
      });

      next(error);
    }
  };

const deleteAgentConversationOf = async (
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
  erasures?: SessionErasureQueue<StoreSession>,
  stopper?: SessionRunStopperPort,
) => {
  const requestId = req.context?.requestId;
  const { conversationId, agentKey } = req.params;
  try {
    const userId = req.user?.userId;
    const orgId = req.user?.orgId;

    const conversation = await deleteAgentConversation(
      conversationGrantOf(req).session._id,
      agentKey as string,
      userId as string,
      orgId as string,
      erasures === undefined
        ? undefined
        : async (tx) => {
            await erasures.enqueue(
              {
                orgId: String(orgId),
                sessionId: String(conversationId),
                reason: 'user_delete',
                by: principalRefFor(String(userId)),
              },
              tx,
            );
          },
      () => deleteConversationArtifacts(appConfig, String(conversationId), req),
    );

    if (conversation) {
      await stopDeletedChatRun(
        stopper,
        String(orgId),
        String(conversationId),
        String(userId),
        requestId,
      );
      await conversationExtensions().events.conversationDeleted(
        req,
        conversationGrantOf(req),
      );
      await revokeDeletedConversationAccess(appConfig, conversation);
    }

    res.status(200).json({
      message: 'Conversation deleted successfully',
      conversation:
        conversation &&
        withDisplayTitle(
          conversationExtensions().views.viewRunFailures(
            withoutErasureMarker(withoutErrorStacks(conversation)),
            userId,
          ),
          conversation,
          String(userId),
        ),
    });
  } catch (error: any) {
    next(error);
  }
};

/** DELETE an agent conversation; as `deleteConversationByIdWith`, erasure is enqueued with the delete. */
export const deleteAgentConversationByIdWith =
  (
    appConfig: AppConfig,
    erasures?: SessionErasureQueue<StoreSession>,
    stopper?: SessionRunStopperPort,
  ) =>
  (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> =>
    deleteAgentConversationOf(appConfig, req, res, next, erasures, stopper);

export const deleteAgentConversationById = (
  appConfig: AppConfig,
): ReturnType<typeof deleteAgentConversationByIdWith> =>
  deleteAgentConversationByIdWith(appConfig);

export const archiveAgentConversation = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const startTime = Date.now();

  try {
    const { conversationId, agentKey } = req.params;
    const userId = req.user?.userId;

    logger.debug('Attempting to archive agent conversation', {
      requestId,
      message: 'Attempting to archive agent conversation',
      conversationId,
      agentKey,
      userId,
      timestamp: new Date().toISOString(),
    });

    const updated = await archiveGranted(
      req,
      { kind: 'agent', agentKey },
      'archive',
      {
        missing: 'Agent conversation not found',
        unchanged: 'Agent conversation already archived',
      },
    );

    logger.debug('Agent conversation archived successfully', {
      requestId,
      conversationId,
      duration: Date.now() - startTime,
    });

    res.status(HTTP_STATUS.OK).json({
      id: updated._id,
      status: 'archived',
      archivedBy: userId,
      archivedAt: updated.updatedAt,
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    });
  } catch (error: any) {
    next(error);
  }
};

export const unarchiveAgentConversation = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const startTime = Date.now();

  try {
    const { conversationId, agentKey } = req.params;
    const userId = req.user?.userId;

    logger.debug('Attempting to unarchive agent conversation', {
      requestId,
      message: 'Attempting to unarchive agent conversation',
      conversationId,
      agentKey,
      userId,
      timestamp: new Date().toISOString(),
    });

    const updated = await archiveGranted(
      req,
      { kind: 'agent', agentKey },
      'unarchive',
      {
        missing: 'Agent conversation not found',
        unchanged: 'Agent conversation is not archived',
      },
    );

    logger.debug('Agent conversation unarchived successfully', {
      requestId,
      conversationId,
      duration: Date.now() - startTime,
    });

    res.status(HTTP_STATUS.OK).json({
      id: updated._id,
      status: 'unarchived',
      unarchivedBy: userId,
      unarchivedAt: updated.updatedAt,
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    });
  } catch (error: any) {
    next(error);
  }
};

export const listAllArchivesAgentConversation =
  () =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    try {
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;
      const { agentKey } = req.params;

      logger.debug('Fetching all archived agent conversations', {
        requestId,
        userId,
        agentKey,
      });

      const { skip, limit, page } = getPaginationParams(req);
      const ctx = conversationContextOf(req);
      const editionState = listViews().archivedStateFilter(ctx);
      const { part, queryConstraints } = await buildListQuery(req, {
        orgId: String(orgId),
        part: {
          scope: listScopeOf(req),
          archived: 'only',
          ...(editionState !== undefined && { editionState }),
        },
        formatSpecifiers: true,
      });
      const sortOptions = buildSortOptions(req);

      const { rows: conversations, total: totalCount } =
        await convRepo().listConversations({
          ...part,
          orgId: String(orgId),
          userId: String(userId),
          sort: sortOptions as Record<string, 1 | -1>,
          skip,
          limit,
          countCap: 0,
          editionSelect: archiveSelect(ctx),
        });

      const views = await listViews().accessViews(ctx, conversations);
      // A shared agent chat lists here for its members too: who else is in it is its owner's to see, as on every list.
      const processedConversations = conversations.map((conversation: any) => ({
        ...listViews().redactRecipients(
          ctx,
          addComputedFields(
            conversation as IAgentConversation,
            userId,
            views.get(String(conversation._id)),
          ),
        ),
        archivedAt: conversation.updatedAt,
        archivedBy: conversation.archivedBy,
      }));

      logger.debug('Successfully fetched archived agent conversations', {
        requestId,
        count: conversations.length,
        totalCount,
        duration: Date.now() - startTime,
      });

      res.status(HTTP_STATUS.OK).json({
        conversations: processedConversations,
        pagination: buildPaginationMetadata(totalCount, page, limit),
        filters: buildFiltersMetadata(queryConstraints, req.query),
        summary: {
          totalArchived: totalCount,
          oldestArchive: processedConversations[0]?.archivedAt,
          newestArchive:
            processedConversations[processedConversations.length - 1]
              ?.archivedAt,
        },
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      });
    } catch (error: any) {
      next(error);
    }
  };

export const updateAgentConversationTitle = async (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => {
  const requestId = req.context?.requestId;
  const startTime = Date.now();
  try {
    const { conversationId, agentKey } = req.params;
    const userId = req.user?.userId;
    const orgId = req.user?.orgId;

    logger.debug('Attempting to update agent conversation title', {
      requestId,
      message: 'Attempting to update agent conversation title',
      conversationId,
      agentKey,
      userId,
      title: req.body.title,
      timestamp: new Date().toISOString(),
    });

    const title = req.body.title?.trim();
    if (!title) {
      throw new BadRequestError('Title is required and cannot be empty');
    }

    // Readers learn of a change by `rev`, a rename too.
    const conversation = await convRepo().renameSession(
      { kind: 'agent', agentKey },
      String(conversationGrantOf(req).session._id),
      String(orgId),
      title,
    );

    if (!conversation) {
      throw new NotFoundError('Agent conversation not found');
    }

    logger.debug('Agent conversation title updated successfully', {
      requestId,
      message: 'Agent conversation title updated successfully',
      conversationId,
      duration: Date.now() - startTime,
    });

    res.status(HTTP_STATUS.OK).json({
      conversation: {
        ...conversationExtensions().views.viewRunFailures(
          withoutErrorStacks(conversation),
          userId,
        ),
        title: conversation.title,
      },
      meta: {
        requestId,
        timestamp: new Date().toISOString(),
        duration: Date.now() - startTime,
      },
    });
  } catch (error: any) {
    next(error);
  }
};

export const updateAgentFeedbackWith =
  (runs?: FeedbackRuns) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    try {
      const { agentKey, conversationId, messageId } = req.params;
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;

      logger.debug('Attempting to update agent conversation feedback', {
        requestId,
        message: 'Attempting to update agent conversation feedback',
        conversationId,
        agentKey,
        userId,
        timestamp: new Date().toISOString(),
      });

      const feedbackArgs = {
        sessionId: String(conversationGrantOf(req).session._id),
        scope: { kind: 'agent' as const, agentKey },
        editionFilter: editionKindOf(req, { agentKey }),
        orgId: String(orgId),
        conversationId: conversationId!,
        messageId: messageId!,
        userId,
        body: req.body as FeedbackBody,
        userAgent: req.headers['user-agent'],
        runs,
        shown: (message: object) =>
          conversationExtensions().views.rowShownTo(req, message),
      };
      const { updatedConversation, feedbackEntry } = await inShortTransaction(
        (tx) => performFeedbackUpdate({ ...feedbackArgs, tx }),
      );

      logger.debug('Agent feedback updated successfully', {
        requestId,
        conversationId,
        messageId,
        duration: Date.now() - startTime,
      });

      const response = {
        conversationId: updatedConversation._id,
        messageId,
        feedback: feedbackEntry,
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      };

      res.status(200).json(response);
    } catch (error: any) {
      next(error);
    }
  };

export const updateAgentFeedback = updateAgentFeedbackWith();

/**
 * GET /api/v1/agents/conversations/show/archives
 * Returns archived agent conversations for the current user, grouped by agentKey.
 *
 * Supports agent-level pagination via `agentPage` and `agentLimit` query params
 * (defaults: page 1, limit {@link AGENT_ARCHIVES_INITIAL_AGENT_LIMIT}).
 *
 * Each group contains the first {@link AGENT_ARCHIVES_INITIAL_CHAT_LIMIT} conversations plus
 * a totalCount so the frontend can render a "More Chats" affordance without extra round-trips.
 *
 * Conversations whose agent instance is soft-deleted in the AI backend are omitted
 * (Mongo `agentKey` not in the user's deleted-agent list from the AI backend).
 */
export const listAllAgentsArchivedConversationsGrouped =
  (appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const requestId = req.context?.requestId;
    const startTime = Date.now();
    try {
      const userId = req.user?.userId;
      const orgId = req.user?.orgId;

      if (!userId || !orgId) {
        throw new BadRequestError('User ID and Organization ID are required');
      }

      const deletedAgentKeys = await fetchDeletedAgentKeysForUser(
        appConfig,
        req,
      );

      // Agent-level pagination params
      const agentPage = Math.max(
        1,
        parseInt(req.query.agentPage as string, 10) || 1,
      );
      const agentLimit = Math.min(
        100,
        Math.max(
          1,
          parseInt(req.query.agentLimit as string, 10) ||
            AGENT_ARCHIVES_INITIAL_AGENT_LIMIT,
        ),
      );
      const agentSkip = (agentPage - 1) * agentLimit;

      logger.debug('Fetching all agents archived conversations (grouped)', {
        requestId,
        userId,
        agentPage,
        agentLimit,
      });

      // No agentKey on this route, which the shared access filter requires, so it stays owner-only.
      const ctx = conversationContextOf(req);
      const editionState = listViews().archivedStateFilter(ctx);
      const editionClause = listViews().ownArchivedClause(ctx);
      const { groups: rawGroups, totalAgents: totalAgentCount } =
        await convRepo().listArchivedAgentGroups({
          orgId: String(orgId),
          userId: String(userId),
          deletedAgentKeys,
          agentSkip,
          agentLimit,
          chatsPerAgent: AGENT_ARCHIVES_INITIAL_CHAT_LIMIT,
          ...(editionState !== undefined && { editionState }),
          ...(editionClause !== undefined && { editionClause }),
          rowFields: conversationExtensions().archives.rowFields(ctx),
          editionFieldsShown: ctx.extended === true,
        });

      // Apply computed fields (isOwner, accessLevel) to sliced conversations
      const groups = rawGroups.map((g: any) => ({
        agentKey: g.agentKey,
        conversations: g.conversations.map((c: any) => ({
          ...addComputedFields(c as IAgentConversation, userId),
          archivedAt: c.updatedAt,
          archivedBy: c.archivedBy,
        })),
        pagination: buildPaginationMetadata(
          g.totalCount,
          1,
          AGENT_ARCHIVES_INITIAL_CHAT_LIMIT,
        ),
      }));

      logger.debug(
        'Successfully fetched grouped archived agent conversations',
        {
          requestId,
          agentGroupCount: groups.length,
          totalAgentCount,
          duration: Date.now() - startTime,
        },
      );

      res.status(HTTP_STATUS.OK).json({
        groups,
        agentPagination: {
          page: agentPage,
          limit: agentLimit,
          totalCount: totalAgentCount,
          totalPages: Math.ceil(totalAgentCount / agentLimit),
          hasNextPage: agentPage * agentLimit < totalAgentCount,
          hasPrevPage: agentPage > 1,
        },
        meta: {
          requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - startTime,
        },
      });
    } catch (error: any) {
      next(error);
    }
  };
