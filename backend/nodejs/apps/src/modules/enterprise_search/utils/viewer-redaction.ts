/**
 * A chat answer is shown only while its reader can still read every record it
 * used (citations, attachments, reference data, applied filters). If any one is
 * out of reach, the WHOLE answer (text, reasoning, citations, follow-up
 * suggestions, tool steps and results) is replaced by a marker, for the owner
 * and for shared viewers alike: a blended answer cannot be cut sentence by
 * sentence. The user's own question stays. If the access check cannot answer,
 * the answers that name records are hidden with a different reason, so an
 * outage reads as temporary. Answers that name no record are left as stored,
 * except another user's answers while the check cannot answer: those are hidden
 * as unconfirmed too, since free text can quote a record it never cited.
 * The viewer's own answer that names no source at all is judged by the records
 * its run read (`readUnshown`). Known limit: a record an answer used but did not
 * cite, beside a source it names, is not detected on the viewer's own answer.
 *
 * A reader whose token is limited to some knowledge is held closer: an answer
 * is judged by everything its run read, their own included, and one that names
 * no source is hidden, since nothing says it came from inside the limit. Only
 * answers asked for with the same limit are read as a session reads them.
 *
 * A shared conversation or search is also rendered for the person looking at
 * it: every structured reference to a record the viewer cannot read (citation,
 * attachment, reference data, applied filter, search hit) in another user's
 * messages loses its id, name, link and text and shows as a placeholder.
 * A saved search of the viewer's own passes through.
 *
 * Another user's answers and tool rows never show a viewer their reasoning,
 * tool steps or tool results, even when the answer is shown: those can name
 * records the answer never cited, and carry no record ids to check them by.
 * Only the answer text of the activity transcript reaches them, never what the
 * model wrote between its steps. In a shared conversation a message belongs to
 * who sent it (`messageActor`): a collaborator keeps the steps of their own turns.
 * What else of another user's row a viewer is kept from is the conversation
 * views' `viewOthersRow`, given the row as this view leaves it (by default nothing
 * more); any steps it gives back are cut again.
 */
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { copiedWithChat } from '../../../libs/repositories/conversation/chat-files';
import { opensWithThreadText } from '../../../libs/utils/thread-text';
import { mapWithConcurrency } from '../../../libs/utils/concurrency.util';
import { opensTurnText } from '../../../libs/utils/turn-openers';
import { appliedFiltersFor } from '../../../libs/utils/applied-filters';
import type { ConnectionLimit } from '../../../libs/utils/connection-limit';
import { withheldCitation } from '../../agent-harness/projection/citation-access';
import { sharedNotFound } from '../../agent-harness/projection/audiences';
import {
  LIVE_RECORD_ID_PREFIX,
  type CheckedSource,
} from '../../agent-harness/projection/citation-source';
import {
  madeWithin,
  parseSourcesRead,
  readAsAgent,
  readByAsker,
} from '../../agent-harness/domain/sources-read';
import { CopyUncheckedError } from '../../agent-harness/domain/errors';
import {
  ACCOUNTED_TOOLS,
  parseTurnLabel,
} from '../../agent-harness/domain/turn-labels';
import {
  joinSourcesGiven,
  listsAllGiven,
  namedByLabelAlone,
  parseSourcesGiven,
  sourcesGivenToOthers,
  withPicksClosed,
  type SourcesGiven,
} from '../../agent-harness/domain/sources-given';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { Logger } from '../../../libs/services/logger.service';
import {
  apiStoredRecords,
  ownPageLink,
  PROVENANCE_FIELDS,
} from './internal-record-fields';
import {
  accessCheckBreakers,
  CheckOutcome,
  timeoutOutcome,
} from './access-check-breaker';
import {
  knowledgeLimitOf,
  type KnowledgeLimitClaim,
} from '../../../libs/context/request-context';
import type { AppConfig } from '../../tokens_manager/config/config';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { LabelledAnswerRow } from '../../../libs/repositories/conversation/types';
import { isValidId } from '../../../libs/repositories/ids';
import { isTakenInput } from './finished-replies';
import { isCutOffAnswer } from './cut-off-answer';
import { namedByAsker } from '../../../libs/utils/applied-filters';
import { writerOf } from '../../../libs/repositories/conversation/chat-files';
import {
  notedAuthorOf,
  PART_AUTHOR_FIELD,
} from '../../agent-harness/domain/memory-parts';
import { withoutRemovedNotes } from '../../../libs/repositories/conversation/record-redaction';
import { conversationExtensions } from '../services/conversation/conversation-extensions';
import {
  cardStubsOf,
  holdsSteps,
  idOf as idOfValue,
  isWithheld,
  othersTextPart,
  readAsServiceAgent,
  readerView,
  rowAuthorOf,
  unlabelledAnswers,
  withheldCardAnswer,
  withoutAbsent,
  withoutWaitingLine,
  type ReaderSession,
} from '../services/conversation/privacy/visibility';
import {
  answerChoiceRecordIds,
  withReadableAnswerChoices,
  withoutAnswerChoices,
} from '../../../libs/utils/answer-choices';
import {
  answersACard,
  type CardOptionAccess,
  cardOptionRecordIds,
  hiddenCardReply,
  isCardReply,
  recordOptionsReadableBy,
  rowsBefore,
  readableCardReply,
  withReadableCardOptions,
} from '../../../libs/utils/card-options-access';

const logger = Logger.getInstance({ service: 'Viewer Redaction' });

export const REDACTED = { redacted: true, reason: 'no_access' } as const;
/** Marker on an answer hidden because a record it used is no longer readable. */
export const ANSWER_LOST = {
  redacted: true,
  reason: 'no_longer_accessible',
} as const;
/** Marker on the viewer's own answer hidden only because records it used were deleted. */
export const ANSWER_DELETED = { redacted: true, reason: 'deleted' } as const;
/** Marker on an answer hidden because the access check could not answer. */
export const ANSWER_UNCONFIRMED = {
  redacted: true,
  reason: 'access_check_unavailable',
} as const;
/**
 * Marker on someone else's answer whose run used something nothing names (a connector's or an MCP server's result, code
 * whose service did not say what it was given): no check can tell who may read it, now or later.
 */
export const ANSWER_UNNAMED = {
  redacted: true,
  reason: 'sources_not_known',
} as const;
const ANSWER_LOST_TEXT =
  "This answer is hidden because it used a source you don't have access to, for example a connector or file whose sharing was changed. Ask your admin if you need it.";
const ANSWER_UNNAMED_TEXT =
  "Not everyone in this chat can see this answer, because its sources aren't known. Ask the question yourself to get an answer from what you can open.";
/** On the reader's own card in a turn that holds such an answer of someone else's: they are not who that text names. */
const OWN_STEP_UNNAMED_TEXT =
  "This step is hidden because the sources of an answer in the same turn aren't known.";
const ANSWER_DELETED_TEXT =
  "You can't see this answer. A source it used was deleted.";
const SEARCH_OUTSIDE_LIMIT_TEXT =
  "This search is hidden because this token can't reach everything it found.";
const ANSWER_UNCONFIRMED_TEXT =
  "We couldn't check your access to the sources this answer used, so it's hidden for now. Try again in a moment.";
// One request asks for every record id of a read, up to this many: the query service resolves the
// reader and their grants once and splits the ids itself.
export const ACCESS_CHECK_BATCH = 10_000;
/** How long a read's access check takes at most where the caller names no time. */
const ACCESS_CHECK_TIMEOUT_MS = 15_000;
// Addresses are looked up one by one, so a request carries fewer of them.
export const ACCESS_CHECK_URL_BATCH = 500;
// Calls one read keeps in flight: its chunks are checked side by side, but no read takes more of
// the query service's single worker than this.
const ACCESS_CHECK_PARALLEL = 4;
// When the service gives no `validUntil`, an answer is relied on this long at most.
const ACCESS_ANSWER_TTL_MS = 30_000;
// How much sooner than the read's deadline a provenance ask asks the query service to answer.
export const PROVENANCE_REPLY_MARGIN_MS = 250;
// The longest answer time the query service accepts (its access check's own budget).
const PROVENANCE_ANSWER_MAX_MS = 5000;
/** `metadata.origin` of a citation that is a web page found by web search. */
const WEB_SEARCH_ORIGIN = 'WEB_SEARCH';
/** `metadata.origin` of a file of a public repository a run fetched: stored as a web page is. */
const REPOSITORY_ORIGIN = 'REPOSITORY';

/** The read's one deadline passed before every chunk of its check, or a turn it reads from the store, answered. */
class AccessCheckDeadline extends Error {
  constructor() {
    super('the read ran past its deadline');
    this.name = 'AccessCheckDeadline';
  }
}

/** The query service answered that the check is unavailable (503): it ran out of its own budget, or its graph failed. */
class AccessCheckUnavailable extends Error {
  constructor() {
    super('record access returned 503');
    this.name = 'AccessCheckUnavailable';
  }
}

/** The query service refused this request (a 4xx): about this reader or request, not the service's health. */
class AccessCheckRefused extends Error {
  constructor(status: number) {
    super(`record access returned ${String(status)}`);
    this.name = 'AccessCheckRefused';
  }
}

const isTimeout = (error: unknown): boolean => {
  const name = (error as { name?: unknown } | null)?.name;
  return (
    error instanceof AccessCheckDeadline ||
    name === 'TimeoutError' ||
    name === 'AbortError'
  );
};

/** `fn` over `items`, at most `limit` at a time, in order; the first failure fails it, and nothing more starts. */
const inParallel = async <T, R>(
  items: T[],
  limit: number,
  fn: (item: T) => Promise<R>,
): Promise<R[]> => {
  const results = new Array<R>(items.length);
  let next = 0;
  let failed = false;
  const worker = async (): Promise<void> => {
    while (!failed && next < items.length) {
      const index = next++;
      try {
        results[index] = await fn(items[index] as T);
      } catch (error) {
        failed = true;
        throw error;
      }
    }
  };
  await Promise.all(
    Array.from({ length: Math.min(limit, items.length) }, worker),
  );
  return results;
};

/**
 * Calls `fire` once `Date.now()` has reached `deadline` (epoch ms); returns what cancels it. A timer can fire a
 * millisecond before `Date.now()` reaches its mark (the two read different clocks), and a read that gave up then
 * would let the next read of the same deadline ask once more: it is armed again for what is left.
 */
const whenPassed = (deadline: number, fire: () => void): (() => void) => {
  let timer: NodeJS.Timeout | undefined;
  const arm = (): void => {
    timer = setTimeout(
      () => {
        if (Date.now() >= deadline) fire();
        else arm();
      },
      // Node runs a delay past 2^31 - 1 ms after 1 ms: a far deadline would re-arm every millisecond.
      Math.min(2 ** 31 - 1, Math.max(0, deadline - Date.now())),
    );
  };
  arm();
  return () => {
    clearTimeout(timer);
  };
};

/**
 * `work`, or `AccessCheckDeadline` once `deadline` (epoch ms) has passed, whichever comes first. A store read is held
 * to it too: one that is not connected holds a read until its own timeout (Mongoose's, 10 s), far past any read's.
 */
export const beforeDeadline = async <T>(
  deadline: number,
  work: Promise<T>,
): Promise<T> => {
  let cancel = (): void => {};
  const expired = new Promise<never>((_resolve, reject) => {
    cancel = whenPassed(deadline, () => {
      reject(new AccessCheckDeadline());
    });
  });
  try {
    return await Promise.race([work, expired]);
  } finally {
    cancel();
  }
};

/** `ask`'s answer by `deadline`; once that has passed it is not asked at all. */
const askBefore = async <T>(
  deadline: number,
  ask: () => Promise<T>,
): Promise<T> => {
  if (Date.now() >= deadline) throw new AccessCheckDeadline();
  return beforeDeadline(deadline, ask());
};

export { connectionLimitOf } from '../../../libs/utils/connection-limit';

/**
 * `connectionLimit`: the limit of the connected app the viewer reads through, `null` for none (a session, or an
 * app given no limit). Left unset, the limit is unknown and no provenance is asked for: a folder trail could name
 * folders outside it.
 */
export type Viewer = {
  userId: string;
  orgId: string;
  connectionLimit?: ConnectionLimit | null;
  /** Ask for what this agent reads its knowledge as now, not for the viewer (`readableAsAgents`). */
  asAgent?: string;
};

export const viewerOf = (
  userId: unknown,
  orgId: unknown,
  connectionLimit?: ConnectionLimit | null,
): Viewer => ({
  userId: String(userId),
  orgId: String(orgId),
  ...(connectionLimit !== undefined && { connectionLimit }),
});

/**
 * What the query service said about records and addresses. Kept across the
 * checks of one request (pass the same value again) so nothing is asked twice.
 */
export interface Readable {
  ids: Set<string>;
  urls: Set<string>;
  /** Addresses no record is stored at (a public web page): not a record to lose. */
  unmatched: Set<string>;
  /** Everything already put to the query service, as `i:<id>` and `u:<address>`. */
  asked: Set<string>;
  /** The check could not answer: what was not asked before is unknown, not a verdict. */
  failed?: boolean;
  /** Each readable id's current name. */
  names: Map<string, string>;
  /** Asked ids whose record is deleted or gone: not readable, and said apart from the forbidden ones. */
  deleted?: Set<string>;
  /** Asked ids the reader can't open that are published to them now: they count for the reader's own answers alone. */
  published?: Set<string>;
  /** Asked ids the reader can't open of which it could not be read whether they are published to them. */
  publishedUnread?: Set<string>;
  /** Epoch milliseconds: the soonest any answer settled here may change. */
  validUntil?: number;
  /** Epoch milliseconds: the read's one deadline. Past it nothing more is asked, and what is left stays unknown. */
  deadline?: number;
  /** What the answers of each chat read so far name by their label alone, up to the place read (`namedByLabelsOf`). */
  namedByLabels?: LabelsOfChats;
  /** Where the rows of this read are, by row id, where the rows themselves don't say. */
  places?: ReadonlyMap<string, { sessionId: string; seq: number }>;
  /** Put to the query service in this read without an answer: not asked again, and still unknown. */
  unsettled?: Set<string>;
  /** Rows left unconfirmed with every question about them answered: asked again, they are no clearer. */
  unconfirmable?: Set<string>;
  /** The answers whose label let the reader have them once their steps and list were held against it (`labelMayLack`). */
  heldAgainstSteps?: ReadonlySet<string>;
  /** The rows' steps as stored, by row id, where the rows read were already shaped for the reader. */
  storedSteps?: ReadonlyMap<string, ViewerMessage['parts']>;
  /** Nothing is put to the query service in this read: what it has not settled stays unknown. Its reader is no one. */
  askNoOne?: true;
  /**
   * Display provenance of readable records (source dates, folder trail, Author, Last modified by), as the query
   * service worked it out for this viewer in the same reader-checked call. Never stored.
   */
  provenance: Map<string, Provenance>;
  /** Records whose provenance was already put to the query service. */
  provenanceAsked: Set<string>;
  /** What each service agent, by key, can open now of what its runs read (`readableAsAgents`). */
  asAgents?: Map<string, Readable>;
  /** What the check of its label (`labelVerdicts`) said of an answer already asked about in this read, by its id. */
  byLabel?: Map<string, HiddenMarker | null>;
  /**
   * The store gave no answer to something this read asked: a run's journal, the chats an answer's memories were learned
   * in, or the rows before those read. Or no time was left to ask about the records those memories came from. What that
   * left hidden may be shown later.
   */
  storeUnread?: true;
  /** The answers of others that may rest on a memory nothing names (`MemoryDoubt`), by id; '' for one asked and in no doubt. */
  memoryDoubts?: Map<string, MemoryDoubt | ''>;
  /** The questions, by id, stored with what their Slack thread says that may be another person's: later answers were given those words. */
  othersThreads?: Set<string>;
  /** Put to the query service in this read and not answered yet: a check running beside it waits for that answer. */
  pending?: Map<string, Promise<Readable>>;
  /**
   * Records a card option shown to the reader names that this read's check got no answer for: their options are
   * hidden, and the response says some could not be checked (`recordAccessUnchecked`). Never sent anywhere.
   */
  uncheckedCardRecords?: Set<string>;
}

/**
 * Whether a read hid card options because the access check got no answer for them, and if so the one log line of its
 * response. The response then carries `recordAccessUnchecked: true` and nothing else about them: a refused option
 * looks the same as one never shown.
 */
export const cardAccessUnchecked = (
  known: Readable,
  ids: { requestId?: string; conversationId?: string } = {},
): boolean => {
  const count = known.uncheckedCardRecords?.size ?? 0;
  if (count === 0) return false;
  logger.warn('card_options.access_unchecked', {
    unchecked_count: count,
    ...(ids.requestId !== undefined && { request_id: ids.requestId }),
    ...(ids.conversationId !== undefined && {
      conversation_id: ids.conversationId,
    }),
  });
  return true;
};

/** What a result's metadata gains when it is read: worked out per viewer, never stored. */
export type Provenance = Record<string, unknown>;
export { PROVENANCE_FIELDS };

/** `meta` without the per-viewer provenance keys, for storing a hit or citation. */
export const withoutProvenance = <T extends Record<string, unknown>>(
  meta: T,
): T => {
  const dropped: ReadonlySet<string> = new Set(PROVENANCE_FIELDS);
  return Object.fromEntries(
    Object.entries(meta).filter(([key]) => !dropped.has(key)),
  ) as T;
};

const isPlainObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === 'object' && v !== null && !Array.isArray(v);

export const newReadable = (): Readable => ({
  ids: new Set(),
  urls: new Set(),
  unmatched: new Set(),
  asked: new Set(),
  names: new Map(),
  deleted: new Set(),
  published: new Set(),
  publishedUnread: new Set(),
  provenance: new Map(),
  provenanceAsked: new Set(),
});

const isStringList = (value: unknown): value is string[] =>
  Array.isArray(value) && value.every((v) => typeof v === 'string');

const isNameMap = (value: unknown): value is Record<string, string> =>
  typeof value === 'object' &&
  value !== null &&
  !Array.isArray(value) &&
  Object.values(value).every((v) => typeof v === 'string');

interface AccessAnswer {
  accessible: string[];
  accessibleUrls: string[];
  unmatchedUrls: string[];
  names: Record<string, string>;
  deleted: string[];
  published: string[];
  publishedUnread: string[];
  validUntil?: number;
  /** Display provenance the query service answered for the records it found readable, when asked for. */
  provenance: Record<string, Provenance>;
}

/** One chunk of a read's check, given only what is left of the read's deadline. */
const askAccess = async (
  appConfig: AppConfig,
  token: string,
  chunk: {
    recordIds: string[];
    webUrls: string[];
    knowledgeLimit?: KnowledgeLimitClaim;
    include?: ['provenance'];
    connectionLimit?: ConnectionLimit;
    agentKey?: string;
    includePlaceholders?: true;
  },
  deadline: number,
): Promise<AccessAnswer> => {
  const left = deadline - Date.now();
  if (left <= 0) throw new AccessCheckDeadline();
  // A provenance ask tells the query service when to answer by, with room for the reply to arrive: past that it
  // answers without provenance rather than not at all.
  const answerWithinMs =
    chunk.include !== undefined ? left - PROVENANCE_REPLY_MARGIN_MS : undefined;
  if (answerWithinMs !== undefined && answerWithinMs <= 0)
    throw new AccessCheckDeadline();
  const response = await new AIServiceCommand<{
    accessible?: string[];
    accessibleUrls?: string[];
    unmatchedUrls?: string[];
    names?: Record<string, string>;
    deleted?: string[];
    published?: string[];
    publishedUnread?: string[];
    validUntil?: number;
    provenance?: unknown;
    agentKey?: unknown;
  }>({
    uri: `${appConfig.aiBackend}/api/v1/chat/records/access`,
    method: HttpMethod.POST,
    headers: {
      Authorization: `Bearer ${token}`,
      'Content-Type': 'application/json',
    },
    body:
      answerWithinMs === undefined
        ? chunk
        : {
            ...chunk,
            answerWithinMs: Math.min(
              Math.floor(answerWithinMs),
              PROVENANCE_ANSWER_MAX_MS,
            ),
          },
    timeoutMs: left,
  }).execute();
  if (response.statusCode === 503) throw new AccessCheckUnavailable();
  if (response.statusCode >= 400 && response.statusCode < 500)
    throw new AccessCheckRefused(response.statusCode);
  if (response.statusCode !== 200) {
    throw new Error(`record access returned ${String(response.statusCode)}`);
  }
  // A service that knows no agents answers for the viewer: no answer for the agent.
  if (
    chunk.agentKey !== undefined &&
    response.data?.agentKey !== chunk.agentKey
  )
    throw new Error('record access did not answer for the agent');
  const accessible: unknown = response.data?.accessible ?? [];
  const accessibleUrls: unknown = response.data?.accessibleUrls ?? [];
  // Node and the query service ship in one image, so this is not version skew in practice; a
  // service that omits `unmatchedUrls` reads as no unmatched address, so a web link counts as a
  // record and the answer is hidden (fails closed, never shown).
  const unmatchedUrls: unknown = response.data?.unmatchedUrls ?? [];
  const names: unknown = response.data?.names ?? {};
  // An older service says nothing about deleted records: none is said apart.
  const deleted: unknown = response.data?.deleted ?? [];
  const published: unknown = response.data?.published ?? [];
  const publishedUnread: unknown = response.data?.publishedUnread ?? [];
  const validUntil: unknown = response.data?.validUntil;
  // Only lists of strings: a string is read per character, String(['id']) is 'id'.
  if (
    !isStringList(accessible) ||
    !isStringList(accessibleUrls) ||
    !isStringList(unmatchedUrls) ||
    !isNameMap(names) ||
    !isStringList(deleted) ||
    !isStringList(published) ||
    !isStringList(publishedUnread) ||
    (validUntil !== undefined &&
      (typeof validUntil !== 'number' || !Number.isFinite(validUntil)))
  ) {
    throw new Error('record access returned a malformed body');
  }
  // Display data only: a malformed answer gives none, never fails the check.
  const rawProvenance: unknown = response.data?.provenance;
  const provenance: Record<string, Provenance> = {};
  if (chunk.include !== undefined && isPlainObject(rawProvenance)) {
    for (const [id, entry] of Object.entries(rawProvenance))
      if (isPlainObject(entry)) provenance[id] = entry;
  }
  return {
    accessible,
    accessibleUrls,
    unmatchedUrls,
    names,
    deleted,
    published,
    publishedUnread,
    ...(validUntil !== undefined && { validUntil }),
    provenance,
  };
};

/**
 * Record ids and record addresses the viewer may read, each readable id with its
 * current name, from the query service's `check_access`: one request for up to
 * `ACCESS_CHECK_BATCH` ids (and `ACCESS_CHECK_URL_BATCH` addresses), more four at a
 * time, asking only what `known` has not already settled (and adding the answer to
 * it), with the ids that are deleted said apart and how long the answers hold.
 * `timeoutMs` is one deadline for the whole read, never one per query. Fails closed:
 * an error, the deadline, or the viewer's org's breaker (`accessCheckBreakers`) leaves the new ones
 * unknown, which nothing treats as readable.
 *
 * With `provenance`, this is a display pass, never a verdict: run only after the
 * read's verdicts are settled, on a copy of what they settled (`withShownProvenance`).
 * Its calls ask for the provenance of the records they find readable; a record
 * `known` settled as readable but whose provenance was not asked goes through the
 * call again for it, and the query service answers provenance only if it is still
 * readable. It asks only while the breaker is closed and never records on it, and
 * the query service answers by the read's deadline less a margin, without
 * provenance if that is all the time allows. A failed or slow pass leaves
 * provenance out. A record settled as unreadable is not asked.
 *
 * With `placeholders`, a placeholder folder the viewer may browse counts as readable (what a
 * source picker offers); `known` must then not be shared with a check made without it.
 *
 * With `display` alone the answers are verdicts, but the breaker is treated the same way: for a check repeated on a
 * timer, whose failures must not hide what others read.
 */
export const readableRecordIds = async (
  appConfig: AppConfig,
  viewer: Viewer,
  recordIds: string[],
  webUrls: string[] = [],
  known: Readable = newReadable(),
  timeoutMs = ACCESS_CHECK_TIMEOUT_MS,
  opts: { provenance?: boolean; display?: boolean } = {},
  placeholders = false,
): Promise<Readable> => {
  // Checks of one read run side by side (a page's own and the rows before it): an id one of them is asking already
  // is not asked again; the other waits for its answer, but no longer than its own deadline.
  const deadline = Math.min(
    Date.now() + timeoutMs,
    known.deadline ?? Number.POSITIVE_INFINITY,
  );
  const pending = known.pending ?? new Map<string, Promise<Readable>>();
  known.pending = pending;
  const keys = [
    ...recordIds.filter(Boolean).map((i) => `i:${i}`),
    ...webUrls.filter(Boolean).map((u) => `u:${u}`),
  ];
  const waits = [
    ...new Set(
      keys.flatMap((k) => {
        const asking = pending.get(k);
        return asking === undefined ? [] : [asking];
      }),
    ),
  ];
  const notPending = keys.filter((k) => !pending.has(k));
  const mine = notPending.filter(
    (k) => !known.asked.has(k) && known.unsettled?.has(k) !== true,
  );
  const asking = askReadable(
    appConfig,
    viewer,
    notPending.filter((k) => k.startsWith('i:')).map((k) => k.slice(2)),
    notPending.filter((k) => k.startsWith('u:')).map((k) => k.slice(2)),
    known,
    timeoutMs,
    opts,
    placeholders,
  );
  for (const k of mine) pending.set(k, asking);
  try {
    const out = await asking;
    if (waits.length === 0) return out;
    if (!(await settledBy(Promise.all(waits), deadline))) {
      // What the other check still asks is unknown to this call, which nothing treats as readable.
      return { ...known, failed: true };
    }
    return {
      ...known,
      failed: out.failed === true || keys.some((k) => known.unsettled?.has(k)),
    };
  } finally {
    for (const k of mine) if (pending.get(k) === asking) pending.delete(k);
  }
};

/** Whether `work` settled by `deadline`; it keeps running either way. */
const settledBy = async (
  work: Promise<unknown>,
  deadline: number,
): Promise<boolean> => {
  if (!Number.isFinite(deadline)) return work.then(() => true);
  let cancel = (): void => {};
  const late = new Promise<false>((resolve) => {
    cancel = whenPassed(deadline, () => {
      resolve(false);
    });
  });
  try {
    return await Promise.race([work.then(() => true as const), late]);
  } finally {
    cancel();
  }
};

const askReadable = async (
  appConfig: AppConfig,
  viewer: Viewer,
  recordIds: string[],
  webUrls: string[],
  known: Readable,
  timeoutMs: number,
  opts: { provenance?: boolean; display?: boolean },
  placeholders: boolean,
): Promise<Readable> => {
  const unsettled = known.unsettled ?? new Set<string>();
  known.unsettled = unsettled;
  const wantedIds = [...new Set(recordIds.filter(Boolean))];
  const wanted = [
    ...wantedIds.map((i) => `i:${i}`),
    ...[...new Set(webUrls.filter(Boolean))].map((u) => `u:${u}`),
  ];
  const fresh = wanted.filter((k) => !known.asked.has(k) && !unsettled.has(k));
  const ids = fresh.filter((k) => k.startsWith('i:')).map((k) => k.slice(2));
  const urls = fresh.filter((k) => k.startsWith('u:')).map((k) => k.slice(2));
  // Settled readable earlier, provenance never asked: asked again for provenance only.
  const provenanceOnly =
    opts.provenance === true
      ? wantedIds.filter(
          (i) =>
            known.asked.has(`i:${i}`) &&
            known.ids.has(i) &&
            !known.provenanceAsked.has(i),
        )
      : [];
  if (ids.length === 0 && urls.length === 0 && provenanceOnly.length === 0) {
    return { ...known, failed: wanted.some((k) => unsettled.has(k)) };
  }
  /** What this read leaves unknown: never asked again in it, so it can't wait out a second deadline. */
  const giveUp = (): Readable => {
    for (const k of fresh) unsettled.add(k);
    return { ...known, failed: true };
  };
  const deadline = Math.min(
    Date.now() + timeoutMs,
    known.deadline ?? Number.POSITIVE_INFINITY,
  );
  if (known.askNoOne === true || deadline <= Date.now()) return giveUp();
  const display = opts.provenance === true || opts.display === true;
  const breaker = accessCheckBreakers.for(viewer.orgId);
  if (display && !breaker.isClosed()) return giveUp();
  const ticket = display ? undefined : breaker.allow();
  if (!display && ticket === undefined) {
    logger.debug(
      'Viewer access check not asked while it keeps failing; redacting every source',
    );
    return giveUp();
  }
  let outcome: CheckOutcome = 'failed';
  let leftAtSend = 0;
  const askIds = [...ids, ...provenanceOnly];
  try {
    const token = new AuthTokenService(
      appConfig.jwtSecret,
      appConfig.scopedJwtSecret,
    ).generateScopedToken(
      {
        userId: viewer.userId,
        orgId: viewer.orgId,
        scopes: [TokenScopes.CONVERSATION_PERMISSIONS],
      },
      '5m',
    );
    // A read made with a token limited to some sources (the viewer's own request) is held to them: the query
    // service counts what lies outside as unreadable, as it does for every other read by that token.
    // An agent's own access has no such limit.
    const knowledgeLimit =
      viewer.asAgent === undefined
        ? knowledgeLimitOf(viewer.userId)
        : undefined;
    const chunks: Array<{
      recordIds: string[];
      webUrls: string[];
      knowledgeLimit?: KnowledgeLimitClaim;
      include?: ['provenance'];
      connectionLimit?: ConnectionLimit;
      agentKey?: string;
      includePlaceholders?: true;
    }> = [];
    const count = Math.max(
      Math.ceil(askIds.length / ACCESS_CHECK_BATCH),
      Math.ceil(urls.length / ACCESS_CHECK_URL_BATCH),
    );
    for (let n = 0; n < count; n += 1) {
      chunks.push({
        recordIds: askIds.slice(
          n * ACCESS_CHECK_BATCH,
          (n + 1) * ACCESS_CHECK_BATCH,
        ),
        webUrls: urls.slice(
          n * ACCESS_CHECK_URL_BATCH,
          (n + 1) * ACCESS_CHECK_URL_BATCH,
        ),
        ...(knowledgeLimit !== undefined && { knowledgeLimit }),
        ...(viewer.asAgent !== undefined && { agentKey: viewer.asAgent }),
        ...(placeholders && { includePlaceholders: true }),
        ...(opts.provenance === true && {
          include: ['provenance'] as ['provenance'],
          ...(viewer.connectionLimit && {
            connectionLimit: viewer.connectionLimit,
          }),
        }),
      });
    }
    leftAtSend = deadline - Date.now();
    const answers = await beforeDeadline(
      deadline,
      inParallel(chunks, ACCESS_CHECK_PARALLEL, (chunk) =>
        askAccess(appConfig, token, chunk, deadline),
      ),
    );
    // Settled only when every chunk answered.
    const deletedIds = known.deleted ?? new Set<string>();
    known.deleted = deletedIds;
    const publishedIds = (known.published ??= new Set<string>());
    const unreadIds = (known.publishedUnread ??= new Set<string>());
    let validUntil = known.validUntil ?? Date.now() + ACCESS_ANSWER_TTL_MS;
    const askedIds = new Set(ids);
    const foundProvenance = new Map<string, Provenance>();
    for (const {
      accessible,
      accessibleUrls,
      unmatchedUrls,
      names,
      deleted,
      published,
      publishedUnread,
      validUntil: until,
      provenance,
    } of answers) {
      for (const id of deleted) deletedIds.add(id);
      for (const id of published) publishedIds.add(id);
      for (const id of publishedUnread) unreadIds.add(id);
      if (until !== undefined) validUntil = Math.min(validUntil, until);
      // Provenance of a record this very answer found readable, and nothing else.
      if (opts.provenance === true) {
        const readableNow = new Set(accessible);
        for (const [id, entry] of Object.entries(provenance)) {
          if (readableNow.has(id)) foundProvenance.set(id, entry);
        }
      }
      for (const id of accessible) {
        // A provenance-only ask re-checked a settled record: its answer is not an access verdict.
        if (!askedIds.has(id)) continue;
        known.ids.add(id);
        const name = Object.prototype.hasOwnProperty.call(names, id)
          ? names[id]
          : undefined;
        if (name !== undefined) known.names.set(id, name);
      }
      for (const u of accessibleUrls) known.urls.add(u);
      for (const u of unmatchedUrls) known.unmatched.add(u);
    }
    for (const id of ids) known.asked.add(`i:${id}`);
    for (const u of urls) known.asked.add(`u:${u}`);
    known.validUntil = validUntil;
    if (opts.provenance === true) {
      for (const id of askIds) known.provenanceAsked.add(id);
      for (const [id, entry] of foundProvenance)
        if (known.ids.has(id)) known.provenance.set(id, entry);
    }
    outcome = 'ok';
    return { ...known, failed: false };
  } catch (error: unknown) {
    // A timeout is seen in the turn of the event loop its timer fired in: this is how late it fired.
    outcome = isTimeout(error)
      ? timeoutOutcome(leftAtSend, Date.now() - deadline)
      : error instanceof AccessCheckUnavailable
        ? 'unavailable'
        : error instanceof AccessCheckRefused
          ? 'refused'
          : 'failed';
    if (display) {
      logger.info('Viewer display read skipped', { outcome });
      return giveUp();
    }
    logger.error('Viewer access check failed; redacting every source', {
      error: error instanceof Error ? error.message : String(error),
      outcome,
    });
    return giveUp();
  } finally {
    const change =
      ticket === undefined ? undefined : breaker.record(ticket, outcome);
    if (change === 'opened') {
      logger.warn(
        'Viewer access check keeps failing; reads hide sourced answers without asking for 15 s',
      );
    } else if (change === 'closed') {
      logger.info('Viewer access check answers again');
    }
  }
};

/** What a check reads of a cited document's metadata. */
interface CitedMeta {
  recordId?: string;
  recordDeleted?: boolean;
  webUrl?: string;
  origin?: string;
  sourceKind?: string;
}
/** A public page (web search result or fetched repository file): its `recordId` is its address. */
const isPage = (meta: CitedMeta | undefined): boolean =>
  meta?.origin === WEB_SEARCH_ORIGIN ||
  meta?.origin === REPOSITORY_ORIGIN ||
  meta?.sourceKind === 'web';
/** A cited document: populated, or just an id. Only its metadata is read. */
interface CitedDoc {
  _id?: { toString: () => string };
  metadata?: CitedMeta;
}
interface CitationEntry {
  citationId?: CitedDoc | string | null;
  citationData?: CitedDoc | string | null;
}
interface AttachmentEntry {
  recordId?: string;
}
/** An item of `referenceData` or `appliedFilters.*`: a named reference to a record or node. */
interface RefEntry {
  id?: string;
  recordId?: string;
  name?: string;
  webUrl?: string;
  metadata?: { recordId?: string } | Map<string, string>;
  /** Set on a source a view has already replaced for a reader who can't open it (`REDACTED`). */
  redacted?: boolean;
}
/** An entry of an answer's activity transcript: text, reasoning, a tool call, a delegate's own timeline. */
interface PartEntry {
  type?: string;
  isFinal?: boolean;
  content?: unknown;
  /** Which message added to the run this part shows (`IMessagePart.messageSeq`). */
  messageSeq?: number;
  /** An answer a failed run gave before a message it then took (`IMessagePart.keptAnswer`). */
  keptAnswer?: boolean;
  answerHidden?: HiddenMarker;
  notFound?: unknown;
  /** An added message (`user_input`): the files it named, and whether the run took it. */
  attachments?: Array<{ recordId?: string } | null> | null;
  consumed?: boolean;
  runId?: string;
  parentRunId?: string;
  parts?: unknown[];
}
/**
 * A background job's card: a durable child run, named by its parent. A viewer
 * sees its card and status, as the live stream names it, never its steps.
 */
const isJobCard = (part: PartEntry | null): boolean =>
  part?.type === 'sub_agent' && !!part.runId && part.parentRunId !== undefined;
/** A job card as anyone but its asker reads it: that it ran and how it ended, never the task its run gave it. */
const jobCardOf = (part: PartEntry): PartEntry => {
  const {
    goal: _goal,
    codeTaskGoal: _codeTaskGoal,
    codeTaskHandoff: _handoff,
    ...card
  } = part as PartEntry & Record<string, unknown>;
  return { ...card, parts: [] };
};
export interface ViewerMessage {
  _id?: unknown;
  messageType?: string;
  content?: string;
  senderId?: { toString(): string } | null;
  runId?: string;
  reasoning?: unknown[];
  tools?: unknown[];
  parts?: Array<PartEntry | null>;
  notFound?: unknown;
  citations?: Array<CitationEntry | null>;
  attachments?: Array<AttachmentEntry | null>;
  referenceData?: Array<RefEntry | null>;
  appliedFilters?: object;
  answerChoices?: unknown;
}
/** Whose turn a message is: whoever it names (`writerOf`), or the conversation's owner's when it names none. */
export const messageActor = (message: unknown, owner: string): string => {
  // An ObjectId as Mongo stores it, or its hex string.
  return message === null || typeof message !== 'object'
    ? owner
    : (writerOf(message) ?? owner);
};
export interface ViewerSearch {
  userId?: unknown;
  query?: unknown;
  citationIds?: unknown[];
  records?: Map<string, string> | Record<string, string>;
  toObject?: () => ViewerSearch;
}

const RESTRICTED = 'Restricted source';
const restrictedRef = (): Record<string, unknown> => ({
  ...REDACTED,
  name: RESTRICTED,
});
const FILTER_LISTS = ['apps', 'kb', 'recordGroups', 'records', 'recordsExact'];

const refMeta = (e: RefEntry): string | undefined =>
  e.metadata instanceof Map ? e.metadata.get('recordId') : e.metadata?.recordId;
/** The PipesHub record a reference names; '' when it names none. */
const refRecordId = (e: RefEntry | null): string =>
  e?.recordId ?? (e && refMeta(e)) ?? '';
const refId = (e: RefEntry): string | undefined =>
  e.recordId ?? refMeta(e) ?? e.id;
/**
 * Shown only if its record is readable. Applied filters name a node by its own
 * id. Reference data names things by a vendor id, which is never trusted: its
 * PipesHub `recordId` decides if it has one, else the record(s) at its `webUrl`,
 * else it is hidden.
 */
const refVisible = (
  e: RefEntry | null,
  ok: (id?: string) => boolean,
  okUrl?: (url?: string) => boolean,
): boolean => {
  if (!e) return true;
  if (okUrl === undefined) {
    const id = refId(e);
    if (id !== undefined && id !== '') return ok(id);
    return (e.name ?? '') === '' && (e.webUrl ?? '') === '';
  }
  const recordId = refRecordId(e);
  if (recordId !== '') return ok(recordId);
  return (e.webUrl ?? '') !== '' && okUrl(e.webUrl);
};
const refIds = (e: RefEntry | null): string[] => {
  const id = e === null ? undefined : refId(e);
  return id === undefined || id === '' ? [] : [id];
};
const filterLists = (f: object | undefined): Array<[string, RefEntry[]]> =>
  FILTER_LISTS.flatMap((k) =>
    Array.isArray((f as Record<string, unknown> | undefined)?.[k])
      ? [[k, (f as Record<string, RefEntry[]>)[k]] as [string, RefEntry[]]]
      : [],
  );
const idsPicked = (filters: unknown): string[] =>
  filterLists(filters as object | undefined).flatMap(([, list]) =>
    list.flatMap(refIds),
  );
/** The ids of the sources a message was asked with, whatever kind each is. */
export const sourceIdsOf = (filters: object | undefined): string[] =>
  filterLists(filters).flatMap(([, l]) => l.flatMap(refIds));
/**
 * Another person's `appliedFilters` as someone who did not send the message may see them, on the page and in a copy
 * of their own: without the people, and each source `ok` does not name as readable without its name and id. One a view
 * already replaced keeps what it says and is worded like the rest: a copy is shown as its owner's own, chips by name.
 */
export const othersFiltersFor = <F extends object>(
  filters: F,
  actor: string,
  viewerId: string,
  ok: (id?: string) => boolean,
): F => ({
  ...appliedFiltersFor(filters, actor, viewerId),
  ...Object.fromEntries(
    filterLists(filters).map(([k, l]) => [
      k,
      l.map((e) =>
        !refVisible(e, ok)
          ? restrictedRef()
          : isMarker(e)
            ? { ...restrictedRef(), ...e }
            : e,
      ),
    ]),
  ),
});
/** What another person's question refers to, for someone who did not send it: each reference `ok` does not name goes without its name, id and link. */
export const othersReferencesFor = (
  references: ReadonlyArray<object | null>,
  ok: (id?: string) => boolean,
): Array<object | null> =>
  references.map((e) => (refVisible(e, ok, () => false) ? e : restrictedRef()));
/** The ids of the records references name, as `othersReferencesFor` reads them: never the id a source gave an item. */
export const referenceIdsOf = (
  references: ReadonlyArray<object | null>,
): string[] => references.flatMap((e: RefEntry | null) => refRecordId(e) || []);
/** A source a view already replaced because the reader can't open it: it names something unreadable, with no id left. */
const isMarker = (e: RefEntry | null): boolean => e?.redacted === true;
/**
 * What a row's filters name that its asker did not (`namedByAsker`): an agent's or a project's own knowledge. A pick
 * already replaced by its marker says no id, so it is one nobody can open.
 */
export const picksNotNamed = (row: { appliedFilters?: unknown }): string[] => {
  const named = new Set(idsPicked(namedByAsker(row.appliedFilters)));
  const markers = filterLists(row.appliedFilters as object | undefined)
    .flatMap(([, list]) => list.filter(isMarker))
    .map(() => '');
  return [
    ...markers,
    ...idsPicked(row.appliedFilters).filter((id) => !named.has(id)),
  ];
};
/**
 * A citation the harness's per-viewer check (P1b C-6) already replaced with its placeholder: it names no document,
 * so there is nothing to look up and nothing left to withhold.
 */
const alreadyWithheld = (c: CitationEntry | null): boolean =>
  typeof c?.citationData === 'object' &&
  c.citationData !== null &&
  (c.citationData as { unavailable?: unknown }).unavailable === true;

/** What a withheld citation keeps: its chunk index, read from the populated document when there is one. */
const citedDocOrData = (c: CitationEntry | null): unknown => {
  const d = c?.citationData ?? c?.citationId;
  return typeof d === 'object' && d !== null ? d : undefined;
};

/** The cited document of a message citation: populated, or a bare id to look up. */
const citedDoc = (c: CitationEntry | null): CitedDoc | string | undefined => {
  if (alreadyWithheld(c)) return undefined;
  const d = c?.citationData ?? c?.citationId;
  if (!d) return undefined;
  if (typeof d === 'string') return d;
  if (d.metadata) return d;
  const id: { toString: () => string } = d._id ?? d;
  return id.toString();
};

export interface RedactOptions<M> {
  /** What an earlier check of this request settled: those records are not asked again. */
  known?: Readable;
  timeoutMs?: number;
  /** A message the run just produced: retrieval checked its access, so a check that cannot answer never hides it. */
  fresh?: (message: M) => boolean;
  /** The rows before the first question are the tail of a turn that began off the page and could not be read: its rows are hidden as unconfirmed. */
  leadUnknown?: boolean;
  /** The last turn goes on past the page and could not be read: its rows are hidden as unconfirmed. */
  trailUnknown?: boolean;
  /**
   * The messages whose citations the harness's per-viewer check (P1b C-6) already decided with the
   * viewer's credential: on one not the viewer's own, a citation it showed is not asked about again,
   * one it withheld leaves the answer unconfirmed, and a web page's citation is judged by its
   * address, as on any other message.
   */
  citationsDecided?: (message: M) => boolean;
  /** The harness's check could not be made: another person's answers are unconfirmed, as when this one's cannot. */
  checkFailed?: boolean;
  /** Show no record's name on a card (model history): every option keeps its neutral name. */
  noNames?: boolean;
  /**
   * Only each reader's own options of every card and block of answer choices (and the owner's reply to a card of
   * records): for rows whose text another rule decided, which still must not show an option the reader cannot open.
   */
  cardsOnly?: boolean;
  /**
   * Add display provenance to each shown citation of a record the viewer can read, in the response only (a
   * conversation being read). Never for the history sent to the model.
   */
  provenance?: boolean;
  /**
   * Judge the viewer's own answer a service agent's run wrote as any other: with what the run read as the agent, and
   * the agent's own knowledge in its turn's question filters. The history sent to the model does, where such an answer
   * goes by its label (`unemptiedServiceAnswers`).
   */
  agentReadsCount?: boolean;
  /**
   * The rows are an agent's or a project's chat: what its questions' filters name that their asker did not name with @
   * is the agent's (the project's) own knowledge (`namedByAsker`), which the run only narrowed its search to. The viewer's own answer is judged without
   * it, as a service agent's is: a run never read past what its asker (or the agent) could open, so the asker has lost
   * nothing they can't open now. What the answer names itself, a source named with @, and a file still count.
   */
  agentChat?: boolean;
  /**
   * Who asked for a row, where `ownerOf` takes it for the viewer's all the same: another person's answer is judged by
   * all its run read, as theirs is.
   */
  askedBy?: (message: M) => string;
  /** The agent whose chat the rows are: what a service agent's run read as itself is asked about for it (`agentReadsCheck`). */
  agentKey?: string;
  /** The rows are every row of their chat up to the last of them: none before them is read back (`builtOnHidden`). */
  whole?: boolean;
  /** The chat of rows that don't name theirs. */
  sessionId?: string;
  /** The store's rows and places, by default. */
  rowsBefore?: RowsBefore;
  placesOf?: PlacesOf;
}

/**
 * A shown citation with this viewer's provenance of its record in a copy of its metadata, and with no provenance
 * key the stored citation carried: what another viewer was shown, or a raw hit's, never reaches this one. The
 * stored document is never changed; a bare id is returned as it is.
 */
const withCitationProvenance = <C extends CitationEntry | null>(
  c: C,
  provenance: Map<string, Provenance>,
): C => {
  if (c === null || alreadyWithheld(c)) return c;
  const key =
    typeof c.citationData === 'object' && c.citationData !== null
      ? 'citationData'
      : 'citationId';
  const doc = c[key] as unknown;
  if (!isPlainObject(doc) && !(typeof doc === 'object' && doc !== null))
    return c;
  const toObject = (doc as { toObject?: () => Record<string, unknown> })
    .toObject;
  const plainDoc: Record<string, unknown> =
    typeof toObject === 'function'
      ? toObject.call(doc)
      : { ...(doc as Record<string, unknown>) };
  const meta = plainDoc.metadata;
  if (!isPlainObject(meta)) return c;
  const entry =
    typeof meta.recordId === 'string'
      ? provenance.get(meta.recordId)
      : undefined;
  // A stored citation of a source whose link spells folders is answered with the record's own page. A public page
  // has no record: its recordId is its address, so it keeps the address it was cited with.
  const link = isPage(meta as CitedMeta)
    ? null
    : ownPageLink(meta.recordId, meta.connector);
  if (
    entry === undefined &&
    link === null &&
    !PROVENANCE_FIELDS.some((k) => k in meta)
  )
    return c;
  return {
    ...c,
    [key]: {
      ...plainDoc,
      metadata: {
        ...withoutProvenance(meta),
        ...(entry ?? {}),
        ...(link ?? {}),
      },
    },
  };
};

/**
 * The longest a provenance pass after the reader check may take, from its own start, however much of the read's
 * deadline is left: the rows are already decided and wait only for display data.
 */
const PROVENANCE_PASS_TIMEOUT_MS = 1500;

/** The record a shown citation names, for its provenance: none for a page, a live file or a bare id. */
const citedRecordId = (c: CitationEntry | null): string | undefined => {
  if (c === null || alreadyWithheld(c)) return undefined;
  const doc =
    typeof c.citationData === 'object' && c.citationData !== null
      ? c.citationData
      : c.citationId;
  if (typeof doc !== 'object' || doc === null) return undefined;
  const meta = doc.metadata;
  if (meta === undefined || isPage(meta)) return undefined;
  const id = meta.recordId;
  return typeof id === 'string' &&
    id !== '' &&
    !id.startsWith(LIVE_RECORD_ID_PREFIX)
    ? id
    : undefined;
};

/**
 * Rows the reader check has already decided, with display provenance on the citations they show. A label decides
 * some answers without the per-record view, so their citations get it here. The query service answers provenance only
 * for records it finds readable for this viewer, in the same call that checks them, so nothing new is read. It runs
 * after every verdict, on its own copy of what was settled, within the read's deadline and for at most
 * `PROVENANCE_PASS_TIMEOUT_MS`: a slow or failed pass leaves the rows without provenance and never hides an answer.
 * A viewer whose connection limit is unknown gets none.
 */
export const withShownProvenance = async <M extends object>(
  appConfig: AppConfig,
  viewer: Viewer,
  rows: M[],
  known?: Readable,
): Promise<M[]> => {
  const shownCitations = (m: M): Array<CitationEntry | null> =>
    (m as { answerHidden?: unknown }).answerHidden === undefined
      ? ((m as { citations?: Array<CitationEntry | null> }).citations ?? [])
      : [];
  /** The rows with this viewer's provenance on their shown citations, and none they were stored with. */
  const shownWith = (provenance: Map<string, Provenance>): M[] =>
    rows.map((m) => {
      const shown = shownCitations(m);
      const citations = shown.map((c) => withCitationProvenance(c, provenance));
      return citations.every((c, i) => c === shown[i])
        ? m
        : { ...m, citations };
    });
  if (viewer.connectionLimit === undefined) return shownWith(new Map());
  const ids = [
    ...new Set(
      rows.flatMap((m) =>
        shownCitations(m).flatMap((c) => {
          const id = citedRecordId(c);
          return id === undefined ? [] : [id];
        }),
      ),
    ),
  ];
  if (ids.length === 0) return shownWith(new Map());
  // A copy: what this pass asks never changes what the read settled, nor leaves anything unsettled in it.
  const probe: Readable = {
    ...newReadable(),
    ids: new Set(known?.ids ?? []),
    asked: new Set(known?.asked ?? []),
    provenance: new Map(known?.provenance ?? []),
    provenanceAsked: new Set(known?.provenanceAsked ?? []),
    deadline: known?.deadline ?? Date.now() + PROVENANCE_PASS_TIMEOUT_MS,
  };
  try {
    await readableRecordIds(
      appConfig,
      viewer,
      ids,
      [],
      probe,
      PROVENANCE_PASS_TIMEOUT_MS,
      { provenance: true },
    );
  } catch {
    return shownWith(new Map());
  }
  return shownWith(probe.provenance);
};

// A classified failure is stored as the turn's answer with type `error`, and still carries what it said.
type HiddenMarker =
  | typeof ANSWER_LOST
  | typeof ANSWER_DELETED
  | typeof ANSWER_UNNAMED
  | typeof ANSWER_UNCONFIRMED;

const HIDDEN_TEXT: Record<HiddenMarker['reason'], string> = {
  no_longer_accessible: ANSWER_LOST_TEXT,
  deleted: ANSWER_DELETED_TEXT,
  sources_not_known: ANSWER_UNNAMED_TEXT,
  access_check_unavailable: ANSWER_UNCONFIRMED_TEXT,
};
/** The markers a turn's answers may leave on its cards, the one that counts first. */
const MARKER_ORDER: readonly HiddenMarker[] = [
  ANSWER_LOST,
  ANSWER_DELETED,
  ANSWER_UNNAMED,
  ANSWER_UNCONFIRMED,
];

const isAnswer = (m: ViewerMessage): boolean =>
  m.messageType === 'bot_response' || m.messageType === 'error';
/** A question that opens a turn; `User selections:` and `Tool approval:` are replies to a card of the same turn. */
export const startsTurn = (m: ViewerMessage): boolean =>
  m.messageType === 'user_query' && opensTurnText(m.content);

/** `value` without `keys`, when it is a plain object; anything else as it is. */
const withoutKeys = (value: unknown, keys: readonly string[]): unknown => {
  if (value === null || typeof value !== 'object' || Array.isArray(value))
    return value;
  return Object.fromEntries(
    Object.entries(value as Record<string, unknown>).filter(
      ([key]) => !keys.includes(key),
    ),
  );
};

/**
 * Another person's row with none of their run ids, since a reader follows no run of the asker's: the row's own
 * `runId`, the one each rating names, and those a kept part names (a job card's `runId` and `parentRunId`, an engine
 * task's `taskId`). Applied after the cut (`withoutOthersSteps`), which tells a job card by its run ids, and to a
 * question as well, which the cut leaves whole.
 */
const withoutRunIds = (
  view: Record<string, unknown>,
): Record<string, unknown> => {
  delete view.runId;
  // The records the asker's run read name what the reader may not open.
  delete view.sourcesRead;
  delete view.sourcesGiven;
  if (Array.isArray(view.feedback))
    view.feedback = view.feedback.map((entry) => withoutKeys(entry, ['runId']));
  if (Array.isArray(view.parts))
    view.parts = view.parts.map((part) =>
      withoutKeys(part, ['runId', 'parentRunId', 'taskId']),
    );
  return view;
};

const isKeptAnswer = (part: PartEntry | null): boolean =>
  part?.type === 'text' &&
  part.keptAnswer === true &&
  typeof part.content === 'string' &&
  part.content !== '';

/** A kept answer withheld as a hidden answer is; any other part as it is. */
const withheldPart = (
  part: PartEntry | null,
  marker: HiddenMarker,
): PartEntry | null =>
  part !== null && isKeptAnswer(part)
    ? {
        ...part,
        content: HIDDEN_TEXT[marker.reason],
        answerHidden: { ...marker },
      }
    : part;

/** What the hidden answer keeps: who, when and which message, never what was said. */
const hiddenAnswer = (
  m: object,
  marker: HiddenMarker,
): Record<string, unknown> => ({
  ...withoutAnswerChoices(m as { answerChoices?: unknown }),
  content: HIDDEN_TEXT[marker.reason],
  citations: [],
  attachments: [],
  referenceData: [],
  followUpQuestions: [],
  reasoning: [],
  tools: [],
  parts: [],
  appliedFilters: undefined,
  metadata: undefined,
  confidence: undefined,
  notFound: undefined,
  limits: undefined,
  runOutcome: undefined,
  answerHidden: { ...marker },
});

/**
 * For a reader, the sources each kept memory was learned from, or null for one they may not have; rejects on an outage.
 * Past `deadline` (epoch ms) it asks nothing more.
 */
export type HeldSources = (
  reader: { orgId: string; userId: string; sessionId: string },
  memoryIds: readonly string[],
  deadline: number,
) => Promise<Map<string, CheckedSource[] | null>>;
/** Whether a memory reached an ended run, by its journal; rejects on an outage. */
export type MemoryReached = (orgId: string, runId: string) => Promise<boolean>;
let heldSources: HeldSources | undefined;
let memoryReached: MemoryReached | undefined;
export const configureHeldSources = (
  ask: HeldSources | undefined,
  ofRun?: MemoryReached,
): void => {
  heldSources = ask;
  memoryReached = ofRun;
};

/** Adds `value` to the list `lists` keeps under `key`. */
const addTo = <K, V>(lists: Map<K, V[]>, key: K, value: V): void => {
  const list = lists.get(key);
  if (list) list.push(value);
  else lists.set(key, [value]);
};

/** Journals of older answers' runs read at once. */
const RUN_JOURNAL_READS = 8;

/**
 * Why an answer may rest on a memory that nothing names, its own run's or one that came with the text of an earlier
 * answer: one did, or can't be told (`unnamed`); or a run's journal gave no answer now (`unasked`).
 */
export type MemoryDoubt = 'unnamed' | 'unasked';

/** The doubt an answer brings itself; `label` is its stored one, `ask` its run's journal. */
const ownMemoryDoubt = async (
  m: object,
  label: unknown,
  ask: (runId: string) => Promise<boolean | undefined>,
): Promise<MemoryDoubt | undefined> => {
  const row = m as { copied?: boolean; runId?: string | null };
  const parsed = parseTurnLabel(label ?? undefined);
  const isWhole = parsed?.complete === true;
  const given = parseSourcesGiven(
    (m as { sourcesGiven?: unknown }).sourcesGiven,
  );
  if (given?.memories === true && given.memoriesNamed !== true)
    return 'unnamed';
  if (isWhole && (parsed.memories?.length ?? 0) > 0) return undefined;
  if (listsSayMemory(m)) return 'unnamed';
  if (saysNoMemory(m) || (isWhole && keptBothLists(m))) return undefined;
  // Only a harness answer has a label or a copy's mark: one that names no run has nothing else to tell by.
  if (row.runId == null)
    return (row.copied === true || (label ?? null) !== null) && !isBareError(m)
      ? 'unnamed'
      : undefined;
  try {
    return (await ask(row.runId)) === false ? undefined : 'unnamed';
  } catch {
    return 'unasked';
  }
};

/**
 * The doubt each of `rows` is in, a chat's in order: its `own`, or that of an answer before it, whose text it may
 * repeat, whether or not the row is among what is shown or given. It ends at an answer whose lists say that no such
 * memory came with what it was given.
 */
const memoryDoubts = (
  rows: readonly object[],
  own: ReadonlyArray<MemoryDoubt | undefined>,
  before?: MemoryDoubt,
): Array<MemoryDoubt | undefined> => {
  let carried = before;
  return rows.map((m, i) => {
    const doubts = [
      own[i],
      isBareError(m) || saysNoneUnnamed(m) ? undefined : carried,
    ];
    const doubt = doubts.includes('unnamed')
      ? 'unnamed'
      : (doubts[0] ?? doubts[1]);
    if (carried !== 'unnamed') carried = doubt ?? carried;
    return doubt;
  });
};

/**
 * Of `rows`, another person's answers a memory may have reached, those the reader may not have: the memories an
 * answer's stored label names must each be the reader's own, or learned in a chat they may open from sources they may
 * open. Where the label can't name them, nothing can tell. The answer says so in the words it does for any source.
 */
const labelVerdicts = async <M extends ViewerMessage>(
  appConfig: AppConfig,
  viewer: Viewer,
  rows: readonly M[],
  opts: RedactOptions<M>,
): Promise<Map<M, HiddenMarker>> => {
  const { known } = opts;
  const settled = known?.byLabel ?? new Map<string, HiddenMarker | null>();
  if (known) known.byLabel = settled;
  const doubtOf = known?.memoryDoubts ?? new Map<string, MemoryDoubt | ''>();
  if (known) known.memoryDoubts = doubtOf;
  const deadline =
    known?.deadline ?? Date.now() + (opts.timeoutMs ?? TURN_READ_TIMEOUT_MS);
  // Past the read's one deadline nothing more is asked, and what is left is unconfirmed.
  const inTime = <T>(ask: () => Promise<T>): Promise<T> =>
    askBefore(deadline, ask);
  const out = new Map<M, HiddenMarker>();
  // An answer with no place in a chat (a live one's) has no label to look up: its run alone tells.
  const chats = new Map<string | undefined, M[]>();
  const settle = (m: M, verdict: HiddenMarker | null): void => {
    const id = idOfValue(m._id);
    if (id !== undefined) settled.set(id, verdict);
    if (verdict !== null) out.set(m, verdict);
  };
  const own = new Map<M, MemoryDoubt | undefined>();
  const placeOf = (m: M): string | undefined =>
    idOfValue((m as { sessionId?: unknown }).sessionId) ?? opts.sessionId;
  for (const m of rows) {
    const row = m as {
      copied?: unknown;
      runId?: unknown;
    };
    const reached = reachedByMemory(m);
    // One whose list says none did needs no other word; only a harness run is given a memory. A copy names no run to ask.
    if (
      saysNoMemory(m) ||
      (!reached && row.runId == null && row.copied !== true)
    )
      continue;
    const before = settled.get(idOfValue(m._id) ?? '');
    if (before !== undefined) {
      if (before !== null) out.set(m, before);
      const doubt = doubtOf.get(idOfValue(m._id) ?? '') ?? '';
      if (doubt !== '') own.set(m, doubt);
      continue;
    }
    const place = seqOf(m) === undefined ? undefined : placeOf(m);
    if (reached && place === undefined) own.set(m, 'unnamed');
    else addTo(chats, place, m);
  }
  for (const [sessionId, answers] of chats) {
    const noteFailed = (error: unknown): void => {
      if (known) known.storeUnread = true;
      logger.warn('conversation.answer_label_check_failed', {
        org_id: viewer.orgId,
        session_id: sessionId,
        error_type: error instanceof Error ? error.name : typeof error,
      });
    };
    try {
      const labelOf = (row: object): unknown =>
        (row as { label?: unknown }).label ?? undefined;
      const seqs = answers
        .filter((m) => labelOf(m) === undefined)
        .map((m) => seqOf(m) ?? 0);
      const stored =
        sessionId === undefined || seqs.length === 0
          ? []
          : await inTime(() =>
              getConversationRepository().listMessages(sessionId, {
                orgId: viewer.orgId,
                withLabels: true,
                afterSeq: Math.min(...seqs) - 1,
                maxSeq: Math.max(...seqs),
                messageTypes: ['bot_response', 'error'],
              }),
            );
      const labels = new Map(
        [...stored.map((row) => row.dto), ...answers].flatMap((row) =>
          labelOf(row) === undefined
            ? []
            : [[seqOf(row), labelOf(row)] as const],
        ),
      );
      // Kept before a label or a list named memories, so the run's own journal tells.
      const failures: unknown[] = [];
      const doubts = await mapWithConcurrency(answers, RUN_JOURNAL_READS, (m) =>
        ownMemoryDoubt(m, labels.get(seqOf(m) ?? 0), async (runId) => {
          try {
            const ofRun = memoryReached;
            if (ofRun === undefined) throw new Error('not_asked');
            return await inTime(() => ofRun(viewer.orgId, runId));
          } catch (error) {
            failures.push(error);
            throw error;
          }
        }),
      );
      if (failures.length > 0) noteFailed(failures[0]);
      const named = new Map<M, string[]>();
      answers.forEach((m, i) => {
        own.set(m, doubts[i]);
        const label = parseTurnLabel(labels.get(seqOf(m) ?? 0));
        const memories = label?.memories ?? [];
        if (doubts[i] !== undefined) return;
        if (label?.complete === true && memories.length > 0)
          named.set(m, memories);
        else settle(m, null);
      });
      if (named.size === 0 || sessionId === undefined) continue;
      const sourcesOf = heldSources;
      if (sourcesOf === undefined || known?.askNoOne === true)
        throw new Error('not_asked');
      const held = await inTime(() =>
        sourcesOf(
          { orgId: viewer.orgId, userId: viewer.userId, sessionId },
          [...new Set([...named.values()].flat())],
          deadline,
        ),
      );
      const learnedFrom = (m: M): Array<CheckedSource | null> =>
        (named.get(m) ?? []).flatMap((id) => held.get(id) ?? [null]);
      // No record check decides a live item for this view: unconfirmed, as an answer that cites one is.
      const recordOf = (source: CheckedSource | null): string | undefined =>
        source === null || source.kind === 'live' ? undefined : source.recordId;
      const ids = [...named.keys()].flatMap((m) =>
        learnedFrom(m).flatMap((source) => recordOf(source) ?? []),
      );
      // What the memories left of the read's time. With none left nobody is asked: only what this read already knows counts.
      const left = deadline - Date.now();
      if (known && ids.length > 0 && left <= 0) known.storeUnread = true;
      const readable =
        ids.length > 0 && left > 0
          ? await readableRecordIds(appConfig, viewer, ids, [], known, left)
          : known;
      for (const m of named.keys()) {
        const sources = learnedFrom(m);
        const records = sources.map(recordOf);
        if (
          sources.includes(null) ||
          records.some(
            (id) =>
              id !== undefined &&
              readable?.asked.has(`i:${id}`) === true &&
              !readable.ids.has(id),
          )
        )
          settle(m, ANSWER_LOST);
        else
          settle(
            m,
            records.every((id) => readable?.ids.has(id ?? '') === true)
              ? null
              : ANSWER_UNCONFIRMED,
          );
      }
    } catch (error) {
      noteFailed(error);
      for (const m of answers) {
        if (!own.has(m)) own.set(m, 'unasked');
        if (!settled.has(idOfValue(m._id) ?? '') && !out.has(m))
          settle(m, ANSWER_UNCONFIRMED);
      }
    }
  }
  const inChats = new Map<string | M | undefined, M[]>();
  for (const m of rows) {
    // One of no chat it can name stands alone; one with no place yet, as in a run's frames, comes last in its chat.
    const chat = placeOf(m) ?? (seqOf(m) === undefined ? m : undefined);
    addTo(inChats, chat, m);
  }
  const orderOf = (m: M): number => seqOf(m) ?? Number.MAX_SAFE_INTEGER;
  for (const chat of inChats.values()) {
    chat.sort((a, b) => orderOf(a) - orderOf(b));
    memoryDoubts(
      chat,
      chat.map((m) => own.get(m)),
    ).forEach((doubt, i) => {
      const m = chat[i] as M;
      doubtOf.set(idOfValue(m._id) ?? '', doubt ?? '');
      if (doubt === 'unnamed') settle(m, ANSWER_LOST);
      else if (doubt === 'unasked' && !out.has(m))
        settle(m, ANSWER_UNCONFIRMED);
    });
  }
  return out;
};

/** One set of records an answer rests on that a service agent's run read as the agent's own identity. */
interface AgentReads {
  /** The agents, any of which may have read them; none when the row and its chat name none. */
  agents: readonly string[];
  ids: readonly string[];
  /** Those the answer shows, or all of them where it shows no source. */
  named: ReadonlySet<string>;
  /** The run did not say whom it read as (a label or the chat does): one the reader can open is not lost either. */
  unsaid: boolean;
}

/** The chat a list of rows is of, as far as `ownAgentReads` needs it. */
interface AgentChatOf {
  agentChat?: boolean;
  agentKey?: string;
}

/** The records and chat files an answer's label names as shown to its run, which every reader it decides for must open. */
const askedByLabel = (m: ViewerMessage): ReadonlySet<string> => {
  const direct = (
    m as {
      provenance?: { direct?: { records?: unknown; chat?: unknown } } | null;
    }
  ).provenance?.direct;
  const listed = (list: unknown): unknown[] =>
    Array.isArray(list) ? (list as unknown[]) : [];
  return new Set(
    [
      ...listed(direct?.records),
      ...listed(direct?.chat).map(
        (file) => (file as { recordId?: unknown } | null)?.recordId,
      ),
    ].filter((id): id is string => typeof id === 'string'),
  );
};

/** The records a run says it read, live items left out: no record check decides those. */
const recordsSaidRead = (m: object): string[] =>
  (
    parseSourcesRead((m as { sourcesRead?: unknown }).sourcesRead)?.recordIds ??
    []
  ).filter((id) => !id.startsWith(LIVE_RECORD_ID_PREFIX));

/** Those of them that count for the person who asked too (`SourcesRead.tallied`). */
const recordsReadByAsker = (m: object): string[] =>
  readByAsker(
    parseSourcesRead((m as { sourcesRead?: unknown }).sourcesRead),
  ).filter((id) => !id.startsWith(LIVE_RECORD_ID_PREFIX));

/** Those of them an earlier turn had read, which a memory or a skill the run was given was learned in (`SourcesRead.told`). */
const recordsTold = (m: object): ReadonlySet<string> =>
  new Set(
    parseSourcesRead((m as { sourcesRead?: unknown }).sourcesRead)?.told ?? [],
  );

/** The service agents an answer's label names. */
const labelledAgents = (m: object): string[] => {
  const agents = (
    m as { provenance?: { direct?: { agents?: unknown } } | null }
  ).provenance?.direct?.agents;
  return (Array.isArray(agents) ? (agents as unknown[]) : []).flatMap(
    (agent) => {
      const { key, kind } = (agent ?? {}) as { key?: unknown; kind?: unknown };
      return kind === 'service' && typeof key === 'string' && key !== ''
        ? [key]
        : [];
    },
  );
};

/** The service agents an answer's run may have read as: those its label names, else the one that answered, else its chat's. */
export const readingAgentsOf = (
  m: object,
  chatAgentKey: string | undefined,
): string[] => {
  const labelled = labelledAgents(m);
  if (labelled.length > 0) return labelled;
  const { respondingAgentKey } = m as { respondingAgentKey?: unknown };
  const key =
    typeof respondingAgentKey === 'string' && respondingAgentKey !== ''
      ? respondingAgentKey
      : chatAgentKey;
  return key === undefined ? [] : [key];
};

/**
 * A copy of another person's answer whose label names what a service agent read as itself. One made before copies said so
 * (`sourcesOfCopy`) keeps that word alone: what it read was the agent's.
 */
export const isCopyOfAgents = (m: object): boolean =>
  (m as { copied?: unknown }).copied === true &&
  (readAsServiceAgent(m)?.size ?? 0) > 0;

/**
 * What an answer's own run read as a service agent, less what an earlier turn told it (`recordsTold`), which the agent may
 * never have been able to open, and less what the chat's askers brought themselves (theirs, not the agent's). A copy of another person's answer says it apart (`sourcesOfCopy`). A row of
 * an agent's chat from before runs said whom they read as, or of a run that was stopped before it said what it read,
 * counts where it shows no source; where it shows one, the per-record view already judges it as its asker's.
 * `forAsker`: without what only a query's figures rest on, which the person who asked keeps (`SourcesRead.tallied`).
 */
const ownAgentReads = (
  m: ViewerMessage,
  brought: ReadonlySet<string>,
  chat: AgentChatOf,
  forAsker = false,
): AgentReads[] => {
  if (!isAnswer(m)) return [];
  const said =
    readAsAgent((m as { sourcesRead?: unknown }).sourcesRead) !== undefined;
  const labelled = labelledAgents(m);
  const isUntold = tellsNoReads(m);
  const isOlder =
    (chat.agentChat === true || isUntold) &&
    chat.agentKey !== undefined &&
    showsNoSource(m) &&
    !saysWhoRead(m);
  if (!said && labelled.length === 0 && !isOlder) return [];
  const told = recordsTold(m);
  const ids = (
    isUntold
      ? recordsNamedInSteps(m)
      : forAsker
        ? recordsReadByAsker(m)
        : recordsSaidRead(m)
  ).filter((id) => !brought.has(id) && !told.has(id));
  if (ids.length === 0) return [];
  return [
    {
      agents: readingAgentsOf(m, chat.agentKey),
      ids,
      // A citation read as a bare id says nothing of its record: any of them may be the one shown.
      named:
        showsNoSource(m) ||
        (m.citations ?? []).some((c) => typeof citedDoc(c) === 'string')
          ? new Set(ids)
          : recordsShown(m),
      unsaid: !said && !isCopyOfAgents(m),
    },
  ];
};

/** Whether only its chat can say which agent may have read an answer's sources: neither the answer nor its label does. */
export const needsChatAgent = (m: ViewerMessage): boolean =>
  readingAgentsOf(m, undefined).length === 0 &&
  (ownAgentReads(m, new Set(), { agentChat: true, agentKey: '?' }).length > 0 ||
    parseSourcesGiven((m as { sourcesGiven?: unknown }).sourcesGiven)
      ?.tooMany === true);

/** `ownAgentReads`, and what the earlier answers its run was given read so (`SourcesGiven.asAgents`). */
const agentReadsOf = (
  m: ViewerMessage,
  brought: ReadonlySet<string>,
  chat: AgentChatOf,
  forAsker = false,
): AgentReads[] => {
  const given = isAnswer(m)
    ? parseSourcesGiven((m as { sourcesGiven?: unknown }).sourcesGiven)
    : undefined;
  const tallied = new Set(forAsker ? (given?.tallied ?? []) : []);
  return [
    ...ownAgentReads(m, brought, chat, forAsker),
    ...(given?.asAgents ?? []).map((part) => ({
      agents: [part.agentKey],
      ids: [...part.recordIds, ...(part.read ?? [])].filter(
        (id) => !brought.has(id) && !tallied.has(id),
      ),
      named: new Set(part.recordIds),
      unsaid: false,
    })),
  ];
};

const idsByAgent = (
  reads: readonly AgentReads[],
): Map<string, ReadonlySet<string>> => {
  const out = new Map<string, Set<string>>();
  for (const { agents, ids } of reads)
    for (const key of agents) {
      const all = out.get(key) ?? new Set<string>();
      for (const id of ids) all.add(id);
      out.set(key, all);
    }
  return out;
};

/** What each agent can open now of `wanted`, asked for what it reads as, kept in `known` beside the viewer's own. */
const readableAsAgents = async (
  appConfig: AppConfig,
  viewer: Viewer,
  wanted: ReadonlyMap<string, ReadonlySet<string>>,
  known: Readable,
  timeoutMs: number | undefined,
): Promise<ReadonlyMap<string, Readable>> => {
  const asAgents = known.asAgents ?? new Map<string, Readable>();
  known.asAgents = asAgents;
  await Promise.all(
    [...wanted].map(async ([key, ids]) => {
      const mine = asAgents.get(key) ?? newReadable();
      asAgents.set(key, mine);
      if (known.deadline !== undefined) mine.deadline = known.deadline;
      if (known.askNoOne === true) mine.askNoOne = true;
      await readableRecordIds(
        appConfig,
        { userId: viewer.userId, orgId: viewer.orgId, asAgent: key },
        [...ids],
        [],
        mine,
        timeoutMs,
      );
    }),
  );
  return asAgents;
};

/** What a chat was brought (`broughtByAsker`), each with the first place it was brought at. */
interface Brought {
  /** By anyone who wrote in it. */
  byAny: Map<string, number>;
  /** By the viewer. */
  byViewer: Map<string, number>;
}

const broughtPlaces = (
  rows: readonly ViewerMessage[],
  userId: string,
  askedBy?: (message: ViewerMessage) => string,
  out: Brought = { byAny: new Map(), byViewer: new Map() },
): Brought => {
  for (const row of rows) {
    const place = seqOf(row) ?? Number.NEGATIVE_INFINITY;
    for (const [ids, places] of [
      [broughtByAsker([row]), out.byAny],
      [broughtByAsker([row], userId, askedBy), out.byViewer],
    ] as const)
      for (const id of ids)
        places.set(id, Math.min(places.get(id) ?? place, place));
  }
  return out;
};

/** Everything the askers of a chat brought to it before place `before`, with its place; undefined when it can't be read. */
const broughtBefore = async (
  sessionId: string,
  before: number,
  userId: string,
  rowsBefore: RowsBefore,
  deadline: number,
  askedBy?: (message: ViewerMessage) => string,
): Promise<Brought | undefined> => {
  const out: Brought = { byAny: new Map(), byViewer: new Map() };
  let at = before;
  try {
    for (let step = 0; step < CHAT_READ_STEPS; step += 1) {
      const batch = await beforeDeadline(
        deadline,
        rowsBefore(sessionId, at, CHAT_READ_ROWS),
      );
      broughtPlaces(batch, userId, askedBy, out);
      if (batch.length < CHAT_READ_ROWS) return out;
      at = Math.min(at, ...batch.map((row) => seqOf(row) ?? at));
    }
  } catch (error) {
    logger.warn('Could not read what a chat was asked with', {
      error: error instanceof Error ? error.message : String(error),
    });
  }
  return undefined;
};

/** What `viewer` brought to a chat of theirs (`broughtByAsker`), its newest question included. Throws when it can't be read. */
export const broughtBy = async (
  viewer: Viewer,
  sessionId: string,
  timeoutMs: number,
): Promise<ReadonlySet<string>> => {
  const brought = await broughtBefore(
    sessionId,
    Number.MAX_SAFE_INTEGER,
    viewer.userId,
    storedRowsBefore(viewer.orgId),
    Date.now() + timeoutMs,
  );
  if (brought === undefined)
    throw new Error('Could not read what the asker brought');
  return new Set(brought.byViewer.keys());
};

/**
 * The answers that rest on something a service agent read as itself and can't open now, each with its marker: lost, or
 * unconfirmed while that can't be told. Such an answer closes for everyone, its asker too, and shows again once the
 * agent can open what it read. The agent is asked about as it is now: its bound account, else its creator. A deleted
 * record counts for the asker as it does for any answer of one's own: only where the answer shows it, or shows no
 * source. For another reader it always counts, but for an answer its removal cleared whole. `ownerOf` gives whose a row
 * that names nobody is.
 * What a chat's asker brought is not the agent's: in their own answer it is asked about for them instead, by the same
 * rule, so nothing such an answer read goes unasked. For another reader, and in an answer to someone else in the chat
 * than who brought it, it stays open while the agent or the reader can open it; what its label asks them about already
 * (`askedByLabel`) is left to the label.
 */
export const agentReadsCheck = async (
  appConfig: AppConfig,
  viewer: Viewer,
  rows: readonly ViewerMessage[],
  ownerOf: (message: ViewerMessage) => string | undefined,
  opts: Pick<
    RedactOptions<ViewerMessage>,
    | 'timeoutMs'
    | 'whole'
    | 'sessionId'
    | 'rowsBefore'
    | 'askedBy'
    | 'agentReadsCount'
  > &
    AgentChatOf & {
      known: Readable;
      /** The chat a row of another chat than the one read is in, for rows of many chats; undefined for the chat read. */
      chatOfRow?: (message: ViewerMessage) => AgentChatOf | undefined;
    },
): Promise<ReadonlyMap<ViewerMessage, HiddenMarker>> => {
  const agentChatOf = (m: ViewerMessage): AgentChatOf =>
    opts.chatOfRow?.(m) ?? opts;
  const out = new Map<ViewerMessage, HiddenMarker>();
  const places = broughtPlaces(rows, viewer.userId, opts.askedBy);
  const placeOf = (m: ViewerMessage): number =>
    seqOf(m) ?? Number.MAX_SAFE_INTEGER;
  // What a later question brings says nothing of an answer already given.
  const isBrought = (m: ViewerMessage, id: string): boolean =>
    (places.byAny.get(id) ?? Number.POSITIVE_INFINITY) <= placeOf(m);
  // Of a model's history `ownerOf` says less than `askedBy` does: a row that names nobody is the chat owner's.
  const isOwn = (m: ViewerMessage): boolean =>
    !isAnothers(m, viewer.userId, ownerOf(m)) &&
    (opts.askedBy?.(m) ?? viewer.userId) === viewer.userId;
  const reads = new Map(
    rows.flatMap((m) => {
      const of = agentReadsOf(m, new Set(), agentChatOf(m), isOwn(m));
      return of.length === 0 ? [] : [[m, of] as const];
    }),
  );
  // Given more than could be kept, what an agent read is not named (`SourcesGiven.tooMany`): its asker is judged by the
  // chat's earlier answers, and anyone else can't be told.
  const unknown = new Set(
    rows.filter(
      (m) =>
        isAnswer(m) &&
        !isOwn(m) &&
        readingAgentsOf(m, agentChatOf(m).agentKey).length > 0 &&
        parseSourcesGiven((m as { sourcesGiven?: unknown }).sourcesGiven)
          ?.tooMany === true,
    ),
  );
  if (reads.size === 0 && unknown.size === 0) return out;
  /** Whether an id of the viewer's own answer is what they brought themself: theirs alone to open. */
  const isViewersOwn = (m: ViewerMessage, id: string): boolean =>
    isOwn(m) &&
    (places.byViewer.get(id) ?? Number.POSITIVE_INFINITY) <= placeOf(m);
  /**
   * Whether the label asks this reader about an id already; the viewer's own answer is not judged by its label, and
   * none is as a model's history is made (`agentReadsCount`): there an id it names is checked like any other.
   */
  const isLabelled = (m: ViewerMessage, id: string): boolean =>
    opts.agentReadsCount !== true && !isOwn(m) && askedByLabel(m).has(id);
  const { known } = opts;
  const deadline =
    known.deadline ?? Date.now() + (opts.timeoutMs ?? TURN_READ_TIMEOUT_MS);
  const askViewer = (ids: string[]): Promise<Readable> =>
    readableRecordIds(appConfig, viewer, ids, [], known, opts.timeoutMs);
  const all = [...reads].flatMap(([m, of]) => of.map((r) => ({ m, r })));
  const [byAgent] = await Promise.all([
    readableAsAgents(
      appConfig,
      viewer,
      idsByAgent(
        all.map(({ m, r }) => ({
          ...r,
          ids: r.ids.filter((id) => !isViewersOwn(m, id)),
        })),
      ),
      known,
      opts.timeoutMs,
    ),
    askViewer(
      all.flatMap(({ m, r }) =>
        r.ids.filter((id) => r.unsaid || isBrought(m, id)),
      ),
    ),
  ]);
  for (const { validUntil } of byAgent.values())
    if (validUntil !== undefined)
      known.validUntil = Math.min(known.validUntil ?? validUntil, validUntil);
  /** Whether an id no one it was asked for can open counts: for the asker, a deleted one only where the answer shows it. */
  const counts = (
    m: ViewerMessage,
    r: AgentReads,
    id: string,
    isDeleted: boolean,
  ): boolean => {
    const isCleared =
      (m as { sourceRemoved?: unknown }).sourceRemoved === true &&
      (m.content ?? '') === '';
    return !isDeleted || (!isCleared && (!isOwn(m) || r.named.has(id)));
  };
  /** Whether the viewer can open an id, or has it published to them for an answer of theirs; undefined while unknown. */
  const isOpenToViewer = (
    m: ViewerMessage,
    id: string,
  ): boolean | undefined => {
    if (known.ids.has(id)) return true;
    const isMine = isOwn(m) && isAskedBy(m, viewer.userId);
    if (isMine && known.published?.has(id) === true) return true;
    if (isMine && known.publishedUnread?.has(id) === true) return undefined;
    return known.asked.has(`i:${id}`) ? false : undefined;
  };
  /** Judges by the viewer what an asker brought: their own answer, or another's that the agent can't open it for. */
  const judgeForViewer = (
    m: ViewerMessage,
    r: AgentReads,
    id: string,
  ): void => {
    const isOpen = isOpenToViewer(m, id);
    if (isOpen === true) return;
    if (isOpen === undefined) unknown.add(m);
    else if (counts(m, r, id, known.deleted?.has(id) === true))
      out.set(m, ANSWER_LOST);
  };
  /** The places these rows hold in each chat, whose own first is 1. */
  const held = new Map<string, Set<number>>();
  const chatOf = (m: ViewerMessage): string | undefined =>
    idOfValue((m as { sessionId?: unknown }).sessionId) ?? opts.sessionId;
  for (const m of rows) {
    const [chat, at] = [chatOf(m), seqOf(m)];
    if (chat !== undefined && at !== undefined)
      held.set(chat, (held.get(chat) ?? new Set()).add(at));
  }
  /** Whether these rows hold every place of its chat before `m`: a job list holds only some turns of one. */
  const holdsAllBefore = (m: ViewerMessage, chat: string): boolean => {
    const at = seqOf(m);
    const places = held.get(chat);
    if (at === undefined || places === undefined) return false;
    for (let place = 1; place < at; place += 1)
      if (!places.has(place)) return false;
    return true;
  };
  /**
   * What may be an asker's by an earlier question, off these rows, by chat: what the agent can't open, and what it can
   * (`isOpen`) in the viewer's own answer, which is theirs to open where they brought it.
   */
  const missing = new Map<
    string,
    Array<{ m: ViewerMessage; r: AgentReads; id: string; isOpen?: true }>
  >();
  const lookBack = (
    chat: string,
    one: { m: ViewerMessage; r: AgentReads; id: string; isOpen?: true },
  ): void => {
    const ofChat = missing.get(chat);
    if (ofChat === undefined) missing.set(chat, [one]);
    else ofChat.push(one);
  };
  for (const { m, r } of all) {
    const answers = r.agents.map((key) => byAgent.get(key));
    const sessionId = chatOf(m);
    for (const id of r.ids) {
      if (isViewersOwn(m, id)) {
        judgeForViewer(m, r, id);
        continue;
      }
      const isTheirs = isBrought(m, id);
      // Whom it was asked for beside the agent.
      const isViewers = r.unsaid || isTheirs;
      if (
        (isViewers && isOpenToViewer(m, id) === true) ||
        (isTheirs && isLabelled(m, id))
      )
        continue;
      if (answers.some((a) => a?.ids.has(id) === true)) {
        if (
          isOwn(m) &&
          opts.whole !== true &&
          sessionId !== undefined &&
          !holdsAllBefore(m, sessionId)
        )
          lookBack(sessionId, { m, r, id, isOpen: true });
        continue;
      }
      // Read as an agent nothing names: no one can be asked, now or later, so it is closed.
      const isSettled =
        answers.every((a) => a?.asked.has(`i:${id}`) === true) &&
        (!isViewers || isOpenToViewer(m, id) === false);
      const isDeleted = answers.some((a) => a?.deleted?.has(id) === true);
      if (!isSettled) unknown.add(m);
      else if (!counts(m, r, id, isDeleted)) continue;
      else if (isTheirs || opts.whole === true || sessionId === undefined)
        out.set(m, ANSWER_LOST);
      else lookBack(sessionId, { m, r, id });
    }
  }
  await Promise.all(
    [...missing].map(async ([sessionId, closed]) => {
      // Read once, from the newest of them back: a file an earlier question brought is its asker's, not the agent's.
      const theirs = await broughtBefore(
        sessionId,
        closed.reduce((at, { m }) => Math.max(at, placeOf(m)), 0),
        viewer.userId,
        opts.rowsBefore ?? storedRowsBefore(viewer.orgId),
        deadline,
        opts.askedBy,
      );
      if (theirs === undefined) {
        for (const { m } of closed) unknown.add(m);
        return;
      }
      const isTheirs = ({ m, id, isOpen }: (typeof closed)[number]): boolean =>
        ((isOpen === true ? theirs.byViewer : theirs.byAny).get(id) ??
          Number.POSITIVE_INFINITY) < placeOf(m);
      await askViewer(closed.filter(isTheirs).map(({ id }) => id));
      for (const one of closed) {
        const { m, r, id } = one;
        if (!isTheirs(one)) {
          if (one.isOpen !== true) out.set(m, ANSWER_LOST);
        } else if (!isLabelled(m, id)) judgeForViewer(m, r, id);
      }
    }),
  );
  for (const m of unknown) if (!out.has(m)) out.set(m, ANSWER_UNCONFIRMED);
  return out;
};

/** A copy of an answer the note says someone other than `userId` asked for. */
const isCopyOfAnothers = (m: ViewerMessage, userId: string): boolean =>
  (m as { copied?: unknown }).copied === true &&
  isAnswer(m) &&
  (notedAuthorOf(m) ?? userId) !== userId;

/** Such a copy that lists what its run read: judged by all of the list, as in the chat it was copied from. */
const isListedCopyOfAnothers = (m: ViewerMessage, userId: string): boolean =>
  isCopyOfAnothers(m, userId) &&
  ((m as { sourcesRead?: unknown }).sourcesRead ?? null) !== null;

/** A stored answer's label, beside its lists: what it names that they don't (`namedByLabelAlone`). */
export interface NamedByLabel {
  seq: number;
  /** The version of the answer the label is of. */
  labelVer: string | undefined;
  recordIds: readonly string[];
  /** It names a live item, which no record check decides. */
  unknown: boolean;
  /** It names all that reached the answer, the answers it was given too: none before it adds to that. */
  whole: boolean;
  /** The row keeps no list of what its run read, so nothing else tells a later answer was given a live item of it. */
  unlisted: boolean;
}

const labelledAlone = (row: LabelledAnswerRow): NamedByLabel => {
  const label = parseTurnLabel(row.label);
  return {
    seq: row.seq,
    labelVer: row.labelVer,
    recordIds: namedByLabelAlone(row),
    unknown: (label?.sources ?? []).some((source) => source.kind === 'live'),
    whole: label?.complete === true,
    unlisted: parseSourcesRead(row.sourcesRead) === undefined,
  };
};

/** The labels of each chat read so far, up to the place `last`. */
type LabelsOfChats = Map<
  string,
  { last: number; labels: Promise<readonly NamedByLabel[]> }
>;

/** Where an answer is in its chat, and what the labels of that chat's answers name alone, up to there or further. */
interface LabelsFor {
  seq: number;
  labels: readonly NamedByLabel[];
}

/**
 * What the stored labels of the chats `answers` are in name alone, for each of them; null for one whose chat or place
 * in it was not read in time, or that was written again or removed since it was read. One with no id is no stored row
 * and has nothing here: what its run read is on it.
 */
const namedByLabelsOf = async <M extends ViewerMessage>(
  viewer: Viewer,
  answers: readonly M[],
  known: Readable,
  opts: { sessionId?: string; placesOf?: PlacesOf; deadline: number },
): Promise<ReadonlyMap<M, LabelsFor | null>> => {
  const out = new Map<M, LabelsFor | null>();
  const unread = (error: unknown, of: readonly M[]): void => {
    known.storeUnread = true;
    logger.warn('conversation.answer_labels_unread', {
      org_id: viewer.orgId,
      error_type: error instanceof Error ? error.name : typeof error,
    });
    for (const m of of) out.set(m, null);
  };
  const placed = new Map<string, Array<{ m: M; seq: number }>>();
  const unplaced = new Map<string, M>();
  for (const m of answers) {
    const id = idOfValue(m._id) ?? '';
    const sessionId =
      idOfValue((m as { sessionId?: unknown }).sessionId) ?? opts.sessionId;
    const seq = seqOf(m);
    const place =
      sessionId !== undefined && seq !== undefined
        ? { sessionId, seq }
        : known.places?.get(id);
    if (place !== undefined) addTo(placed, place.sessionId, { m, ...place });
    else if (isValidId(id)) unplaced.set(id, m);
  }
  if (unplaced.size > 0) {
    const placesOf = opts.placesOf ?? storedPlacesOf(viewer.orgId);
    try {
      const places = await askBefore(opts.deadline, () =>
        placesOf([...unplaced.keys()]),
      );
      for (const [id, m] of unplaced) {
        const place = places.get(id);
        if (place !== undefined) {
          addTo(placed, place.sessionId, { m, ...place });
          continue;
        }
        // Removed since its words were read, as below.
        known.storeUnread = true;
        out.set(m, null);
      }
    } catch (error) {
      unread(error, [...unplaced.values()]);
    }
  }
  const read: LabelsOfChats = (known.namedByLabels ??=
    new Map() as LabelsOfChats);
  await mapWithConcurrency(
    [...placed],
    LABEL_READS,
    async ([sessionId, rows]) => {
      const last = Math.max(...rows.map(({ seq }) => seq));
      let held = read.get(sessionId);
      if (held === undefined || held.last < last) {
        const labels = askBefore(opts.deadline, () =>
          getConversationRepository().listLabelledAnswers(
            viewer.orgId,
            sessionId,
            last,
          ),
        ).then((found) => found.map(labelledAlone));
        held = { last, labels };
        read.set(sessionId, held);
      }
      try {
        const labels = await held.labels;
        for (const { m, seq } of rows) {
          // None on both sides is a match: a row from before there were versions, not written again since.
          const inHand = (m as { labelVer?: string | null }).labelVer;
          const own = labels.find((label) => label.seq === seq);
          if (
            own !== undefined &&
            (own.labelVer ?? undefined) === (inHand ?? undefined)
          ) {
            out.set(m, { seq, labels });
            continue;
          }
          // Written again or removed between the two reads: there is no label of the words in hand. The next read has both.
          known.storeUnread = true;
          read.delete(sessionId);
          out.set(m, null);
        }
      } catch (error) {
        read.delete(sessionId);
        unread(
          error,
          rows.map(({ m }) => m),
        );
      }
    },
  );
  return out;
};

/**
 * Hides, for `viewer`, every answer that used a record they cannot read, and
 * redacts what they cannot read in the messages of conversations they do not
 * own. `ownerOf` gives a message's conversation owner. One batched access check
 * covers the whole list: a call to the query service per ACCESS_CHECK_BATCH record ids, or per
 * ACCESS_CHECK_URL_BATCH addresses.
 */
export const redactMessagesFor = async <M extends ViewerMessage>(
  appConfig: AppConfig,
  viewer: Viewer,
  messages: M[],
  ownerOf: (message: M) => string | undefined,
  opts: RedactOptions<M> = {},
): Promise<M[]> => {
  const { timeoutMs, fresh } = opts;
  const known = opts.known ?? newReadable();
  // The labels, what an agent can open and the access check share one time. Not kept on `known`, which a later read may
  // share.
  const began = Date.now();
  const left = (budget: number): number =>
    Math.max(0, began + budget - Date.now());
  const isOthers = (m: M): boolean => ownerOf(m) !== viewer.userId;
  // The user's own files and filters (the question's, and a card reply's) are used by the turn's
  // answer too; a stopped answer stores none.
  const checked =
    opts.cardsOnly === true
      ? []
      : messages.filter(
          (m) => isOthers(m) || isAnswer(m) || m.messageType === 'user_query',
        );
  // Card options that name a record, on any row: each reader sees only the ones they can read.
  const cardRecordIds = [
    ...messages.flatMap(cardOptionRecordIds),
    ...messages.flatMap(answerChoiceRecordIds),
  ];
  // Another person's block of answer choices is dropped whether or not its options name a record.
  const othersChoices = messages.some(
    (m) => isOthers(m) && 'answerChoices' in (m as { answerChoices?: unknown }),
  );
  // Another person's answer to a card is withheld below even when nothing is asked of the access service.
  const othersReplies = messages.some((m) => isOthers(m) && answersACard(m));
  if (
    checked.length === 0 &&
    cardRecordIds.length === 0 &&
    !othersChoices &&
    !othersReplies &&
    !opts.leadUnknown &&
    !opts.trailUnknown
  )
    return messages;

  const keptAsk = checked
    .filter(
      (m) =>
        !isOthers(m) &&
        !('sourcesRead' in m) &&
        m._id != null &&
        (m.parts ?? []).some(isKeptAnswer),
    )
    .map((m) => String(m._id));
  const keptReads =
    keptAsk.length === 0
      ? undefined
      : await conversationExtensions().views.readsOfRows?.(
          viewer.orgId,
          keptAsk,
        );
  /** A row with what its run read, where only the store holds it. */
  const withReads = (m: M): M => {
    const sourcesRead = keptReads?.get(String(m._id));
    return sourcesRead === undefined ? m : { ...m, sourcesRead };
  };
  // The reader's token is limited to some knowledge, and this is not an answer that same limit gave them.
  const limit = knowledgeLimitOf(viewer.userId);
  const beyondLimit = (m: M): boolean =>
    limit !== undefined &&
    (isOthers(m) ||
      !madeWithin(
        (withReads(m) as { sourcesRead?: unknown }).sourcesRead,
        limit,
      ));
  const saidForAnother = (m: M): boolean =>
    isOthers(m) ||
    isListedCopyOfAnothers(m, viewer.userId) ||
    (opts.askedBy?.(m) ?? viewer.userId) !== viewer.userId;
  // Judged by all its run read, cited or not.
  const judgedWhole = (m: M): boolean => saidForAnother(m) || beyondLimit(m);
  // The harness decided this message's citations for this viewer: the ones it showed are readable.
  const decided = (m: M): boolean =>
    isOthers(m) && opts.citationsDecided?.(m) === true;
  // Citations stored as bare ids (archives) are resolved to their record here.
  const bare = new Set<string>();
  for (const m of checked) {
    for (const c of m.citations ?? []) {
      const d = citedDoc(c);
      if (typeof d === 'string') bare.add(d);
    }
  }
  const docOfCitation = new Map<string, CitedMeta>();
  if (bare.size > 0) {
    const docs = await getConversationRepository().getCitations(
      [...bare],
      viewer.orgId,
    );
    for (const d of docs) {
      const meta = d.metadata as CitedMeta | undefined;
      if (d._id) docOfCitation.set(d._id, meta ?? {});
    }
  }
  const metaOf = (c: CitationEntry | null): CitedMeta | undefined => {
    const d = citedDoc(c);
    return typeof d === 'string' ? docOfCitation.get(d) : d?.metadata;
  };
  // A file a harness tool read straight from its connector (P1b C-18) names a temporary `live:` id, never a
  // record key: the query service's record check cannot decide it, only the harness's per-viewer check can.
  const isLive = (c: CitationEntry | null): boolean =>
    metaOf(c)?.recordId?.startsWith(LIVE_RECORD_ID_PREFIX) === true;
  // A web search result stores its page address as `recordId`: that names no record.
  const recordIdOf = (c: CitationEntry | null): string | undefined => {
    const meta = metaOf(c);
    if (isPage(meta)) return undefined;
    const id = meta?.recordId;
    return id === undefined || id === '' || isLive(c) ? undefined : id;
  };
  // A web citation names an address instead of a record. A web search result is checked by its
  // page address (its `webUrl` adds a text fragment no stored record matches); `webUrl` is shown.
  const webUrlOf = (c: CitationEntry | null): string | undefined => {
    const meta = metaOf(c);
    const url =
      isPage(meta) && (meta?.recordId ?? '') !== ''
        ? meta?.recordId
        : meta?.webUrl;
    return recordIdOf(c) === undefined &&
      !isLive(c) &&
      url !== undefined &&
      url !== ''
      ? url
      : undefined;
  };

  // The viewer's own answer to the question that opened its turn, when that is another person's: its run was given none of
  // the picks and references the viewer can't open (`questionAskedAgain`). Only a row that names its asker and that
  // question says so; a copy's answers were made for someone else.
  const openedBy = new Map<M, M>();
  messages.reduce<M | undefined>((opener, m) => {
    if (startsTurn(m)) return m;
    if (opener !== undefined) openedBy.set(m, opener);
    return opener;
  }, undefined);
  const isAskedAgain = (m: M): boolean => {
    const row = m as {
      copied?: unknown;
      requestedBy?: unknown;
      inReplyTo?: unknown;
    };
    const question = openedBy.get(m);
    return (
      isAnswer(m) &&
      !judgedWhole(m) &&
      row.copied !== true &&
      idOfValue(row.requestedBy) === viewer.userId &&
      question !== undefined &&
      isOthers(question) &&
      idOfValue(row.inReplyTo) !== undefined &&
      idOfValue(row.inReplyTo) === idOfValue(question._id)
    );
  };
  // Judged by all its run read. A model's history is told every row as its sender's own, and one that names someone else
  // is still theirs.
  const readWhole = (m: M): boolean =>
    judgedWhole(m) || (opts.agentReadsCount === true && ofAnother(m));
  // A copy shown to its reader that lists what its run read, but not what it was given, goes by that list, as the answer it
  // was made from does, and only while each answer before it is shown (`repeatsOlder`). Only for the person whose chat it
  // is, with no knowledge limit: a copy names nobody as its asker, one in a chat handed over names who had it before. Not
  // in a model's history (`askedBy`).
  const goesByRead = (m: M): boolean =>
    opts.askedBy === undefined &&
    limit === undefined &&
    !isOthers(m) &&
    actorNamedBy(m) === undefined &&
    isListedCopyOfAnothers(m, viewer.userId) &&
    ((m as { sourcesGiven?: unknown }).sourcesGiven ?? null) === null &&
    (m.messageType !== 'error' || keepsAnswerText(m));
  // What a row's run read, cited or not: its text may state any of it (`SourcesRead`).
  const readBy = (m: M): { ids: string[]; unknown: boolean } => {
    const stored = (m as { sourcesRead?: unknown }).sourcesRead;
    // Its steps count beside its list, whenever it was stored: both must allow it. Not for the asker's own answers.
    // Where its label decided it, the same was asked there already, with what the label itself names taken into account.
    const whole = readWhole(m);
    const asked =
      whole &&
      opts.known?.heldAgainstSteps?.has(idOfValue(m._id) ?? '') === true;
    const parts = opts.known?.storedSteps?.get(idOfValue(m._id) ?? '');
    const unnamed =
      whole && !asked && usedUnnamed(parts === undefined ? m : { ...m, parts });
    const copied = (m as { copied?: unknown }).copied === true;
    // A copy made before copies kept what its run read and was given can't say either, unless it goes by what it read.
    // In a model's history that holds for a failed answer's text too; a bare error is the product's own words.
    if (
      copied &&
      (m.messageType === 'bot_response' ||
        (opts.askedBy !== undefined &&
          m.messageType === 'error' &&
          keepsAnswerText(m))) &&
      givenOf(m) === undefined &&
      !goesByRead(m)
    )
      return { ids: [], unknown: true };
    // None is "not known". A run that read nothing says so with an empty list, since `sourcesGiven` is kept too; an
    // older answer could not, and is judged by what it cites.
    if (stored === undefined || stored === null)
      return {
        ids: [],
        unknown:
          unnamed ||
          (m.messageType === 'bot_response' && givenOf(m) !== undefined),
      };
    const read = parseSourcesRead(stored);
    if (read === undefined) return { ids: [], unknown: true };
    // A live item's temporary id names no record the query service can decide.
    const live = read.recordIds.some((id) =>
      id.startsWith(LIVE_RECORD_ID_PREFIX),
    );
    return {
      ids: (whole ? read.recordIds : readByAsker(read)).filter(
        (id) => !id.startsWith(LIVE_RECORD_ID_PREFIX),
      ),
      // The asker's own live reads are theirs, as their live citations are.
      unknown: unnamed || (live && whole) || (!read.complete && !asked),
    };
  };
  const readOf = (m: M): { ids: string[]; unknown: boolean } =>
    isAnswer(m) && readWhole(m)
      ? readBy(withReads(m))
      : { ids: [], unknown: false };
  // The asker's own run that ended without citations keeps answers it gave before: they are judged by what the run read.
  // An answer's text a redaction emptied has nothing to judge, and a row judged whole already is.
  const keptReadOf = (m: M): { ids: string[]; unknown: boolean } =>
    !readWhole(m) && (m.parts ?? []).some(isKeptAnswer)
      ? readBy(withReads(m))
      : { ids: [], unknown: false };

  // Card and answer-choice options whose record a memo settled before this render: that answer may predate a revocation, so this
  // render asks them again and shows and names them only from that answer. Model history (`noNames`) does not.
  const staleCardIds =
    opts.noNames === true || known === undefined
      ? []
      : [...new Set(cardRecordIds)].filter(
          (id) =>
            known.asked.has(`i:${id}`) &&
            known.pending?.has(`i:${id}`) !== true,
        );
  // A model's history is judged as if every row were its sender's own: a row that names someone else is still theirs.
  // Not by `askedBy`: that judges a row itself, this also says whose hidden answer a later one may repeat, and there a
  // row that is nobody's counts as the viewer's.
  const ofAnother = (m: M): boolean => isAnothers(m, viewer.userId, ownerOf(m));
  // What earlier answers its run was given used: it may repeat any of it, whoever asked.
  const givenOf = (m: M): SourcesGiven | undefined =>
    isAnswer(m)
      ? parseSourcesGiven((m as { sourcesGiven?: unknown }).sourcesGiven)
      : undefined;
  const givenIds = (m: M): string[] => {
    const given = givenOf(m);
    return [
      ...(given?.recordIds ?? []),
      ...(ofAnother(m) || judgedWhole(m) ? (given?.read ?? []) : []),
    ];
  };

  // What the viewer's own answer that shows no source is judged by (`readUnshown`).
  const fromAsker = broughtByAsker(
    messages,
    viewer.userId,
    opts.askedBy as ((message: ViewerMessage) => string) | undefined,
  );
  const unshownOf = (m: M): string[] =>
    isOthers(m)
      ? []
      : readUnshown(withReads(m), fromAsker, opts.agentChat === true);

  // All that the run of such an answer read and was given; undefined when the row doesn't say it for certain.
  const readAgain = (m: M): string[] | undefined => {
    if (!isAskedAgain(m)) return undefined;
    const read = parseSourcesRead(
      (withReads(m) as { sourcesRead?: unknown }).sourcesRead,
    );
    const given = givenOf(m);
    return read?.complete === true &&
      read.asAgent !== true &&
      !read.recordIds.some((id) => id.startsWith(LIVE_RECORD_ID_PREFIX)) &&
      given?.complete === true &&
      given.readCut !== true
      ? [...read.recordIds, ...given.recordIds, ...(given.read ?? [])]
      : undefined;
  };

  // A deleted record whose redaction finished everywhere removed the answer that used it (`sourceRemoved`): that is
  // no access loss, so the answer is judged on its other sources. The row (a deleted citation, or a removed source it
  // read) and the store must both say so; a redaction still pending, or not yet finished, still hides the answer.
  // Each row qualifies only its own ids, and only with proof in the text it returns: another row, or this row as read
  // before a pass rewrote it, still holds the record and is judged as before.
  const removedFrom = (m: M): boolean =>
    (m as { sourceRemoved?: unknown }).sourceRemoved === true;
  // Beside its lists, an answer judged by all its run read, or a copy of someone else's, counts every source its label
  // names. One without a whole label counts what the labels of the answers before it name alone too: it may have been
  // given those, and its lists not say.
  const byLabelToo = messages.filter(
    (m) =>
      isAnswer(m) &&
      (readWhole(m) || isCopyOfAnothers(m, viewer.userId)) &&
      fresh?.(m) !== true &&
      !isBareError(m),
  );
  const labels = await namedByLabelsOf(viewer, byLabelToo, known, {
    sessionId: opts.sessionId,
    placesOf: opts.placesOf,
    deadline: known.deadline ?? began + (timeoutMs ?? TURN_READ_TIMEOUT_MS),
  });
  const ownLabels = new Map<M, NamedByLabel>();
  /** What those labels name alone and an answer here counts, for the one check below. */
  const labelledIds = new Set<string>();
  for (const [m, at] of labels) {
    if (at === null) continue;
    const own = at.labels.find(({ seq }) => seq === at.seq);
    if (own !== undefined) ownLabels.set(m, own);
    for (const { seq, recordIds } of at.labels)
      if (seq === at.seq || (seq < at.seq && own?.whole !== true))
        for (const id of recordIds) labelledIds.add(id);
  }
  const goneAsked = new Set<string>();
  for (const m of checked) {
    for (const c of m.citations ?? [])
      if (metaOf(c)?.recordDeleted === true) {
        const id = recordIdOf(c);
        if (id !== undefined) goneAsked.add(id);
      }
    if (removedFrom(m))
      for (const id of [
        ...readOf(m).ids,
        ...(ownLabels.get(m)?.recordIds ?? []),
        ...unshownOf(m),
        ...givenIds(m),
      ])
        goneAsked.add(id);
  }
  const gone = new Set(
    goneAsked.size === 0
      ? []
      : await getConversationRepository().listRedactedRecordIds(
          viewer.orgId,
          [...goneAsked],
          {
            finished: true,
          },
        ),
  );

  // One batched check for every record the viewer is shown a reference to. It never asks for provenance: the
  // verdicts take the time they take without it, and `withShownProvenance` adds it after them.
  // Beside it, for what a service agent read as itself, whether the agent still can.
  const saidReads = messages.map(withReads);
  const agentReads = agentReadsCheck(
    appConfig,
    viewer,
    saidReads,
    ownerOf as (message: ViewerMessage) => string | undefined,
    {
      ...(opts as RedactOptions<ViewerMessage>),
      known,
      ...(timeoutMs !== undefined && { timeoutMs: left(timeoutMs) }),
    },
  );
  const readable = await readableRecordIds(
    appConfig,
    viewer,
    [
      ...labelledIds,
      ...checked.flatMap((m) => [
        ...readOf(m).ids,
        ...(readAgain(m) ?? []),
        ...keptReadOf(m).ids,
        ...unshownOf(m),
        ...givenIds(m),
        ...(givenOf(m)?.picked ?? []),
        ...(givenOf(m)?.unopened ?? []),
        // What `leftOutOfHistory` reads next, in the same request.
        ...(opts.agentReadsCount === true && isAnswer(m)
          ? [...recordsRead(m), ...readGiven(m)]
          : []),
        ...(decided(m) ? [] : (m.citations ?? []).map(recordIdOf)),
        ...(m.attachments ?? []).map((a) => a?.recordId),
        ...(m.referenceData ?? []).flatMap((e) => {
          const id = e?.recordId ?? (e ? refMeta(e) : undefined);
          return id === undefined || id === '' ? [] : [id];
        }),
        ...sourceIdsOf(m.appliedFilters),
      ]),
      ...cardRecordIds,
    ] as string[],
    checked.flatMap((m) => [
      ...(m.referenceData ?? []).map((e) => e?.webUrl ?? ''),
      ...(m.citations ?? []).map((c) => webUrlOf(c) ?? ''),
      ...(givenOf(m)?.urls ?? []),
    ]),
    known,
    left(timeoutMs ?? ACCESS_CHECK_TIMEOUT_MS),
  );
  const lostToAgents = await agentReads;
  const agentLost = new Map(
    messages.map((m, i) => [m, lostToAgents.get(saidReads[i] as M)]),
  );
  const ok = (id?: string): boolean => id !== undefined && readable.ids.has(id);
  // A failed call leaves them unreadable here, and the rest of the card follows this render's own answer.
  const recheck =
    staleCardIds.length === 0
      ? undefined
      : await readableRecordIds(
          appConfig,
          viewer,
          staleCardIds,
          [],
          {
            ...newReadable(),
            // Within the read's own bounds: its one deadline, and no one asked when its reader is no one.
            ...(known?.askNoOne === true && { askNoOne: true as const }),
            ...(known?.deadline !== undefined && { deadline: known.deadline }),
          },
          timeoutMs,
        );
  const answerOf = (id: string): Readable =>
    recheck !== undefined && staleCardIds.includes(id) ? recheck : readable;
  const cardOk = (id?: string): boolean =>
    id !== undefined && answerOf(id).ids.has(id);
  // Neither readable nor settled: the check failed or ran out of time. Model history is told nothing of it.
  const cardUnchecked = (id: string): boolean =>
    opts.noNames !== true &&
    !answerOf(id).ids.has(id) &&
    !answerOf(id).asked.has(`i:${id}`);
  for (const id of new Set(cardRecordIds)) {
    if (id !== '' && cardUnchecked(id))
      (known.uncheckedCardRecords ??= new Set()).add(id);
  }
  // A card option shows its record's current name, read by this reader's check; blank or model history: none.
  const nameOf = (id: string): string | undefined => {
    if (opts.noNames === true || !cardOk(id)) return undefined;
    const name = answerOf(id).names.get(id)?.trim();
    return name === undefined || name === '' ? undefined : name;
  };
  const shownProvenance =
    opts.provenance === true && viewer.connectionLimit !== undefined
      ? readable.provenance
      : new Map<string, Provenance>();
  const addProvenance = (
    cs: Array<CitationEntry | null>,
  ): Array<CitationEntry | null> =>
    cs.map((c) => withCitationProvenance(c, shownProvenance));
  // An address no record is stored at is a plain web reference, shown as it is.
  const okUrl = (u?: string): boolean =>
    u !== undefined && (readable.urls.has(u) || readable.unmatched.has(u));
  // A source a question picked that no longer exists, where the check tells.
  const { deleted } = readable as Readable & { deleted?: ReadonlySet<string> };
  const pickedAndDeleted = (id: string): boolean =>
    opts.agentReadsCount !== true && deleted?.has(id) === true;
  // What a message used: record ids, and addresses where a reference has no record id. An address
  // no record is stored at (a public web page) is no record the viewer could have lost. A stored
  // citation that cannot be read at all (its row is gone) is unknown, never "record-free".
  const usedBy = (
    m: M,
    // What a service agent's run read as the agent (`readAsServiceAgent`): not the viewer's to have lost.
    agentRead?: ReadonlySet<string>,
  ): {
    ids: string[];
    urls: string[];
    /** What the message named as filters. */
    filters: string[];
    unknown: boolean;
    /** Something it was made with that no list names. */
    unnamed: boolean;
    denied: boolean;
  } => {
    const ids: string[] = [];
    const urls: string[] = [];
    let unknown = false;
    // Rows can reach this view already shaped for the reader (the detail names a question's sources first), with
    // what they can't open replaced by a marker: the source is still there, and still unreadable to them.
    let denied =
      (m.referenceData ?? []).some(isMarker) ||
      filterLists(m.appliedFilters).some(([, l]) => l.some(isMarker));
    for (const c of m.citations ?? []) {
      if (c === null) continue;
      // The harness's check ran and withheld it: the reader may not open its source, a settled answer. When
      // that check could not be made, every citation is withheld and the read says so (`checkFailed`).
      if (decided(m) && alreadyWithheld(c) && opts.checkFailed !== true) {
        // One whose source nothing verifies (a live item with no indexed copy) leaves the answer unconfirmed.
        if (
          (c.citationData as { unverifiable?: unknown }).unverifiable === true
        )
          unknown = true;
        else denied = true;
        continue;
      }
      // The harness's check shows every page; its address is still judged here, as on any other message.
      if (decided(m) && !alreadyWithheld(c) && !isPage(metaOf(c))) continue;
      // The owner's own live reads are theirs, as C-6 leaves them; another reader's are unconfirmed without the harness's check.
      if (isLive(c)) {
        if (judgedWhole(m)) unknown = true;
        continue;
      }
      const id = recordIdOf(c);
      const url = webUrlOf(c);
      if (id !== undefined && agentRead?.has(id) === true) continue;
      if (id !== undefined) {
        const removed =
          metaOf(c)?.recordDeleted === true && gone.has(id) && isEmptied(m);
        if (!removed) ids.push(id);
      } else if (url !== undefined) {
        if (!readable.unmatched.has(url)) urls.push(url);
      } else if (metaOf(c) === undefined) unknown = true;
    }
    for (const a of m.attachments ?? [])
      if ((a?.recordId ?? '') !== '') ids.push(a?.recordId as string);
    for (const e of m.referenceData ?? []) {
      if (!e) continue;
      const id = e.recordId ?? refMeta(e) ?? '';
      if (id !== '' && agentRead?.has(id) === true) continue;
      if (id !== '') ids.push(id);
      else if (
        (e.webUrl ?? '') !== '' &&
        !readable.unmatched.has(e.webUrl ?? '')
      )
        urls.push(e.webUrl as string);
    }
    const filters = filterLists(m.appliedFilters).flatMap(([, l]) =>
      l.flatMap(refIds),
    );
    const read = readOf(m);
    // A record only read is proved gone by the answer cleared whole.
    const labelled = ownLabels.get(m);
    ids.push(
      ...[...read.ids, ...(labelled?.recordIds ?? [])].filter(
        (id) => !(isEmptied(m) && gone.has(id)),
      ),
    );
    let isUnnamed = read.unknown || labelled?.unknown === true;
    const given = givenOf(m);
    if (given !== undefined) {
      const isWhole = ofAnother(m) || judgedWhole(m);
      ids.push(
        ...givenIds(m).filter((id) => !(isEmptied(m) && gone.has(id))),
        ...(given.picked ?? []),
        ...(isWhole ? (given.unopened ?? []) : []),
      );
      urls.push(
        ...(given.urls ?? []).filter((url) => !readable.unmatched.has(url)),
      );
      // Too many to keep: its asker is judged by their chat's earlier answers (`mayRepeat`).
      const byChat = given.tooMany === true && !isWhole;
      if (
        (!given.complete && !byChat) ||
        (isWhole &&
          given.readCut === true &&
          given.allNamed !== true &&
          (given.olderText !== true || hasUnnamedResults(m)))
      )
        isUnnamed = true;
    }
    return {
      ids,
      urls,
      filters,
      unknown: unknown || isUnnamed,
      // No check to come can decide it, unlike a source the check did not answer for.
      unnamed: isUnnamed,
      denied,
    };
  };
  // Turns: a question that opens one, up to the next. A turn's rows go with its hidden answer
  // wherever they sit (the live path saves a card before its answer, a regeneration after it).
  const turnOf: number[] = [];
  type TurnDeps = Omit<ReturnType<typeof usedBy>, 'unknown' | 'unnamed'>;
  const noDeps = (): TurnDeps => ({
    ids: [],
    urls: [],
    filters: [],
    denied: false,
  });
  const turnDeps: TurnDeps[] = [noDeps()];
  // The same, with only the sources the asker named with @ among the questions' filters (`namedByAsker`).
  const namedDeps: TurnDeps[] = [noDeps()];
  // What the viewer brought to the chat themself, with @ or as a file, counts whoever a later run read it as. What
  // someone else brought, the agent or the viewer may open (`agentReadsCheck`).
  const brought = new Set<string>();
  // The same as `turnDeps`, without what another person's question that opened the turn picked and referred to; its files count.
  const againDeps: TurnDeps[] = [noDeps()];
  // The turns whose question was stored with what its Slack thread says: nothing names what those words came from.
  const threadTurns = new Set<number>();
  let turn = 0;
  const addTo = (
    into: TurnDeps[],
    { ids, urls, filters, denied }: TurnDeps,
  ): void => {
    const deps = into[turn] ?? noDeps();
    deps.ids.push(...ids);
    deps.filters.push(...filters);
    deps.urls.push(...urls);
    deps.denied ||= denied;
    into[turn] = deps;
  };
  for (const m of messages) {
    if (startsTurn(m)) {
      turn += 1;
      turnDeps[turn] = noDeps();
      namedDeps[turn] = noDeps();
      againDeps[turn] = noDeps();
    }
    if (m.messageType === 'user_query') {
      if (typeof m.content === 'string' && opensWithThreadText(m.content))
        threadTurns.add(turn);
      const all = usedBy(m);
      const named = usedBy({
        ...m,
        appliedFilters: namedByAsker(m.appliedFilters) as object | undefined,
      });
      addTo(turnDeps, all);
      addTo(
        againDeps,
        startsTurn(m) && isOthers(m)
          ? usedBy({ ...m, appliedFilters: undefined, referenceData: [] })
          : all,
      );
      addTo(namedDeps, { ...named, denied: named.denied || all.denied });
      if (
        (opts.askedBy?.(m) ?? actorNamedBy(m) ?? viewer.userId) ===
        viewer.userId
      )
        for (const id of [...named.ids, ...named.filters]) brought.add(id);
    }
    turnOf.push(turn);
  }
  const notKnownOwn =
    threadTurns.size === 0
      ? new Map<M, never>()
      : await copiedQuestions(
          messages.filter(
            (m, i) =>
              m.messageType === 'user_query' && threadTurns.has(turnOf[i] ?? 0),
          ),
          viewer,
          opts.sessionId,
          known.deadline ?? Date.now() + (timeoutMs ?? TURN_READ_TIMEOUT_MS),
        );
  const copiedThreadTurns = new Map<number, 'copied' | 'unread'>();
  messages.forEach((m, i) => {
    const why = notKnownOwn.get(m);
    if (why !== undefined) copiedThreadTurns.set(turnOf[i] ?? 0, why);
    const id = idOfValue(m._id);
    if (
      id !== undefined &&
      m.messageType === 'user_query' &&
      typeof m.content === 'string' &&
      opensWithThreadText(m.content) &&
      (why !== undefined || isOthers(m))
    )
      (known.othersThreads ??= new Set()).add(id);
  });
  const readForAsker = (m: M): ReadonlySet<string> | undefined => {
    if (judgedWhole(m)) return undefined;
    const byLabel = readAsServiceAgent(m);
    // The label's own check decides such an answer for a model's history (`agentReadsCount`).
    if (byLabel !== undefined && opts.agentReadsCount === true)
      return undefined;
    const read =
      byLabel ??
      readAsAgent((withReads(m) as { sourcesRead?: unknown }).sourcesRead);
    return read && new Set([...read].filter((id) => !brought.has(id)));
  };
  // An answer that says nothing of where it came from. A bare error is the product's own words.
  const namesNoSource = (m: M): boolean =>
    (m.citations ?? []).length === 0 &&
    (parseSourcesRead((withReads(m) as { sourcesRead?: unknown }).sourcesRead)
      ?.recordIds.length ?? 0) === 0 &&
    !(m.messageType === 'error' && (m.parts ?? []).length === 0);
  // What the viewer brought themselves. A row that names nobody does not say so in another person's chat, nor when copied.
  const broughtByViewer = broughtByAsker(
    messages.filter((m) => !isOthers(m) && isAskedBy(m, viewer.userId)),
  );
  // The sources the asker's own run opened for them: what the answer cites, what the run read as them, and what they
  // brought. One that only a service agent, or an earlier answer, had read may never have been open to them, so its
  // deletion is not told.
  const openedForAsker = (m: M): ReadonlySet<string | undefined> => {
    // A row that comes without what its run read is looked up, as it is to judge the answer.
    const read = withReads(m);
    const told = recordsTold(read);
    // An agent's chat may not say whom a run read as: there only what `unshownOf` counts.
    const ownReads =
      opts.agentChat === true
        ? unshownOf(m)
        : (parseSourcesRead((read as { sourcesRead?: unknown }).sourcesRead)
            ?.recordIds ?? []);
    return new Set([
      ...(m.citations ?? []).map(recordIdOf),
      ...broughtByViewer,
      ...(readsAsAgent(read) ? [] : ownReads.filter((id) => !told.has(id))),
    ]);
  };
  // A record published to the viewer counts for their own answers alone.
  const publishedFor = (
    m: M,
  ): Record<'isPublished' | 'mayBePublished', (id: string) => boolean> => {
    const mine =
      !isOthers(m) &&
      (opts.askedBy?.(m) ?? viewer.userId) === viewer.userId &&
      isAskedBy(m, viewer.userId);
    return {
      isPublished: (id) => mine && readable.published?.has(id) === true,
      mayBePublished: (id) =>
        mine && readable.publishedUnread?.has(id) === true,
    };
  };
  /** Turns with a question still open: unconfirmed anywhere else, a row stays so (`Readable.unconfirmable`). */
  const open = new Set<number>();
  const verdictOf = (m: M, t: number): HiddenMarker | null => {
    // A service agent's run searches as the agent, and its users read what it found: the viewer's own answer of one is
    // judged without what its label, or its `sourcesRead`, says the run read as the agent. In an agent's chat
    // (`agentChat`), or on a service agent's answer, the viewer's own answer is judged without the agent's own
    // knowledge in its turn's question filters. Sources the asker named with @, files, and anything else the answer
    // names still count.
    const agentRead = readForAsker(m);
    const own = usedBy(m, agentRead);
    if (copiedThreadTurns.has(t) || (threadTurns.has(t) && ofAnother(m)))
      own.unknown = own.unnamed = true;
    const named =
      agentRead !== undefined || (opts.agentChat === true && !judgedWhole(m));
    // A picked source counts for another person's answer also when it is deleted, in an agent's chat too.
    if (named && ofAnother(m))
      own.ids.push(...(turnDeps[t]?.filters ?? []).filter(pickedAndDeleted));
    const strict = judgedBy(m, t, own, (named ? namedDeps : turnDeps)[t]);
    // Also when a source it was not given could not be checked: all that its run did read is checked on its own.
    const read =
      strict !== null && strict !== ANSWER_DELETED ? readAgain(m) : undefined;
    const again = againDeps[t];
    return read === undefined || again === undefined
      ? strict
      : judgedBy(m, t, own, { ...again, ids: [...again.ids, ...read] });
  };
  const judgedBy = (
    m: M,
    t: number,
    own: ReturnType<typeof usedBy>,
    deps: TurnDeps | undefined,
  ): HiddenMarker | null => {
    // A source its question picked that was closed to the asker as they asked gave their answer nothing, unless the
    // run read it after all. A service agent's run searches as the agent and may have read it.
    const unopened = new Set(
      ofAnother(m) || judgedWhole(m) || mayReadAsAgent(m, opts.agentKey)
        ? []
        : stillUnopened(givenOf(m), withReads(m)),
    );
    const ids = [
      ...own.ids,
      ...own.filters,
      ...(deps?.ids ?? []),
      ...(deps?.filters ?? []).filter((id) => !unopened.has(id)),
    ];
    const urls = [...own.urls, ...(deps?.urls ?? [])];
    for (const id of unshownOf(m))
      if (!(isEmptied(m) && gone.has(id))) ids.push(id);
    const { isPublished, mayBePublished } = publishedFor(m);
    // What the run read as a service agent, or was given so: the agent itself has to be able to open it still.
    const byAgent = agentLost.get(m);
    // A settled denial hides the answer whatever else could not be checked. A deleted record is one: whether its asker
    // could still open it before is not known.
    if (
      byAgent === ANSWER_LOST ||
      (beyondLimit(m) && namesNoSource(m) && fresh?.(m) !== true) ||
      own.denied ||
      deps?.denied === true
    )
      return ANSWER_LOST;
    const closed = ids.filter(
      (id) =>
        readable.asked.has(`i:${id}`) &&
        !ok(id) &&
        !isPublished(id) &&
        !mayBePublished(id),
    );
    const closedUrls = urls.filter(
      (u) => readable.asked.has(`u:${u}`) && !okUrl(u),
    );
    const unasked =
      byAgent !== undefined ||
      ids.some((id) => !readable.asked.has(`i:${id}`) || mayBePublished(id)) ||
      urls.some((u) => !readable.asked.has(`u:${u}`));
    const unverified = own.unknown || unasked;
    if (closed.length > 0 || closedUrls.length > 0) {
      // The asker is told of a deletion only when it alone hides their answer, nothing is left unchecked, and the answer
      // itself used all that is closed: a source only the question names, or an earlier answer, is told like one they
      // can't open, whether it is missing or not accessible.
      const opened = openedForAsker(m);
      const used = new Set([
        ...(m.citations ?? []).map(recordIdOf),
        ...(parseSourcesRead(
          (withReads(m) as { sourcesRead?: unknown }).sourcesRead,
        )?.recordIds ?? []),
      ]);
      const isDeleted = (id?: string): boolean =>
        id !== undefined &&
        used.has(id) &&
        opened.has(id) &&
        readable.deleted?.has(id) === true;
      // The address of a deleted record it cites is that record's.
      const deletedAt = new Set(
        (m.citations ?? [])
          .filter((c) => isDeleted(recordIdOf(c)))
          .map((c) => metaOf(c)?.webUrl),
      );
      return !unverified &&
        !isOthers(m) &&
        isAskedBy(m, viewer.userId) &&
        !judgedWhole(m) &&
        closed.length > 0 &&
        closed.every(isDeleted) &&
        closedUrls.every((u) => deletedAt.has(u))
        ? ANSWER_DELETED
        : ANSWER_LOST;
    }
    if (unasked) open.add(t);
    if (!unverified || fresh?.(m) === true) return null;
    return own.unnamed && isOthers(m) ? ANSWER_UNNAMED : ANSWER_UNCONFIRMED;
  };
  // A turn that runs past what could be read may hold records nobody saw: its answers are
  // unconfirmed too (a settled denial still says lost).
  const unreadTurn = (t: number): boolean =>
    (opts.leadUnknown === true && t === 0) ||
    (opts.trailUnknown === true && t === turn);
  const answerVerdict: Array<HiddenMarker | null> = messages.map((m, i) => {
    if (!isAnswer(m)) return null;
    const t = turnOf[i] ?? 0;
    const judged = verdictOf(m, t);
    // Trying again changes nothing of a copy that doesn't say whose words it holds.
    const v =
      judged === ANSWER_UNCONFIRMED && copiedThreadTurns.get(t) === 'copied'
        ? ANSWER_UNNAMED
        : judged;
    // A deletion is told only when nothing is left unchecked, and rows of this turn were not read.
    if (v === ANSWER_DELETED && unreadTurn(t)) return ANSWER_LOST;
    if (v !== null) return v;
    const unconfirmed =
      unreadTurn(t) ||
      ((readable.failed === true || opts.checkFailed === true) &&
        isOthers(m) &&
        fresh?.(m) !== true);
    return unconfirmed ? ANSWER_UNCONFIRMED : null;
  });
  const byLabel = await labelVerdicts(
    appConfig,
    viewer,
    messages.filter(
      (m) =>
        isAnswer(m) &&
        // One hidden already is asked about too: a later one may repeat what a memory brought it.
        fresh?.(m) !== true &&
        (isOthers(m) || (opts.agentReadsCount === true && ofAnother(m))),
    ),
    opts,
  );
  if (byLabel.size > 0)
    messages.forEach((m, i) => {
      answerVerdict[i] ??= byLabel.get(m) ?? null;
    });
  // The viewer's own answer from before `sourcesGiven` was stored, which names no source or can't say what its run read,
  // and one given more than could be kept: it may repeat what an answer of theirs before it said, so it is unconfirmed once one of those is hidden from them.
  const mayRepeat = (m: M): boolean =>
    isAnswer(m) &&
    !ofAnother(m) &&
    fresh?.(m) !== true &&
    (givenOf(m)?.tooMany === true ||
      (givenOf(m) === undefined &&
        ((m.citations ?? []).length === 0 ||
          ((withReads(m) as { sourcesRead?: unknown }).sourcesRead ?? null) ===
            null))) &&
    ((m.content ?? '') !== '' || (m.parts ?? []).length > 0) &&
    // A bare error is the product's own words.
    !(m.messageType === 'error' && (m.parts ?? []).length === 0);
  // Unconfirmed over an earlier answer, which a later check may clear: never a `Readable.unconfirmable`.
  const unconfirm = (i: number): void => {
    answerVerdict[i] = ANSWER_UNCONFIRMED;
    open.add(turnOf[i] ?? 0);
  };
  /** The first answer of each chat whose label alone names what isn't open to the viewer. */
  const firstShut = new Map<readonly NamedByLabel[], number>();
  for (const at of labels.values())
    if (at !== null && !firstShut.has(at.labels))
      firstShut.set(
        at.labels,
        at.labels.find(
          ({ recordIds, unknown, unlisted }) =>
            (unknown && unlisted) || !recordIds.every(ok),
        )?.seq ?? Infinity,
      );
  messages.forEach((m, i) => {
    const at = labels.get(m);
    if (
      answerVerdict[i] === null &&
      at !== undefined &&
      ownLabels.get(m)?.whole !== true &&
      (at === null || (firstShut.get(at.labels) ?? Infinity) < at.seq)
    )
      unconfirm(i);
  });
  // Another person's answer that was given the text of older ones, or doesn't say what it was given: it is shown while
  // each answer before it is.
  const repeatsOlder = (m: M): boolean =>
    fresh?.(m) !== true &&
    (goesByRead(m) ||
      ((ofAnother(m) || judgedWhole(m)) && givenOf(m)?.olderText === true));
  // After one a deleted source emptied (`isEmptied`), only its asker still sees it.
  const repeatsEmptied = (m: M): boolean =>
    repeatsOlder(m) && (ofAnother(m) || saidForAnother(m));
  let ownHidden = false;
  let anyHidden = false;
  let anyEmptied = false;
  const unread: number[] = [];
  messages.forEach((m, i) => {
    const older = repeatsOlder(m);
    const own = mayRepeat(m);
    if (answerVerdict[i] === null && (older || own)) {
      if (
        (older && anyHidden) ||
        (anyEmptied && repeatsEmptied(m)) ||
        (own && ownHidden)
      )
        unconfirm(i);
      else unread.push(i);
    }
    if (answerVerdict[i] !== null) {
      anyHidden ||= !gaveNothing(m);
      if (!ofAnother(m)) ownHidden = true;
    }
    anyEmptied ||= isEmptied(m);
  });
  // A list that holds every row before the answer settles it; the rest are read from the store.
  const placeOf = (m: M): string | undefined =>
    idOfValue((m as { sessionId?: unknown }).sessionId) ?? opts.sessionId;
  const held = new Map<string | undefined, Map<number, number>>();
  if (unread.length > 0 && opts.whole !== true)
    messages.forEach((m, i) => {
      const seq = seqOf(m);
      if (seq === undefined) return;
      const places = held.get(placeOf(m)) ?? new Map<number, number>();
      held.set(placeOf(m), places.set(seq, i));
    });
  const toRead = unread.filter((i) => {
    if (opts.whole === true) return false;
    const m = messages[i] as M;
    const places = held.get(placeOf(m));
    const at = seqOf(m);
    if (places === undefined || placeOf(m) === undefined || at === undefined)
      return true;
    let isBuilt = false;
    for (let seq = 1; seq < at; seq += 1) {
      const before = places.get(seq);
      if (before === undefined) return true;
      isBuilt ||=
        (isEmptied(messages[before] as M) && repeatsEmptied(m)) ||
        (answerVerdict[before] !== null &&
          ((repeatsOlder(m) && !gaveNothing(messages[before] as M)) ||
            (mayRepeat(m) && !ofAnother(messages[before] as M))));
    }
    if (isBuilt) unconfirm(i);
    return false;
  });
  if (toRead.length > 0) {
    const built = await builtOnHidden(
      appConfig,
      viewer,
      toRead.map((i) => messages[i] as M),
      ownerOf as (message: ViewerMessage) => string | undefined,
      opts as RedactOptions<ViewerMessage>,
      new Set(toRead.map((i) => messages[i] as M).filter(repeatsOlder)),
      new Set(toRead.map((i) => messages[i] as M).filter(mayRepeat)),
      new Set(toRead.map((i) => messages[i] as M).filter(repeatsEmptied)),
    );
    toRead.forEach((i) => {
      if (built.has(messages[i] as M)) unconfirm(i);
    });
  }
  const turnVerdict = new Map<number, HiddenMarker>();
  answerVerdict.forEach((v, i) => {
    const t = turnOf[i] ?? 0;
    if (v === null) return;
    const seen = turnVerdict.get(t);
    if (!seen || MARKER_ORDER.indexOf(v) < MARKER_ORDER.indexOf(seen))
      turnVerdict.set(t, v);
  });
  if (opts.leadUnknown === true && !turnVerdict.has(0))
    turnVerdict.set(0, ANSWER_UNCONFIRMED);
  if (opts.trailUnknown === true && !turnVerdict.has(turn))
    turnVerdict.set(turn, ANSWER_UNCONFIRMED);
  const keptVerdict = (m: M): HiddenMarker | null => {
    const { ids: read, unknown } = keptReadOf(m);
    const asAgent = readForAsker(m);
    const ids = read.filter((id) => asAgent?.has(id) !== true);
    const { isPublished, mayBePublished } = publishedFor(m);
    if (
      ids.some(
        (id) =>
          readable.asked.has(`i:${id}`) &&
          !ok(id) &&
          !isPublished(id) &&
          !mayBePublished(id),
      )
    )
      return ANSWER_LOST;
    const unverified =
      unknown ||
      ids.some((id) => !readable.asked.has(`i:${id}`) || mayBePublished(id));
    return unverified && fresh?.(m) !== true ? ANSWER_UNCONFIRMED : null;
  };
  // Another person's row, hidden or shown, names none of their runs.
  const hiddenFor = (m: M, v: HiddenMarker, t: number): M => {
    if (
      v === ANSWER_UNCONFIRMED &&
      readable.failed !== true &&
      opts.checkFailed !== true &&
      // The check of its memories (`labelVerdicts`) got no answer: it may get one later.
      known.storeUnread !== true &&
      (known.unsettled?.size ?? 0) === 0 &&
      !open.has(t) &&
      !unreadTurn(t)
    )
      (known.unconfirmable ??= new Set()).add(String(m._id));
    return (
      isOthers(m) ? withoutRunIds(hiddenAnswer(m, v)) : hiddenAnswer(m, v)
    ) as M;
  };
  const shown = messages.map((stored, i) => {
    const t = turnOf[i] ?? 0;
    // Choices under an answer: each reader sees only the options whose record they can read, and a reader
    // who does not own the message's turn sees no block (and no field).
    const cards = withReadableCardOptions(stored, cardOk, nameOf);
    const m: M = isOthers(stored)
      ? withoutAnswerChoices(cards)
      : withReadableAnswerChoices(cards, cardOk);
    if (opts.cardsOnly === true) {
      // Another reader's answer to a card or a block, in any stored form, reads only as answered: no picks, no ids.
      if (isOthers(m)) return answersACard(m) ? withheldCardAnswer(m) : m;
      if (m.messageType !== 'user_query') return m;
      const reply = readableCardReply(messages, i, cardOk);
      return reply === undefined || reply.content === m.content
        ? m
        : { ...m, content: reply.content };
    }
    if (isAnswer(m)) {
      const v = answerVerdict[i] ?? null;
      if (v !== null) return hiddenFor(m, v, t);
    } else if (m.messageType === 'tool_call') {
      const v = turnVerdict.get(t);
      if (v === ANSWER_UNNAMED && !isOthers(m))
        return { ...hiddenFor(m, v, t), content: OWN_STEP_UNNAMED_TEXT };
      if (v !== undefined) return hiddenFor(m, v, t);
    }
    // The owner's own reply to a card of records reads as its ids say, for this reader.
    if (!isOthers(m)) {
      const reply =
        m.messageType === 'user_query'
          ? readableCardReply(messages, i, cardOk)
          : undefined;
      const own =
        reply === undefined || reply.content === m.content
          ? m
          : { ...m, content: reply.content };
      const kept = keptVerdict(m);
      if (kept !== null)
        return {
          ...own,
          parts: (own.parts ?? []).map((p) => withheldPart(p, kept)),
        };
      if (!own.citations) return own;
      return Object.assign({}, own, {
        citations: addProvenance(own.citations),
      });
    }
    // A card reply, known by the turn it follows, loses its text and ids. A question whose turn begins off the page
    // and could not be read may be one, and goes the same way, unless it was stored as a request of its own
    // (`openCardReply: false`, decided when it was sent). Either way, the records it names are redacted below like
    // any other message's.
    const before = rowsBefore(messages, i);
    const cardReply =
      isCardReply(m, before.rows) ||
      (m.messageType === 'user_query' &&
        (m as { openCardReply?: unknown }).openCardReply !== false &&
        before.reachedStart &&
        opts.leadUnknown === true);
    const view: Record<string, unknown> = {
      ...((cardReply ? hiddenCardReply(m) : m) as object),
    };
    if (m.citations)
      view.citations = m.citations.map((c, index) => {
        if (alreadyWithheld(c)) return c;
        const id = recordIdOf(c);
        const visible =
          (decided(m) && !isPage(metaOf(c))) ||
          (id !== undefined ? ok(id) : okUrl(webUrlOf(c)));
        return visible
          ? withCitationProvenance(c, shownProvenance)
          : withheldCitation(index, citedDocOrData(c));
      });
    // Dropped, not replaced: the chat UI renders every attachment as a file chip.
    if (m.attachments)
      view.attachments = m.attachments.filter((a) => ok(a?.recordId));
    if (m.referenceData)
      view.referenceData = m.referenceData.map((e) =>
        refVisible(e, ok, okUrl) ? e : restrictedRef(),
      );
    if (m.appliedFilters)
      view.appliedFilters = othersFiltersFor(
        m.appliedFilters,
        ownerOf(m) ?? '',
        viewer.userId,
        ok,
      );
    // The views extension gets the row with its steps cut, and what it gives back is cut again: no extension shows
    // another person's steps.
    const viewed = conversationExtensions().views.viewOthersRow(
      withoutOthersSteps(view, m.messageType, m),
      m,
    );
    return withoutRunIds(
      withoutOthersSteps({ ...viewed }, m.messageType, m),
    ) as M;
  });
  return shown.map((m) => withoutRemovedNotes(m));
};

/**
 * Another person's answer or tool row without their reasoning, tool steps or tool results, even where the answer is
 * shown: of an activity transcript only the final answer text and a background job's card (its steps emptied) stay,
 * and a note on records not found keeps none of their names. A question keeps all of it. It cuts from the row's own
 * fields, so it holds again for whatever a views extension gives back; `stored` is the row as it is stored.
 *
 * Of an answer, it says that steps were left out (`activityWithheld`) when the stored row had any, before they are
 * cut. A call that waited on its asker's approval card is the card's line (`cardStubsOf`), never the line its run closed
 * with for the asker alone (`withoutWaitingLine`), and its text names no run of the asker's. The tools the asker could
 * not use, with the offer to connect them, are the asker's (`unavailableTools`). A copy of the row for anyone else (a
 * fork, a Compare branch) is cut by it too: the copy is its reader's own chat, which no later read cuts. It changes `view`.
 */
export const withoutOthersSteps = (
  view: Record<string, unknown>,
  messageType: string | undefined,
  stored: object = view,
): Record<string, unknown> => {
  if (messageType === 'user_query') return view;
  const isAnswerRow = messageType === 'bot_response' || messageType === 'error';
  if (isAnswerRow && holdsSteps(stored)) view.activityWithheld = true;
  if ('reasoning' in view) view.reasoning = [];
  if ('tools' in view) view.tools = [];
  if ('unavailableTools' in view) delete view.unavailableTools;
  if (messageType === 'tool_call') view.content = '';
  else if (isAnswerRow && typeof view.content === 'string')
    view.content = withoutWaitingLine(stored, view.content);
  if (Array.isArray(view.parts))
    view.parts = [
      // A stub this cut made before (the extension gets the cut row) is made again from the stored row.
      ...(isAnswerRow ? cardStubsOf(stored) : []),
      ...(view.parts as Array<PartEntry | null>)
        .filter(
          (part) =>
            (part?.type === 'text' && part.isFinal === true) || isJobCard(part),
        )
        .flatMap((part) =>
          isJobCard(part)
            ? [jobCardOf(part as PartEntry)]
            : (othersTextPart(stored, part) as Array<PartEntry | null>).map(
                (text) =>
                  text && 'notFound' in text
                    ? { ...text, notFound: sharedNotFound(text.notFound) }
                    : text,
              ),
        ),
    ];
  if (view.notFound !== undefined)
    view.notFound = sharedNotFound(view.notFound);
  return view;
};

/** Rows read per step, and steps allowed, when a turn's start is read back (as a page's are, `redactPageFor`). */
const TURN_READ_ROWS = 50;
const TURN_READ_STEPS = 10;
/** Chats whose labels one read asks for at a time. */
const LABEL_READS = 4;

/** How long a read that names no deadline of its own waits for the turns it reads: as long as a read's access check. */
const TURN_READ_TIMEOUT_MS = 5_500;

/** Rows of a chat before a place in it, newest first. */
export type RowsBefore = (
  sessionId: string,
  beforeSeq: number,
  limit: number,
) => Promise<ViewerMessage[]>;

/** The person a row says sent it or asked for it; undefined when it names nobody (the chat owner's). */
const actorNamedBy = (m: ViewerMessage): string | undefined =>
  idOfValue(m.senderId) ?? rowAuthorOf(m, undefined);

/** Whether a row is someone else's than `userId`: `owner`, whose the reader takes it for, or the person it names. */
const isAnothers = (
  m: ViewerMessage,
  userId: string,
  owner: string | undefined,
): boolean => owner !== userId || (actorNamedBy(m) ?? userId) !== userId;

/**
 * Whether an answer is one `userId` asked for, as a list of their own rows holds it. Its run read with their rights, so
 * a record published to them counts for it. Another person's may have been read with more, and a copy that names nobody
 * does not say whose it was: for those only a record they can open themselves counts.
 */
const isAskedBy = (m: ViewerMessage, userId: string): boolean => {
  const named = actorNamedBy(m);
  return named === undefined
    ? (m as { copied?: unknown }).copied !== true
    : named === userId;
};

/** Rows read per step, and steps allowed, when an answer's chat is read back to its start (`builtOnHidden`). */
const CHAT_READ_ROWS = 500;
const CHAT_READ_STEPS = 10;

/**
 * Of `answers`, those of `byOwn`, the viewer's own from before `sourcesGiven` was stored that name no source, that came
 * after an answer of theirs their chat now hides from them; those of `byAny` that came after any answer it hides; and
 * those of `byEmptied` that came after one a deleted source emptied.
 * The rows before each are read from the store: a page or a frame holds only some of them. One whose chat can't be read
 * back to its start is among them; one the store has no place for stands as its list shows it, one of `byAny` does not.
 */
async function builtOnHidden(
  appConfig: AppConfig,
  viewer: Viewer,
  answers: ViewerMessage[],
  ownerOf: (message: ViewerMessage) => string | undefined,
  opts: RedactOptions<ViewerMessage>,
  byAny: ReadonlySet<ViewerMessage>,
  byOwn: ReadonlySet<ViewerMessage>,
  byEmptied: ReadonlySet<ViewerMessage>,
): Promise<ReadonlySet<ViewerMessage>> {
  const deadline =
    opts.known?.deadline ??
    Date.now() + (opts.timeoutMs ?? TURN_READ_TIMEOUT_MS);
  const known = opts.known ?? newReadable();
  const callersDeadline = known.deadline;
  const rowsBefore = opts.rowsBefore ?? storedRowsBefore(viewer.orgId);
  const placesOf = opts.placesOf ?? storedPlacesOf(viewer.orgId);
  const placed = new Map<string, Array<{ m: ViewerMessage; seq: number }>>();
  const place = (m: ViewerMessage, sessionId: string, seq: number): void => {
    placed.set(sessionId, [...(placed.get(sessionId) ?? []), { m, seq }]);
  };
  // Hidden until its chat was read: what the time allowed for settles, only the rest stays hidden.
  const unsettled = new Set(answers);
  const out = new Set<ViewerMessage>();
  try {
    const byId = new Map<string, ViewerMessage>();
    for (const m of answers) {
      const sessionId =
        idOfValue((m as { sessionId?: unknown }).sessionId) ?? opts.sessionId;
      const seq = seqOf(m);
      const id = idOfValue(m._id);
      if (sessionId !== undefined && seq !== undefined)
        place(m, sessionId, seq);
      else if (id !== undefined && isValidId(id)) byId.set(id, m);
      else if (!byAny.has(m)) unsettled.delete(m);
    }
    if (byId.size > 0) {
      const places = await beforeDeadline(deadline, placesOf([...byId.keys()]));
      for (const [id, m] of byId) {
        const at = places.get(id);
        if (at !== undefined) place(m, at.sessionId, at.seq);
        else if (!byAny.has(m)) unsettled.delete(m);
      }
    }
    for (const [sessionId, list] of placed) {
      // Read back from the newest: the read ends once each of the list has a hidden answer before it.
      const hiddenAt: number[] = [];
      const ownHiddenAt: number[] = [];
      const emptiedAt: number[] = [];
      const isBuilt = ({
        m,
        seq,
      }: {
        m: ViewerMessage;
        seq: number;
      }): boolean =>
        (byAny.has(m) && hiddenAt.some((at) => at < seq)) ||
        (byOwn.has(m) && ownHiddenAt.some((at) => at < seq)) ||
        (byEmptied.has(m) && emptiedAt.some((at) => at < seq));
      let before = Math.max(...list.map(({ seq }) => seq));
      let carried: ViewerMessage[] = [];
      let whole = false;
      for (let step = 0; step < CHAT_READ_STEPS && !whole; step += 1) {
        const batch = await beforeDeadline(
          deadline,
          rowsBefore(sessionId, before, CHAT_READ_ROWS),
        );
        whole = batch.length < CHAT_READ_ROWS;
        before = Math.min(before, ...batch.map((row) => seqOf(row) ?? before));
        const rows = [...[...batch].reverse(), ...carried];
        // The turn the batch cuts in two is judged with the batch before it, which holds its question.
        const start = whole ? 0 : rows.findIndex(startsTurn);
        if (start === -1) {
          carried = rows;
          continue;
        }
        carried = rows.slice(0, start);
        const judged = rows.slice(start);
        // Its access checks end with this read; the caller's own keep the time they had.
        known.deadline = deadline;
        const seen = await redactMessagesFor(
          appConfig,
          viewer,
          judged,
          ownerOf,
          {
            known,
            ...(opts.timeoutMs !== undefined && { timeoutMs: opts.timeoutMs }),
            ...(opts.agentReadsCount === true && { agentReadsCount: true }),
            ...(opts.agentChat === true && { agentChat: true }),
            ...(opts.agentKey !== undefined && { agentKey: opts.agentKey }),
            whole: true,
            // Only whether each answer is hidden is read here: no card option is named, so none is asked again.
            noNames: true,
          },
        ).finally(() => {
          known.deadline = callersDeadline;
        });
        judged.forEach((row, i) => {
          if (
            isAnswer(row) &&
            (seen[i] as { answerHidden?: unknown }).answerHidden !== undefined
          ) {
            if (!gaveNothing(row)) hiddenAt.push(seqOf(row) ?? 0);
            if (ownerOf(row) === viewer.userId)
              ownHiddenAt.push(seqOf(row) ?? 0);
          }
          if (isEmptied(row)) emptiedAt.push(seqOf(row) ?? 0);
        });
        if (list.every(isBuilt)) break;
      }
      for (const entry of list) {
        if (isBuilt(entry)) out.add(entry.m);
        if (isBuilt(entry) || whole) unsettled.delete(entry.m);
      }
    }
  } catch (error) {
    logger.warn(
      'Could not read every answer before one that names no source; those not reached stay hidden',
      { error: error instanceof Error ? error.message : String(error) },
    );
  }
  return new Set([...out, ...unsettled]);
}

/** Where rows are, by id: their chat and their place in it. */
export type PlacesOf = (
  ids: string[],
) => Promise<Map<string, { sessionId: string; seq: number }>>;

export interface TurnViewOptions {
  known?: Readable;
  fresh?: (message: ViewerMessage) => boolean;
  /**
   * The run of the chat, in order, that rows with no place were taken from (a frame's whole list, of which the
   * reader check passes only some rows on): their turns are read off it. The rows themselves by default.
   */
  run?: readonly object[];
  /** The chat of rows that don't name theirs. */
  sessionId?: string;
  /** The store's rows, by default. */
  rowsBefore?: RowsBefore;
  /** The store's places of rows that don't carry theirs, by default. */
  placesOf?: PlacesOf;
  /**
   * The read's one deadline (epoch ms), which the turns it reads from the store are held to: `known`'s, by default,
   * else `TURN_READ_TIMEOUT_MS` from now. A turn not read by then is not read.
   */
  deadline?: number;
  /** Add the viewer's display provenance to the shown citations (`RedactOptions.provenance`): a read, never history. */
  provenance?: boolean;
  /** The rows are an agent's or a project's chat (`RedactOptions.agentChat`). */
  agentChat?: boolean;
  /** The agent whose chat the rows are (`RedactOptions.agentKey`). */
  agentKey?: string;
}

const turnReadDeadline = (opts: TurnViewOptions): number =>
  opts.deadline ?? opts.known?.deadline ?? Date.now() + TURN_READ_TIMEOUT_MS;

const storedRowsBefore =
  (orgId: string): RowsBefore =>
  async (sessionId, beforeSeq, limit) =>
    (
      await getConversationRepository().listMessages(sessionId, {
        orgId,
        maxSeq: beforeSeq - 1,
        order: 'desc',
        limit,
        withCitations: true,
      })
    ).map((row) => row.dto as unknown as ViewerMessage);

const storedPlacesOf =
  (orgId: string): PlacesOf =>
  async (ids) => {
    const rows = await getConversationRepository().listMessageLabels(
      orgId,
      ids,
    );
    const out = new Map<string, { sessionId: string; seq: number }>();
    for (const [id, row] of rows) {
      if (typeof row.seq === 'number') {
        out.set(id, { sessionId: row.sessionId, seq: row.seq });
      }
    }
    return out;
  };

const seqOf = (m: object): number | undefined => {
  const seq = (m as { seq?: unknown }).seq;
  return typeof seq === 'number' && Number.isInteger(seq) ? seq : undefined;
};

/**
 * The rows of the turn before place `seq`, from the question that opened it, oldest first, when `given` holds a row at
 * every place down to that question (or to the chat's first place); undefined when it leaves one out.
 */
function provenTurnBefore(
  seq: number,
  given: ReadonlyMap<number, ViewerMessage>,
): ViewerMessage[] | undefined {
  const proven: ViewerMessage[] = [];
  for (let at = seq - 1; at >= 0; at -= 1) {
    const row = given.get(at);
    // A place `given` has no row for may hold one it left out (a page of changed rows holds only those).
    if (row === undefined) return undefined;
    proven.unshift(row);
    if (startsTurn(row) || at === 0) return proven;
  }
  return undefined;
}

/**
 * The rows of an answer's turn before it, from the question that opened the turn, oldest first: proven from `given`
 * when it holds a row at every place down to that question, else read back through the store. Undefined when the
 * start can't be read; the rows of a chat's first turn when no question comes before the answer.
 */
async function turnBefore(
  seq: number,
  given: ReadonlyMap<number, ViewerMessage>,
  read: (beforeSeq: number) => Promise<ViewerMessage[]>,
): Promise<ViewerMessage[] | undefined> {
  const proven = provenTurnBefore(seq, given);
  if (proven !== undefined) return proven;
  const rows: ViewerMessage[] = [];
  let before = seq;
  for (let step = 0; step < TURN_READ_STEPS; step += 1) {
    const batch = await read(before);
    for (const row of batch) {
      const at = seqOf(row);
      if (at === undefined || at >= before) return undefined;
      rows.unshift(row);
      before = at;
      if (startsTurn(row)) return rows;
    }
    if (batch.length < TURN_READ_ROWS) return rows;
  }
  return undefined;
}

/**
 * The per-record view of `rows` (`redactMessagesFor`), each answer judged with its whole turn: the question that
 * opened it and any card replies. The per-record view hides an answer when anything its question names is
 * unreadable, so an answer judged without its question would show what that question's sources hold.
 *
 * - Rows that carry their place (`seq`, a feed page) may hold only what changed: each answer's turn is proven from
 *   the rows when they fill every place down to its question, else read back through the store.
 * - Rows that don't (a frame: one run of the chat, in order) are judged in order, the run's first turn read back
 *   through the store when it began before the run.
 *
 * An answer whose turn can't be read is hidden as unconfirmed, but for one the run just made (`fresh`), which its own
 * asker always gets. Rows come back in their order, one for each given row.
 */
export const redactWithTurns = async <M extends object>(
  appConfig: AppConfig | undefined,
  viewer: Viewer,
  rows: M[],
  ownerOf: (message: ViewerMessage) => string | undefined,
  opts: TurnViewOptions = {},
): Promise<M[]> => {
  const msgs = rows as unknown as ViewerMessage[];
  if (msgs.length === 0) return rows;
  const deadline = turnReadDeadline(opts);
  const stored = opts.rowsBefore ?? storedRowsBefore(viewer.orgId);
  const readBack: RowsBefore = (sessionId, beforeSeq, limit) =>
    beforeDeadline(deadline, stored(sessionId, beforeSeq, limit));
  const fresh = (m: ViewerMessage): boolean => opts.fresh?.(m) === true;
  const sessionOf = (m: ViewerMessage): string | undefined =>
    idOfValue((m as { sessionId?: unknown }).sessionId) ?? opts.sessionId;
  const redact = (
    list: ViewerMessage[],
    leadUnknown = false,
  ): Promise<ViewerMessage[]> =>
    redactMessagesFor(appConfig as AppConfig, viewer, list, ownerOf, {
      known: opts.known,
      ...(opts.fresh && { fresh: opts.fresh }),
      ...(leadUnknown && { leadUnknown }),
      ...(opts.provenance === true && { provenance: true }),
      ...(opts.agentChat === true && { agentChat: true }),
      ...(opts.agentKey !== undefined && { agentKey: opts.agentKey }),
      ...(opts.sessionId !== undefined && { sessionId: opts.sessionId }),
      ...(opts.rowsBefore && { rowsBefore: opts.rowsBefore }),
      ...(opts.placesOf && { placesOf: opts.placesOf }),
    });
  const placed = msgs.every(
    (m) => seqOf(m) !== undefined && sessionOf(m) !== undefined,
  );
  if (!placed) {
    const run = (opts.run ?? msgs) as unknown as ViewerMessage[];
    const judged = await inOrder(run, sessionOf(run[0] as ViewerMessage));
    const at = new Map(run.map((m, i) => [m, judged[i] ?? m]));
    // A row the run doesn't hold has no turn to read off it: an answer is unconfirmed, anything else its own.
    const strays = msgs.filter((m) => !at.has(m));
    const alone = strays.length === 0 ? [] : await redact(strays, true);
    const stray = new Map(strays.map((m, i) => [m, alone[i] ?? m]));
    return msgs.map((m) => (at.get(m) ?? stray.get(m) ?? m) as M);
  }

  const out = new Map<ViewerMessage, ViewerMessage>();
  const unknownTurn = new Set<ViewerMessage>();
  const bySession = new Map<string, ViewerMessage[]>();
  for (const m of msgs) {
    const sid = sessionOf(m) as string;
    addTo(bySession, sid, m);
  }
  // The run the rows were taken from proves their turns where it holds them; the rows themselves by default.
  const context = ((opts.run ?? msgs) as ViewerMessage[]).filter(
    (m) => seqOf(m) !== undefined && sessionOf(m) !== undefined,
  );
  for (const [sessionId, list] of bySession) {
    const given = new Map<number, ViewerMessage>();
    for (const m of context) {
      if (sessionOf(m) === sessionId) given.set(seqOf(m) as number, m);
    }
    for (const m of list) given.set(seqOf(m) as number, m);
    // With what is read back beside them.
    const held = new Map(given);
    const read = (beforeSeq: number): Promise<ViewerMessage[]> =>
      readBack(sessionId, beforeSeq, TURN_READ_ROWS);
    const answers = list
      .filter(isAnswer)
      .sort((a, b) => (seqOf(b) as number) - (seqOf(a) as number));
    for (const answer of answers) {
      let turnRows: ViewerMessage[] | undefined;
      try {
        turnRows = await turnBefore(seqOf(answer) as number, held, read);
      } catch (error) {
        logger.warn(
          'Could not read an answer’s turn; the answer stays hidden',
          {
            error: error instanceof Error ? error.message : String(error),
          },
        );
        turnRows = undefined;
      }
      if (turnRows === undefined) {
        if (!fresh(answer)) unknownTurn.add(answer);
        continue;
      }
      for (const row of turnRows) {
        const at = seqOf(row);
        if (at !== undefined && !given.has(at)) held.set(at, row);
      }
    }
    const ordered = [...held].sort(([a], [b]) => a - b).map(([, m]) => m);
    const shown = await redact(ordered);
    const mine = new Set(list);
    ordered.forEach((m, i) => {
      if (mine.has(m)) out.set(m, shown[i] ?? m);
    });
  }
  return msgs.map((m) =>
    unknownTurn.has(m)
      ? (hiddenAnswer(m, ANSWER_UNCONFIRMED) as M)
      : ((out.get(m) ?? m) as M),
  );

  /** One run of a chat in order: its first turn read back when it began before the run. */
  async function inOrder(
    list: ViewerMessage[],
    sessionId: string | undefined,
  ): Promise<ViewerMessage[]> {
    const first = list.findIndex(startsTurn);
    const lead = first < 0 ? list : list.slice(0, first);
    // Only an answer the run didn't just make needs the turn it closes; anything else is judged on its own sources.
    if (!lead.some((m) => isAnswer(m) && !fresh(m))) return redact(list);
    let before: ViewerMessage[] | undefined;
    try {
      before =
        sessionId === undefined
          ? undefined
          : await leadOf(sessionId, list[0] as ViewerMessage);
    } catch (error) {
      logger.warn(
        'Could not read the turn a run begins in; its answers stay hidden',
        {
          error: error instanceof Error ? error.message : String(error),
        },
      );
      before = undefined;
    }
    if (before === undefined) {
      // Unread, its first turn's answers and cards are unconfirmed, as `redactPageFor` leaves a turn it could not
      // read; an answer the run just made is still its asker's.
      const shown = await redact(list);
      const unread = new Set(
        lead.filter(
          (m) => (isAnswer(m) && !fresh(m)) || m.messageType === 'tool_call',
        ),
      );
      return shown.map((m, i) => {
        const row = list[i] as ViewerMessage;
        return unread.has(row) &&
          (m as { answerHidden?: unknown }).answerHidden === undefined
          ? hiddenAnswer(row, ANSWER_UNCONFIRMED)
          : m;
      });
    }
    const shown = await redact([...before, ...list]);
    return shown.slice(before.length);
  }

  /** The rows before `first` back to the question that opened its turn, oldest first; undefined when unreadable. */
  async function leadOf(
    sessionId: string,
    first: ViewerMessage,
  ): Promise<ViewerMessage[] | undefined> {
    const id = idOfValue(first._id);
    if (id === undefined) return undefined;
    const place = (
      await beforeDeadline(
        deadline,
        (opts.placesOf ?? storedPlacesOf(viewer.orgId))([id]),
      )
    ).get(id);
    if (place?.sessionId !== sessionId) return undefined;
    return turnBefore(place.seq, new Map(), (beforeSeq) =>
      readBack(sessionId, beforeSeq, TURN_READ_ROWS),
    );
  }
};

/**
 * Whether the reader check judges `m` with other rows of its turn: an answer or error with the question that opened
 * it, a card with its run's answer, a reply to a card with the card. A question that opens a turn, a note, a system
 * line, feedback and a shared copy are each judged alone.
 */
const judgedWithTurn = (m: ViewerMessage): boolean =>
  isAnswer(m) ||
  m.messageType === 'tool_call' ||
  (m.messageType === 'user_query' && !startsTurn(m));

/**
 * `rows` of one chat in chat order, with the rest of each turn they cut read through the store. The reader check
 * finds a card's answer, and an answer's question, among the rows it is given and by their order; a page of changed
 * rows may hold a card or an answer without the rest of its turn, and holds them in the order they
 * changed. A page that is the whole chat (`whole`) needs no read. Otherwise each group of nearby rows takes one read of
 * the turns around it, unless the page answers for every row of the group: each is judged alone, or is an answer whose
 * turn the page holds from its question. A turn longer than the read, or not read by the read's `deadline`, stays
 * cut, and the check then hides its card from all but its asker.
 */
export async function withWholeTurns<M extends object>(
  rows: M[],
  sessionId: string,
  orgId: string,
  opts: { whole?: boolean; rowsBefore?: RowsBefore; deadline?: number } = {},
): Promise<M[]> {
  const place = (m: M): number | undefined => seqOf(m);
  const placed = rows.filter((m) => place(m) !== undefined);
  const unplaced = rows.filter((m) => place(m) === undefined);
  const sorted = [...placed].sort(
    (a, b) => (place(a) as number) - (place(b) as number),
  );
  if (opts.whole === true || sorted.length === 0)
    return [...sorted, ...unplaced];
  const read = opts.rowsBefore ?? storedRowsBefore(orgId);
  const deadline = opts.deadline ?? Date.now() + TURN_READ_TIMEOUT_MS;
  const bySeq = new Map<number, M>(sorted.map((m) => [place(m) as number, m]));
  const given = bySeq as unknown as ReadonlyMap<number, ViewerMessage>;
  const cutsItsTurn = (m: M): boolean => {
    const row = m as unknown as ViewerMessage;
    return (
      judgedWithTurn(row) &&
      !(
        isAnswer(row) &&
        provenTurnBefore(place(m) as number, given) !== undefined
      )
    );
  };
  const clusters: Array<{ lo: number; hi: number; cut: boolean }> = [];
  for (const m of sorted) {
    const at = place(m) as number;
    const last = clusters[clusters.length - 1];
    if (last && at - last.hi <= TURN_READ_ROWS) {
      last.hi = at;
      last.cut = last.cut || cutsItsTurn(m);
    } else clusters.push({ lo: at, hi: at, cut: cutsItsTurn(m) });
  }
  const extra = new Map<number, M>();
  for (const { lo, hi, cut } of clusters) {
    if (!cut) continue;
    let window: ViewerMessage[];
    try {
      // Newest first from past the group: its rows, and a read's worth on each side of it.
      window = await beforeDeadline(
        deadline,
        read(
          sessionId,
          hi + TURN_READ_ROWS + 1,
          hi - lo + 1 + 2 * TURN_READ_ROWS,
        ),
      );
    } catch (error) {
      logger.warn('Could not read the turns a page cuts; they stay cut', {
        error: error instanceof Error ? error.message : String(error),
      });
      continue;
    }
    const near = new Map<number, ViewerMessage>();
    for (const row of window) {
      const at = seqOf(row);
      // As the page leaves removed rows out.
      if (
        at !== undefined &&
        (row as { removedAt?: unknown }).removedAt == null
      ) {
        near.set(at, row);
      }
    }
    const all = new Map<number, ViewerMessage>([
      ...near,
      ...(bySeq as unknown as Map<number, ViewerMessage>),
    ]);
    const seqs = [...all.keys()].sort((a, b) => a - b);
    // From the question that opened the group's first turn to the one that opens the turn after its last.
    const start =
      [...seqs]
        .reverse()
        .find((at) => at <= lo && startsTurn(all.get(at) as ViewerMessage)) ??
      Math.min(...seqs);
    const end =
      seqs.find((at) => at > hi && startsTurn(all.get(at) as ViewerMessage)) ??
      Infinity;
    for (const [at, row] of near) {
      if (at >= start && at < end && !bySeq.has(at))
        extra.set(at, row as unknown as M);
    }
  }
  return [
    ...[...bySeq, ...extra].sort(([a], [b]) => a - b).map(([, m]) => m),
    ...unplaced,
  ];
}

/**
 * Whether the per-record view, with its turn, shows the stored answer at `seq` of `sessionId` to `viewer`. A row read
 * for a label check carries no citations or files, so the answer is read whole; false when it can't be read.
 */
export const storedAnswerShown = async (
  appConfig: AppConfig | undefined,
  viewer: Viewer,
  sessionId: string,
  seq: number,
  ownerOf: (message: ViewerMessage) => string | undefined,
  opts: TurnViewOptions = {},
): Promise<boolean> => {
  // One deadline for the answer's read and its turn's.
  const deadline = turnReadDeadline(opts);
  try {
    const [row] = await beforeDeadline(
      deadline,
      (opts.rowsBefore ?? storedRowsBefore(viewer.orgId))(
        sessionId,
        seq + 1,
        1,
      ),
    );
    if (row === undefined || seqOf(row) !== seq || !isAnswer(row)) return false;
    return await shownWithTurn(appConfig, viewer, row, ownerOf, {
      ...opts,
      sessionId,
      deadline,
    });
  } catch (error) {
    logger.warn(
      'Could not read an answer for its per-record view; it is not shown',
      {
        error: error instanceof Error ? error.message : String(error),
      },
    );
    return false;
  }
};

/** Whether the per-record view, with its turn, shows `row` (an answer) to `viewer`. */
export const shownWithTurn = async (
  appConfig: AppConfig | undefined,
  viewer: Viewer,
  row: ViewerMessage,
  ownerOf: (message: ViewerMessage) => string | undefined,
  opts: TurnViewOptions = {},
): Promise<boolean> => {
  const [shown] = await redactWithTurns(
    appConfig,
    viewer,
    [row],
    ownerOf,
    opts,
  );
  return (
    shown !== undefined &&
    (shown as { answerHidden?: unknown }).answerHidden === undefined
  );
};

/** What a stored row keeps of its run's sources, beside what a viewer's check reads. */
type HistoryRow = ViewerMessage & {
  label?: unknown;
  sourcesRead?: unknown;
  sourcesGiven?: unknown;
};

/** Tools that search or read records, whose steps name them by id. */
const NAMES_RECORDS = /^(knowledgegraph|retrieval)_|fetch_full_record/;

/** A record id as a step's arguments and result text name it. */
const RECORD_ID_TEXT =
  /\brecord[ _]?ids?["']?\s*[:=]\s*\[?\s*["']?([A-Za-z0-9_-]{8,128})/gi;

/** The tool a stored step names; empty when it names none. */
const toolNameOf = (part: object): string => {
  const { toolName } = part as { toolName?: unknown };
  return typeof toolName === 'string' ? toolName : '';
};

/** The records an answer's search and read steps name: what each asked for, and what its stored result lists. */
const recordsInSteps = (parts: readonly unknown[] | undefined): string[] =>
  (parts ?? []).flatMap((entry) => {
    if (entry === null || typeof entry !== 'object') return [];
    const part = entry as {
      toolName?: unknown;
      args?: unknown;
      resultPreview?: unknown;
      resultSummary?: unknown;
      parts?: unknown[];
    };
    const nested = Array.isArray(part.parts) ? recordsInSteps(part.parts) : [];
    if (!NAMES_RECORDS.test(toolNameOf(part))) return nested;
    const texts = [part.args, part.resultPreview, part.resultSummary].filter(
      (text): text is string => typeof text === 'string',
    );
    let asked: unknown;
    try {
      asked = (JSON.parse(String(part.args)) as { record_ids?: unknown } | null)
        ?.record_ids;
    } catch {
      // Cut or summarised arguments: their text is searched below.
    }
    return [
      ...nested,
      ...(Array.isArray(asked) ? asked : []).filter(
        (id): id is string => typeof id === 'string' && id !== '',
      ),
      ...texts.flatMap((text) =>
        [...text.matchAll(RECORD_ID_TEXT)].flatMap((found) =>
          // One the stored text is cut in names nothing.
          /^(…|\.\.\.|$)/.test(text.slice(found.index + found[0].length))
            ? []
            : [found[1] as string],
        ),
      ),
    ];
  });

/** Whether an answer keeps a whole list of what its run read: its own (an empty one read nothing), or its label's. */
const listsItsReads = (row: HistoryRow): boolean =>
  (row.sourcesRead ?? null) !== null
    ? parseSourcesRead(row.sourcesRead)?.complete === true
    : parseTurnLabel(row.label)?.complete === true;

/**
 * Whether an answer holds results of its steps that nothing says the whole source of: it keeps no whole list of what its
 * run read, and a step of it did more than read public pages or ask the person. Its text may go to a later model; those
 * results never do. A failure with no steps holds none.
 */
export const resultsUnlisted = (row: object): boolean => {
  const m = row as HistoryRow;
  if (!isAnswer(m) || listsItsReads(m)) return false;
  return (
    (m.referenceData ?? []).length > 0 ||
    (m.parts ?? []).some((part) => {
      if (part === null || WORDS.has(String(part.type))) return false;
      const tool = toolNameOf(part);
      return !OPEN_TOOLS.has(tool) && !tool.includes('ask_user_question');
    })
  );
};

/**
 * The records an answer's run read, by its label (which joins what the earlier runs its model saw read), by what its
 * tools read and, where it keeps no whole list, by what its steps name; live items name no record.
 */
const recordsRead = (row: HistoryRow): string[] => [
  ...new Set(
    [
      ...(parseTurnLabel(row.label)?.sources ?? []).flatMap((source) =>
        'recordId' in source ? [source.recordId] : [],
      ),
      ...(parseSourcesRead(row.sourcesRead)?.recordIds ?? []),
      ...(listsItsReads(row) ? [] : recordsInSteps(row.parts)),
    ].filter((id) => !id.startsWith(LIVE_RECORD_ID_PREFIX)),
  ),
];

/** `recordsRead` of an answer the person asked for themself: without what only its figures rest on (`SourcesRead.tallied`). */
const ownRecordsRead = (row: HistoryRow): string[] => {
  const tallied = new Set(parseSourcesRead(row.sourcesRead)?.tallied ?? []);
  return recordsRead(row).filter((id) => !tallied.has(id));
};

/** What the runs of the earlier answers an answer was given read without using it, as its asker is judged by it. */
const readGiven = (row: HistoryRow): string[] => {
  const given = parseSourcesGiven(row.sourcesGiven);
  const tallied = new Set(given?.tallied ?? []);
  return (given?.read ?? []).filter((id) => !tallied.has(id));
};

/**
 * Whether an answer after one that was left out may repeat it: its list says it was given what a lost source was read
 * for, or was given more than could be kept. One that names no source of its own may also where it can't say what it was
 * given.
 */
const mayRepeatLost = (
  row: HistoryRow,
  closed: ReadonlySet<string>,
  closedToAgents: ReadonlyMap<string, ReadonlySet<string>>,
): boolean => {
  const given = parseSourcesGiven(row.sourcesGiven);
  if (given?.tooMany === true) return true;
  if (readGiven(row).some((id) => closed.has(id))) return true;
  const tallied = new Set(given?.tallied ?? []);
  if (
    (given?.asAgents ?? []).some((part) =>
      [...part.recordIds, ...(part.read ?? [])].some(
        (id) =>
          !tallied.has(id) &&
          closedToAgents.get(part.agentKey)?.has(id) === true,
      ),
    )
  )
    return true;
  return (row.citations ?? []).length === 0 && given?.complete !== true;
};

/** Those of `ids` the person can't open, or that nothing could confirm, and which of them were deleted and removed everywhere. */
async function unreadable(
  ids: string[],
  orgId: string,
  readable: (ids: string[]) => Promise<ReadonlySet<string>>,
): Promise<{ closed: ReadonlySet<string>; removed: ReadonlySet<string> }> {
  const open = ids.length === 0 ? new Set<string>() : await readable(ids);
  const closed = ids.filter((id) => !open.has(id));
  const removed =
    closed.length === 0
      ? []
      : await getConversationRepository().listRedactedRecordIds(orgId, closed, {
          finished: true,
        });
  return { closed: new Set(closed), removed: new Set(removed) };
}

/** What a model's history leaves out beside the answers the chat's own check hides (`leftOutOfHistory`). */
export interface HistoryCut {
  /** The places of the answers that go with nothing: their run read a lost source, or they may repeat one left out. */
  answers: ReadonlySet<number>;
  /** One of the answers the model is given (`isOwn`) is lost or hidden: every answer that stays goes as its text. */
  textOnly: boolean;
  /** The records those answers' runs read that the person can't open now. */
  lost: ReadonlySet<string>;
}

/**
 * What is left out of the history a person's model is given, beside the answers `isHidden` says the chat hides from
 * them: each whose run read a source they can't open now, whether it cites it or not, and each of their own that may
 * repeat an answer left out before it. Once one of their own is lost, the rest go as their text only. An answer that
 * can't say all it read loses nothing by that alone; only its own results stay back (`resultsUnlisted`). What a service
 * agent read as itself is the agent's, not the person's to have lost: it is lost once the agent can't open it. A record
 * that was deleted and removed everywhere leaves nothing out.
 */
export const leftOutOfHistory = async <M extends ViewerMessage>(
  appConfig: AppConfig,
  viewer: Viewer,
  rows: readonly M[],
  opts: {
    /** The person's own, or one of another person their chat holds as part of it. */
    isOwn: (row: M, at: number) => boolean;
    isHidden: (row: M, at: number) => boolean;
    /** Who asked for a row (`askerOf`), where the rows alone don't tell whose chat they are in. */
    askedBy?: (row: M) => string;
    known: Readable;
    timeoutMs: number;
    /** The agent whose chat it is (`RedactOptions.agentKey`). */
    agentKey?: string;
  },
): Promise<HistoryCut> => {
  const brought = broughtByAsker(
    rows,
    viewer.userId,
    opts.askedBy as ((row: ViewerMessage) => string) | undefined,
  );
  const broughtByAny = broughtByAsker(rows);
  const asAgent = new Set(
    rows.flatMap((row) => [...(readAsAgentBy(row, brought) ?? [])]),
  );
  const ofPerson = (ids: string[]): string[] =>
    ids.filter((id) => !asAgent.has(id));
  const own = rows.map((row, i) => isAnswer(row) && opts.isOwn(row, i));
  const read = rows.map((row, i) => {
    if (!isAnswer(row)) return [];
    // What only the steps of an answer in the agent's chat name, the agent or the person may open: `isHidden` says.
    const inSteps = new Set(
      tellsNoReads(row)
        ? ownAgentReads(row, new Set(), opts).flatMap((r) => r.ids)
        : [],
    );
    const ids = own[i] === true ? ownRecordsRead(row) : recordsRead(row);
    return ofPerson(ids).filter((id) => !inSteps.has(id));
  });
  // What the runs before one read, which its engine's state may hold though no row of theirs is in the chat any more.
  const readBefore = rows.map((row, i) => {
    if (!own[i]) return [];
    const byAgents = new Set(
      (parseSourcesGiven((row as HistoryRow).sourcesGiven)?.asAgents ?? [])
        .flatMap((part) => [...part.recordIds, ...(part.read ?? [])])
        .filter((id) => !brought.has(id)),
    );
    return ofPerson(readGiven(row)).filter((id) => !byAgents.has(id));
  });
  // The same of what service agents read as themselves, by what each can open now. What a run did not say so for is
  // left to the chat's own check (`isHidden`).
  const byAgent = rows.map((row, i) =>
    own[i]
      ? agentReadsOf(row, brought, { agentKey: opts.agentKey }, true).filter(
          (r) => !r.unsaid,
        )
      : [],
  );
  const [{ closed, removed }, toAgents] = await Promise.all([
    unreadable(
      [...new Set([...read, ...readBefore].flat())],
      viewer.orgId,
      async (ids) =>
        (
          await readableRecordIds(
            appConfig,
            viewer,
            ids,
            [],
            opts.known,
            opts.timeoutMs,
          )
        ).ids,
    ),
    Promise.all(
      [...idsByAgent(byAgent.flat())].map(
        async ([key, all]) =>
          [
            key,
            await unreadable([...all], viewer.orgId, async (ids) => {
              const answers = await readableAsAgents(
                appConfig,
                viewer,
                new Map([[key, new Set(ids)]]),
                opts.known,
                opts.timeoutMs,
              );
              return answers.get(key)?.ids ?? new Set();
            }),
          ] as const,
      ),
    ),
  ]);
  const closedToAgents = new Map(toAgents.map(([key, of]) => [key, of.closed]));
  /** What each row's run read as an agent, or was given so, that none of the agents it may have been can open. */
  const agentLost = byAgent.map((reads) =>
    reads.flatMap((r) =>
      r.ids.filter(
        (id) =>
          r.agents.every((key) => closedToAgents.get(key)?.has(id) !== false) &&
          // What someone else in the chat brought, the person may open as well as the agent.
          !(broughtByAny.has(id) && opts.known.ids.has(id)),
      ),
    ),
  );
  const unpublished = new Set(
    [...closed].filter((id) => opts.known.published?.has(id) !== true),
  );
  /** What is closed to the person for the answer at `i`, as where the chat shows it (`isAskedBy`). */
  const shutFor = (i: number): ReadonlySet<string> => {
    const row = rows[i] as M;
    const shut =
      own[i] === true &&
      (opts.askedBy?.(row) ?? viewer.userId) === viewer.userId &&
      isAskedBy(row, viewer.userId)
        ? unpublished
        : closed;
    // A record removed everywhere is no loss to the answer it emptied; one that keeps its text may state it still.
    return isEmptied(row)
      ? new Set([...shut].filter((id) => !removed.has(id)))
      : shut;
  };
  const lost = new Set([
    ...rows.flatMap((_row, i) =>
      own[i] === true
        ? [...(read[i] ?? []), ...(readBefore[i] ?? [])].filter((id) =>
            shutFor(i).has(id),
          )
        : [],
    ),
    ...agentLost.flat(),
  ]);
  const answers = new Set<number>();
  let before = false;
  rows.forEach((row, i) => {
    if (!isAnswer(row)) return;
    const shut = shutFor(i);
    const isLost =
      opts.isHidden(row, i) ||
      (read[i] ?? []).some((id) => shut.has(id)) ||
      (agentLost[i] ?? []).length > 0;
    if (
      isLost ||
      (own[i] === true && before && mayRepeatLost(row, shut, closedToAgents))
    ) {
      if (!opts.isHidden(row, i)) answers.add(i);
      if (own[i]) before = true;
    }
  });
  return { answers, textOnly: lost.size > 0 || before, lost };
};

/** An answer without what its tools were asked and returned; the question cards the person answered are their words. */
export const withoutToolResults = <M extends ViewerMessage>(m: M): M => ({
  ...m,
  referenceData: [],
  parts: (m.parts ?? []).map((part) => {
    if (part === null || WORDS.has(String(part.type))) return part;
    const tool = toolNameOf(part);
    return tool.includes('ask_user_question') ? part : { type: part.type };
  }),
});

/** The turn-start check is on the way to the first token: it gives up sooner and fails closed. */
const HISTORY_CHECK_TIMEOUT_MS = 5000;

/** Whose turn the page takes a row of `ownerId`'s chat for: who wrote or asked for it, else its sender, else the owner's. */
export const askerOnPage = (m: ViewerMessage, ownerId: string): string =>
  rowAuthorOf(m, messageActor(m, ownerId)) ?? ownerId;

/**
 * Who asked for a row, as the history sent to `viewerId`'s model takes it: whom the page takes it for, but never the
 * viewer where its sender, or the note a row keeps of who said it (`PART_AUTHOR_FIELD`), is someone else. A note of
 * null says that is not known, so the row is nobody's (''); so is a copied row with neither a name nor a note.
 */
export const askerOf = (
  m: ViewerMessage,
  viewerId: string,
  ownerId: string,
): string => {
  const { senderId, metadata, copied } = m as {
    senderId?: unknown;
    metadata?: unknown;
    copied?: unknown;
  };
  const noted = (
    metadata instanceof Map
      ? metadata.get(PART_AUTHOR_FIELD)
      : (metadata as Record<string, unknown> | null | undefined)?.[
          PART_AUTHOR_FIELD
        ]
  ) as string | null | undefined;
  const named = idOfValue(senderId) ?? rowAuthorOf(m, undefined);
  return (
    [
      idOfValue(senderId),
      noted ?? (noted === null || (copied === true && !named) ? '' : undefined),
      askerOnPage(m, ownerId),
    ].find((by) => by !== undefined && by !== viewerId) ?? viewerId
  );
};

/**
 * Of `questions` in a list `viewer` reads, those that may be another person's words. Any copied in from another chat is
 * `copied`, whomever its own note names: that of a copy's copy can name whoever made it. A row from before copies were
 * marked says it only in its chat's note (`copiedWithChat`), which is read once for all of a chat's rows. `unread`: that
 * could not be read, or the row is not a stored one.
 */
async function copiedQuestions<M extends ViewerMessage>(
  questions: M[],
  viewer: Viewer,
  chatId: string | undefined,
  deadline: number,
): Promise<Map<M, 'copied' | 'unread'>> {
  const out = new Map<M, 'copied' | 'unread'>();
  const asked: Array<{ m: M; id: string; sessionId?: string; seq?: number }> =
    [];
  for (const m of questions) {
    const id = idOfValue(m._id);
    if (
      (m as { copied?: unknown }).copied === true ||
      askerOf(m, viewer.userId, viewer.userId) !== viewer.userId
    )
      out.set(m, 'copied');
    else if (id === undefined) out.set(m, 'unread');
    else
      asked.push({
        m,
        id,
        sessionId:
          idOfValue((m as { sessionId?: unknown }).sessionId) ?? chatId,
        seq: seqOf(m),
      });
  }
  if (asked.length === 0) return out;
  try {
    // A page's rows don't say which chat they are of.
    const placeless = asked.filter(
      ({ sessionId, seq }) => sessionId === undefined || seq === undefined,
    );
    const places =
      placeless.length === 0
        ? undefined
        : await askBefore(deadline, () =>
            storedPlacesOf(viewer.orgId)(placeless.map(({ id }) => id)),
          );
    const placed = asked.map(({ m, id, sessionId, seq }) => ({
      m,
      at:
        sessionId !== undefined && seq !== undefined
          ? { sessionId, seq }
          : places?.get(id),
    }));
    const notes = new Map(
      await Promise.all(
        [...new Set(placed.flatMap(({ at }) => at?.sessionId ?? []))].map(
          async (id) => {
            const chat = await askBefore(deadline, () =>
              getConversationRepository().findById(id),
            );
            const note: unknown = chat?.metadata;
            return [
              id,
              chat === null || idOfValue(chat.orgId) !== viewer.orgId
                ? undefined
                : ((note instanceof Map
                    ? Object.fromEntries(note)
                    : (note ?? {})) as Record<string, unknown>),
            ] as const;
          },
        ),
      ),
    );
    for (const { m, at } of placed) {
      const note = at && notes.get(at.sessionId);
      if (at === undefined || note === undefined) out.set(m, 'unread');
      else if (copiedWithChat(note, at.seq)) out.set(m, 'copied');
    }
  } catch {
    for (const { m } of asked) out.set(m, 'unread');
  }
  return out;
}

/** `rows` for another person than the chat's owner, those that name nobody naming the owner, whose they are. */
const namingOwner = <M extends ViewerMessage>(
  rows: M[],
  userId: string,
  ownerId: string,
): M[] =>
  ownerId === userId
    ? rows
    : rows.map((m) =>
        actorNamedBy(m) === undefined ? { ...m, requestedBy: ownerId } : m,
      );

/**
 * The stored history of a chat as the model may be told it: an answer that used
 * a record `viewer` can no longer read (or cannot be confirmed readable) goes
 * with no text, so a follow-up cannot make the model repeat it. So does one whose
 * run read a lost one, or that may repeat one left out; the rest then go as their
 * text (`leftOutOfHistory`). Results nothing says the whole source of never go.
 * An answer another person asked for is judged by all its run read. `ownerId` has
 * the chat: a row that names nobody is theirs.
 */
export const historyForModel = async <M extends ViewerMessage>(
  appConfig: AppConfig,
  viewer: Viewer,
  stored: M[],
  known: Readable = newReadable(),
  /** Every caller says both: left out, they would read as no agent's chat, or as the reader's own. */
  chatOf: {
    /** The agent whose chat it is (`RedactOptions.agentKey`), or that there is none. */
    agentKey: string | undefined;
    /** The chat's owner, whose a row that names nobody is. */
    ownerId: string;
  },
): Promise<M[]> => {
  const until = Date.now() + HISTORY_CHECK_TIMEOUT_MS;
  const { ownerId, ...chat } = chatOf;
  const messages = namingOwner(stored, viewer.userId, ownerId);
  const askedBy = (m: M): string => askerOf(m, viewer.userId, ownerId);
  const seen = await redactMessagesFor(
    appConfig,
    viewer,
    messages,
    () => viewer.userId,
    {
      known,
      timeoutMs: HISTORY_CHECK_TIMEOUT_MS,
      noNames: true,
      agentReadsCount: true,
      askedBy,
      whole: true,
      ...chat,
    },
  );
  const isHidden = (m: M | undefined): boolean =>
    m === undefined ||
    (m as { answerHidden?: unknown }).answerHidden !== undefined;
  const cut = await leftOutOfHistory(appConfig, viewer, messages, {
    // A row that is nobody's, or noted as another's, may still be what their next answers repeat: lost, it counts.
    isOwn: (m) => (actorNamedBy(m) ?? viewer.userId) === viewer.userId,
    askedBy,
    isHidden: (_m, i) => isHidden(seen[i]),
    known,
    timeoutMs: Math.max(1, until - Date.now()),
    ...chat,
  });
  return seen.map((m, i) => {
    if (isHidden(m)) return { ...m, content: '' };
    if (cut.answers.has(i))
      return { ...(hiddenAnswer(m, ANSWER_LOST) as M), content: '' };
    // By the stored row: what the view above left of it says less of what its run read.
    return isAnswer(m) && (cut.textOnly || resultsUnlisted(messages[i] as M))
      ? withoutToolResults(m)
      : m;
  });
};

/** A turn waits this long to learn which of the sources its question picks are open to its asker. */
const PICKS_CHECK_MS = 5000;

/**
 * Of a chat's `stored` answers, the doubt each of `given` brings what is made from it (`memoryDoubts`). Those not given
 * count only for one after them that may repeat them.
 */
const givenDoubts = async (
  orgId: string,
  stored: readonly ViewerMessage[],
  given: ReadonlySet<ViewerMessage>,
  deadline: number,
): Promise<Map<ViewerMessage, MemoryDoubt | undefined>> => {
  const last = stored
    .map((m) => given.has(m) && !isBareError(m) && !saysNoneUnnamed(m))
    .lastIndexOf(true);
  const answers = stored.filter(
    (m, i) => given.has(m) || (i < last && isAnswer(m)),
  );
  const own = await mapWithConcurrency(answers, RUN_JOURNAL_READS, (m) =>
    ownMemoryDoubt(m, (m as { label?: unknown }).label, (runId) =>
      askBefore(deadline, async () => memoryReached?.(orgId, runId)),
    ),
  );
  const doubts = memoryDoubts(answers, own);
  return new Map(answers.map((m, i) => [m, doubts[i]]));
};

/** What the rows of a chat that were copied so far say of memories, for those copied after them (`withMemoryWord`). */
export interface CopiedMemories {
  earlier?: MemoryDoubt;
}

/**
 * `rows` as a copy takes them, before it leaves their runs behind: an ordinary chat's answer from before lists said so
 * says that no memory reached it, which nothing on its copy could tell later. As in its own chat, that is one with no
 * label whose run, if it names one, is no harness run a memory reached, and that comes after no answer one reached,
 * whose text it may repeat. Any other goes as it is: its copy is judged by what it says itself. Rejects when a run can't
 * be asked: the copy could never be told, so none is made then. `so` is kept between the batches of one copy.
 */
export const withMemoryWord = async <R extends object>(
  orgId: string,
  rows: readonly R[],
  so: CopiedMemories = {},
): Promise<R[]> => {
  // After one that a memory nothing names reached, only an answer whose list says it was given none can still say so.
  const isSettled = (row: R): boolean =>
    so.earlier === 'unnamed' && !saysNoneUnnamed(row);
  const labelOf = (row: R): unknown => (row as { label?: unknown }).label;
  const own = await mapWithConcurrency(rows, RUN_JOURNAL_READS, async (row) =>
    isAnswer(row as ViewerMessage) && !isSettled(row)
      ? ownMemoryDoubt(row, labelOf(row), async (runId) =>
          memoryReached?.(orgId, runId).catch((error: unknown) => {
            logger.warn('conversation.copy_check_failed', {
              org_id: orgId,
              run_id: runId,
              error_type: error instanceof Error ? error.name : typeof error,
            });
            throw error;
          }),
        )
      : undefined,
  );
  const doubts = memoryDoubts(rows, own, so.earlier);
  so.earlier = doubts.includes('unnamed')
    ? 'unnamed'
    : (so.earlier ?? doubts.find((doubt) => doubt !== undefined));
  return rows.map((row, i) => {
    const { copied, sourcesRead, sourcesGiven } = row as {
      copied?: unknown;
      sourcesRead?: unknown;
      sourcesGiven?: object | null;
    };
    const read = parseSourcesRead(sourcesRead);
    if (
      !isAnswer(row) ||
      read === undefined ||
      read.memories !== undefined ||
      copied === true ||
      labelOf(row) != null ||
      doubts[i] === 'unnamed'
    )
      return row;
    if (doubts[i] === 'unasked') throw new CopyUncheckedError();
    const given = parseSourcesGiven(sourcesGiven);
    return {
      ...row,
      sourcesRead: { ...(sourcesRead as object), memories: false },
      ...(given !== undefined &&
        given.memories === undefined && {
          sourcesGiven: { ...sourcesGiven, memories: false },
        }),
    };
  });
};

/**
 * What the answers among `given` used, for the answer their history is given to (`SourcesGiven`): what the check above
 * judges each by. `given` is what the model gets of `stored`, the same rows as they are stored; one a check withheld, or
 * one a deleted record emptied, gave nothing. What an earlier run read without citing it, or as a service agent, is told
 * apart (`read`), as its asker's answer is judged without it; the agent's also by agent (`asAgents`), which has to be
 * able to open it still.
 */
export const sourcesGivenBy = async (
  viewer: Pick<Viewer, 'userId' | 'orgId'>,
  stored: readonly object[],
  given: readonly object[],
  opts: {
    agentChat?: boolean;
    /** The agent whose chat it is (`RedactOptions.agentKey`). */
    agentKey?: string;
    /** The chat's owner, whose a row that names nobody is; the viewer, by default. */
    ownerId?: string;
    /** Epoch ms the runs of older answers are asked until; by default as long as the history's own check may take. */
    deadline?: number;
  } = {},
): Promise<SourcesGiven> => {
  const told = new Set(
    given.flatMap((row) => {
      const id = idOfValue((row as ViewerMessage)._id);
      return id === undefined || isWithheld(row) ? [] : [id];
    }),
  );
  const rows = stored as readonly ViewerMessage[];
  const answers = rows.filter((m) => {
    const id = idOfValue(m._id);
    return isAnswer(m) && id !== undefined && told.has(id) && !isEmptied(m);
  });
  const bare = answers.flatMap((m) =>
    (m.citations ?? []).flatMap((c) => {
      const doc = citedDoc(c);
      return typeof doc === 'string' ? [doc] : [];
    }),
  );
  const metas = new Map<string, CitedMeta | undefined>();
  if (bare.length > 0) {
    const docs = await getConversationRepository().getCitations(
      [...new Set(bare)],
      viewer.orgId,
    );
    for (const doc of docs) if (doc._id) metas.set(doc._id, doc.metadata);
  }
  const brought = broughtByAsker(rows, viewer.userId, (m) =>
    askerOf(m, viewer.userId, opts.ownerId ?? viewer.userId),
  );
  const broughtByAny = broughtByAsker(rows);
  const isTold = new Set(answers);
  const doubts = await givenDoubts(
    viewer.orgId,
    rows,
    isTold,
    opts.deadline ?? Date.now() + HISTORY_CHECK_TIMEOUT_MS,
  );
  // The files of every question the model gets, also one whose answer it doesn't.
  const parts: SourcesGiven[] = [
    {
      recordIds: [],
      read: rows.flatMap((m) =>
        m.messageType === 'user_query' && told.has(idOfValue(m._id) ?? '')
          ? attachedIds(m)
          : [],
      ),
      complete: true,
    },
  ];
  let questions: ViewerMessage[] = [];
  // Whether every answer and every file so far is among what is given: an older answer does not say what it was given.
  let givenAll = true;
  for (const m of rows) {
    if (startsTurn(m)) questions = [];
    if (m.messageType === 'user_query') questions.push(m);
    if (
      isAnswer(m)
        ? !isTold.has(m) && !gaveNothing(m)
        : attachedIds(m).length > 0 && !told.has(idOfValue(m._id) ?? '')
    )
      givenAll = false;
    if (!isTold.has(m)) continue;
    const mine =
      askerOf(m, viewer.userId, opts.ownerId ?? viewer.userId) ===
      viewer.userId;
    const agentRead = mine ? readAsAgentBy(m, brought) : undefined;
    const before = (m as { sourcesGiven?: unknown }).sourcesGiven;
    const kept = parseSourcesGiven(before);
    const inherited = mine ? kept : sourcesGivenToOthers(before, true);
    // What this answer's own question picked while it was closed to them; one it was given from an earlier turn counts there.
    // A service agent's run may have read it all the same.
    const unopened = new Set(
      mayReadAsAgent(m, opts.agentKey) ? [] : stillUnopened(inherited, m),
    );
    const part: Required<
      Omit<
        SourcesGiven,
        | 'readCut'
        | 'allNamed'
        | 'olderText'
        | 'tooMany'
        | 'asAgents'
        | 'counted'
        | 'tallied'
        | 'unopened'
        | 'memories'
        | 'memoriesNamed'
      >
    > &
      Pick<
        SourcesGiven,
        | 'readCut'
        | 'allNamed'
        | 'olderText'
        | 'tooMany'
        | 'asAgents'
        | 'counted'
        | 'tallied'
        | 'memories'
        | 'memoriesNamed'
      > = {
      recordIds: [],
      urls: [],
      picked: [],
      read: [],
      mayLack: [...(agentRead ?? [])],
      complete: true,
    };
    const add = (id: string): void => {
      if (agentRead?.has(id) === true) part.read.push(id);
      else part.recordIds.push(id);
    };
    for (const c of m.citations ?? []) {
      if (c === null) continue;
      const doc = citedDoc(c);
      const meta = typeof doc === 'string' ? metas.get(doc) : doc?.metadata;
      const id = meta?.recordId ?? '';
      if (id.startsWith(LIVE_RECORD_ID_PREFIX)) {
        // Only who read a live item has it as theirs (`namesAllItRead`).
        if (!mine) part.complete = false;
      } else if (id !== '' && !isPage(meta)) add(id);
      else if (id !== '') part.urls.push(id);
      else if ((meta?.webUrl ?? '') !== '') part.urls.push(meta?.webUrl ?? '');
      else if (meta === undefined) part.complete = false;
    }
    for (const row of [m, ...questions]) {
      part.recordIds.push(...attachedIds(row));
      for (const e of row.referenceData ?? []) {
        const id = e === null ? '' : (e.recordId ?? refMeta(e) ?? '');
        if (id !== '') add(id);
        else if ((e?.webUrl ?? '') !== '') part.urls.push(e?.webUrl ?? '');
        // Named by the vendor's id alone, which no check can decide.
        else if (e !== null) part.readCut = true;
      }
      const filters =
        agentRead !== undefined || (opts.agentChat === true && mine)
          ? (namedByAsker(row.appliedFilters) as object | undefined)
          : row.appliedFilters;
      part.picked.push(
        ...filterLists(filters)
          .flatMap(([, list]) => list.flatMap(refIds))
          .filter((id) => !unopened.has(id)),
      );
    }
    // What its sources, its question or a file named: no record its run only counted (`SourcesRead.counted`).
    const named = new Set([
      ...part.recordIds,
      ...part.read,
      ...part.picked,
      ...broughtByAny,
    ]);
    if (mine)
      part.recordIds.push(
        ...readUnshown(m, brought, opts.agentChat === true),
        // Not the agent's, so its asker has to be able to open it still, cited or not (`agentReadsCheck`).
        ...(agentRead === undefined
          ? []
          : recordsSaidRead(m).filter((id) => brought.has(id))),
      );
    // Whoever asked for it, what is made from it stays only while the agent can open what it read. What an asker brought
    // is among it: `agentReadsCheck` tells whom to ask; where the label names it, the label of what it was made from does.
    const covered = mine ? brought : broughtByAny;
    const byLabel = new Set(
      [...askedByLabel(m)].filter((id) => covered.has(id)),
    );
    const asAgents = ownAgentReads(m, byLabel, opts).flatMap((r) =>
      r.agents.map((agentKey) => ({
        agentKey,
        recordIds: r.ids.filter((id) => r.named.has(id)),
        read: r.ids.filter((id) => !r.named.has(id)),
      })),
    );
    if (asAgents.length > 0) part.asAgents = asAgents;
    if (
      !gaveNothing(m) &&
      (!(namesAllItRead(m) || namesOwnReads(m)) || hasUnnamedResults(m))
    )
      part.readCut = true;
    if (!gaveNothing(m)) {
      if (doubts.get(m) !== undefined) part.memories = true;
      else if (labelNamesMemories(m)) {
        part.memories = true;
        part.memoriesNamed = true;
      }
    }
    const read = parseSourcesRead((m as { sourcesRead?: unknown }).sourcesRead);
    if (read !== undefined) {
      const ids = read.recordIds.filter(
        (id) => !id.startsWith(LIVE_RECORD_ID_PREFIX),
      );
      const whole = read.complete && ids.length === read.recordIds.length;
      // Only who asked keeps a figure they were told whatever becomes of what it rests on.
      const tallied = read.tallied ?? [];
      part.counted = [...(read.counted ?? []), ...(mine ? [] : tallied)].filter(
        (id) => !named.has(id),
      );
      if (mine) part.tallied = tallied.filter((id) => !named.has(id));
      if (mine) {
        part.read.push(...ids);
        // It may have been read as the agent itself: not known to be the asker's.
        if (opts.agentChat === true && !saysWhoRead(m))
          part.mayLack.push(...ids);
      } else {
        // Another person's answer is read by what its run read too, cited or not.
        part.recordIds.push(...ids);
        if (!whole) part.complete = false;
      }
    }
    for (const recordId of namedByLabelAlone(m)) {
      if (!mine) part.recordIds.push(recordId);
      else {
        part.read.push(recordId);
        // A label doesn't say whom the run read as.
        if (opts.agentChat === true) part.mayLack.push(recordId);
      }
    }
    // It counts what the answer was given among what it names, so it says nothing on a row that lost that list.
    if (part.readCut === true && part.complete && saysAllNamed(m))
      part.allNamed = true;
    if (
      part.readCut === true &&
      part.complete &&
      givenAll &&
      isOlderText(m, questions, metas)
    )
      part.olderText = true;
    parts.push(part);
    if (inherited !== undefined)
      parts.push({
        ...inherited,
        ...(kept?.asAgents && { asAgents: kept.asAgents }),
      });
  }
  const all = joinSourcesGiven(parts);
  // Every stored answer was looked at: this list can say that none came.
  return { ...all, memories: all.memories ?? false };
};

/** The sources `given` says were closed as `row`'s question was asked, without those its run read once they opened. */
const stillUnopened = (
  given: SourcesGiven | undefined,
  row: object,
): string[] => {
  const read = new Set(
    parseSourcesRead((row as { sourcesRead?: unknown }).sourcesRead)?.recordIds,
  );
  return (given?.unopened ?? []).filter((id) => !read.has(id));
};

/**
 * `given`, for the answer to a question that picks `filters`: beside it, which of those sources its asker can't open as
 * they ask (`SourcesGiven.unopened`). One that is published to them, or that the check could not settle, is not among
 * them, so it counts as any picked one.
 * In an agent's chat only what the asker named themself is theirs (`namedByAsker`). It never rejects.
 * `sent`: what the run searches. A reader sees only the stored `filters` on the question, so a source that is not
 * among them is named on the answer.
 */
export const givenWithPicks = async (
  appConfig: AppConfig | undefined,
  viewer: Viewer,
  filters: object | null | undefined,
  given: SourcesGiven | Promise<SourcesGiven>,
  opts: { agentChat?: boolean; timeoutMs?: number; sent?: object } = {},
): Promise<SourcesGiven> => {
  const idsIn = (scope: object | undefined): string[] =>
    filterLists(scope).flatMap(([, list]) => list.flatMap(refIds));
  const pickedIn = (scope: object | undefined): string[] =>
    idsIn(
      opts.agentChat === true
        ? (namedByAsker(scope) as object | undefined)
        : scope,
    );
  const asked = filters ?? undefined;
  const stored = new Set(idsIn(asked));
  const added = pickedIn(opts.sent).filter((id) => !stored.has(id));
  const picks = [...pickedIn(asked), ...added];
  if (picks.length === 0) return given;
  const [before, readable] = await Promise.all([
    given,
    appConfig === undefined
      ? newReadable()
      : readableRecordIds(
          appConfig,
          viewer,
          picks,
          [],
          newReadable(),
          opts.timeoutMs ?? PICKS_CHECK_MS,
        ),
  ]);
  const closed = picks.filter(
    (id) =>
      readable.asked.has(`i:${id}`) &&
      !readable.ids.has(id) &&
      readable.published?.has(id) !== true &&
      readable.publishedUnread?.has(id) !== true,
  );
  const open = added.filter((id) => !closed.includes(id));
  return withPicksClosed(
    open.length === 0
      ? before
      : joinSourcesGiven([
          before,
          { recordIds: [], picked: open, complete: true },
        ]),
    picks,
    closed,
  );
};

/**
 * Tools whose results are drawn only from what `sourcesRead` names (records, and the folders, groups and apps a listing
 * shows), by the name a stored step has. Named one by one, so a tool nobody looked at stays unnamed: the Python test
 * `test_sources_read.py` fails until a new knowledge tool is here or on its list of those that show more than they name.
 */
const RECORD_TOOLS: ReadonlySet<string> = new Set([
  'knowledgegraph__search',
  'knowledgegraph__fetch_record',
  'knowledgegraph__summarize',
  'retrieval__search_internal_knowledge',
  'retrieval_search_internal_knowledge',
]);

/**
 * Those that also show folders, groups, apps and names found in records they don't list. `sourcesRead` names these only
 * on an answer that stores `sourcesGiven` too: an older one can call its list complete without them.
 */
const LISTING_TOOLS: ReadonlySet<string> = new Set([
  'knowledgegraph__lookup_record',
  'knowledgegraph__navigate',
  'knowledgegraph__list_files',
  'knowledgegraph__search_entities',
  'knowledgegraph__search_timeline',
  'knowledgehub__list_files',
]);

/**
 * Tools whose results hold nothing of a record: public web pages, the question to the person, the list of tools the run
 * may use, and its own plan and answer.
 */
const OPEN_TOOLS: ReadonlySet<string> = new Set([
  'web_search',
  'fetch_url',
  'dynamic__web_search',
  'dynamic__fetch_url',
  'ask_user_question',
  'internaltools__ask_user_question',
  'list_toolsets',
  'search_tools',
  'fetch_tools',
  'write_todos',
  'final_answer',
]);

/** Tools that bring a run nothing it did not hold: they answer from their own arguments, or say what became of a call. */
const QUIET_TOOLS: ReadonlySet<string> = new Set([
  'calculator__calculate_single_operand',
  'calculator__calculate_two_operands',
  'calculator__evaluate_expression',
  'calculator__date_difference',
  'calculator__count_text',
  'date_calculator__get_exclusion_dates',
  'date_calculator__list_weekend_dates',
  'date_calculator__parse_holiday_dates',
  'image_generator__generate_image',
  'artifacts__save_artifact',
  'artifacts__update_artifact',
  'artifacts__promote_artifact',
  'remember',
  'create_plan',
  'critique_plan',
  'verify_result',
]);

/**
 * Tools that bring a run what its lists name: its memories, each with the sources it was made from, the agent's own
 * skills, and the asker's schedules.
 */
const TOLD_TOOLS: ReadonlySet<string> = new Set([
  'recall_memories',
  'load_skill',
  'load_skill_resource',
  'skill_search',
  'skills_list',
  'schedule_create',
  'schedule_delete',
  'schedule_find',
  'schedule_update',
]);

/** The sub-agents that work inside their caller's run: what they brought it are the results of their own steps. */
const SUB_AGENT_TOOLS: ReadonlySet<string> = new Set([
  'web_agent',
  'coding_agent',
  'internal_exploration_agent',
]);

/**
 * The record query, whose totals and groups tell of records it does not list. A list stored with its calls counted names
 * all they rest on (`SourcesRead.tallied`), or says that it can't; for one from before, nothing does.
 */
const RECORD_QUERY = 'knowledgegraph__find_records';

/** Whether a stored list speaks for what the record queries of its run told. */
const namesQueries = (row: object): boolean => {
  const read = parseSourcesRead((row as { sourcesRead?: unknown }).sourcesRead);
  return read?.callsCounted === true && read.complete;
};

/**
 * The knowledge tools: `sourcesRead` names what they returned, or says that it can't. Not the two that report on records
 * they don't list: of the record query, `namesQueries` says it. An MCP server's tools are `mcp_…`.
 */
const KNOWLEDGE_TOOL =
  /^(?!knowledgegraph__find_(records|co_mentioned_entities)$)(knowledgegraph|knowledgehub|retrieval)_/;

/** The parts that hold only the run's own words or the person's. */
const WORDS: ReadonlySet<string> = new Set([
  'text',
  'reasoning',
  'user_input',
  'context_compacted',
]);

/**
 * Whether an answer keeps no list of what its run read, so that nothing on it says whether a memory reached it. A bare
 * error is the product's own words.
 */
const readIsUnknown = (row: object): boolean => {
  const m = row as ViewerMessage & { sourcesRead?: unknown };
  return (
    (m.sourcesRead ?? null) === null &&
    (m.messageType !== 'error' || (m.parts ?? []).length > 0)
  );
};

/** Whether an answer's lists say a memory reached its run, or an answer it was given. */
const listsSayMemory = (row: object): boolean => {
  const m = row as { sourcesRead?: unknown; sourcesGiven?: unknown };
  return (
    parseSourcesRead(m.sourcesRead)?.memories === true ||
    parseSourcesGiven(m.sourcesGiven)?.memories === true
  );
};

/** Whether both lists of an answer were kept: its label is then from after labels named memories. */
const keptBothLists = (row: object): boolean =>
  ((row as { sourcesGiven?: unknown }).sourcesGiven ?? null) !== null &&
  !readIsUnknown(row);

/** An error with none of its run's steps: the product's own words, which hold nothing the run was given. */
const isBareError = (row: object): boolean => {
  const m = row as { messageType?: unknown; sourcesRead?: unknown };
  return (
    m.messageType === 'error' &&
    (m.sourcesRead ?? null) === null &&
    !readIsUnknown(row)
  );
};

/** Whether an answer says itself that no memory reached it. A list stored before lists said so leaves that open. */
const saysNoMemory = (row: object): boolean => {
  const { sourcesRead } = row as { sourcesRead?: unknown };
  return (
    !reachedByMemory(row) &&
    (parseSourcesRead(sourcesRead)?.memories === false ||
      (isBareError(row) && keptBothLists(row)))
  );
};

/** Whether an answer's own label names the memories behind it. */
const labelNamesMemories = (row: object): boolean =>
  (parseTurnLabel((row as { label?: unknown }).label ?? undefined)?.memories
    ?.length ?? 0) > 0;

/**
 * Whether an answer says that no memory nothing names came with what it was given. A list kept before one told so, and
 * one cut or not to be read, leave that open. Its own run's memories are another matter (`ownMemoryDoubt`).
 */
export const saysNoneUnnamed = (row: object): boolean => {
  const { sourcesGiven } = row as { sourcesGiven?: unknown };
  const given = parseSourcesGiven(sourcesGiven);
  return (
    (given?.memories === false || given?.memoriesNamed === true) &&
    listsAllGiven(sourcesGiven)
  );
};

/**
 * Whether a memory reached an answer's run, or that of an earlier answer it was given. No list of sources names a
 * memory, so such an answer is not judged by its lists alone.
 */
export const reachedByMemory = (row: object): boolean => {
  const m = row as { label?: unknown; sourcesGiven?: unknown };
  if (listsSayMemory(row)) return true;
  // An answer from before its lists said so tells by its label, where it was read with it; an incomplete one names none.
  if ((m.label ?? null) === null) return false;
  const label = parseTurnLabel(m.label);
  return (
    label === null ||
    (label.memories?.length ?? 0) > 0 ||
    (!label.complete && (m.sourcesGiven ?? null) === null)
  );
};

/**
 * Whether an answer's run was given what earlier turns' tools returned (`earlierResults`) and no whole list says what
 * those results came from (`sourcesGiven`): nothing then tells who may read it but its asker. With a whole list it is
 * judged by that list, as any answer is, unless a memory reached it (`reachedByMemory`).
 */
export const hasUnnamedResults = (row: object): boolean => {
  const m = row as { earlierResults?: unknown; sourcesGiven?: unknown };
  return (
    m.earlierResults === true &&
    (!listsAllGiven(m.sourcesGiven) || reachedByMemory(m))
  );
};

/**
 * Whether the AI backend said of this stored answer that its two lists name all that reached it (`SourcesRead.allNamed`),
 * where its steps can't say it. It holds with both lists alone, for a whole answer, and not over a live item, nor over
 * a call that failed (`failedUnnamed`), which it does not count.
 */
const saysAllNamed = (m: ViewerMessage): boolean => {
  const row = m as {
    sourcesRead?: unknown;
    sourcesGiven?: unknown;
    status?: unknown;
  };
  const read = parseSourcesRead(row.sourcesRead);
  return (
    read?.allNamed === true &&
    (row.sourcesGiven ?? null) !== null &&
    m.messageType !== 'error' &&
    row.status !== 'stopped' &&
    !failedUnnamed(m.parts ?? [], namesQueries(m)) &&
    !read.recordIds.some((id) => id.startsWith(LIVE_RECORD_ID_PREFIX)) &&
    // Named by the vendor's id alone, which no check can decide.
    !(m.referenceData ?? []).some((e) => e !== null && !namesPlace(e))
  );
};

/** The parts beside a run's calls that hold nothing a tool returned: its plan, its cards, and what it went without. */
const NO_RESULTS: ReadonlySet<string> = new Set([
  ...WORDS,
  'plan',
  'approval',
  'slash_command',
  'connect',
  'mcp_sign_in',
  'notice',
]);

/**
 * Whether one of an answer's steps, or of its sub-agents', brought its run something on no list of what its tools name:
 * a connector's or an MCP server's tool, answered or failed, code, or a tool nobody looked at. One that was refused, or
 * waits to be allowed, ran nothing. `counted`: its lists were stored with such calls taken into account, so they also
 * speak for work whose own steps are not here (a sub-agent's run, an engine's).
 */
const stepsUseUnnamed = (
  parts: ReadonlyArray<object | null>,
  counted: boolean,
  named: (tool: string) => boolean = () => false,
): boolean =>
  parts.some((entry) => {
    if (entry === null) return false;
    const part = entry as {
      type?: unknown;
      status?: unknown;
      dryRun?: unknown;
      parts?: unknown;
    };
    if (NO_RESULTS.has(String(part.type))) return false;
    if (part.type !== 'tool_call')
      return Array.isArray(part.parts) && part.parts.length > 0
        ? stepsUseUnnamed(part.parts as Array<object | null>, counted, named)
        : !counted;
    if (
      part.status === 'blocked' ||
      part.status === 'awaiting_approval' ||
      (part.dryRun ?? null) !== null
    )
      return false;
    const tool = toolNameOf(part);
    // The sub-agents' steps may not be here: a stopped run stores none.
    if (SUB_AGENT_TOOLS.has(tool))
      return (
        !counted &&
        !parts.some(
          (p) => (p as { type?: unknown } | null)?.type === 'sub_agent',
        )
      );
    return !(
      KNOWLEDGE_TOOL.test(tool) ||
      OPEN_TOOLS.has(tool) ||
      QUIET_TOOLS.has(tool) ||
      TOLD_TOOLS.has(tool) ||
      conversationExtensions().views.readsNothing?.(tool) === true ||
      named(tool)
    );
  });

/**
 * Whether one of these steps, or of their sub-agents', ran and failed, of a tool whose results no list names. One
 * called in a way its tool does not take (`invalid_call`) was answered by the platform in its own words. A step the
 * page never shows is not here: the run's own list counts it (`isUnnamedFailure`). A stopped call, or one that ran
 * out of time, is stored as failed too. `queriesNamed`: the answer's list speaks for its record queries (`namesQueries`).
 */
const failedUnnamed = (
  parts: ReadonlyArray<object | null>,
  queriesNamed: boolean,
): boolean =>
  parts.some((entry) => {
    const part = entry as {
      type?: unknown;
      status?: unknown;
      errorCode?: unknown;
      parts?: unknown;
    } | null;
    return part?.type === 'tool_call'
      ? part.status === 'failed' &&
          part.errorCode !== 'invalid_call' &&
          stepsUseUnnamed(
            [part],
            true,
            (tool) =>
              ACCOUNTED_TOOLS.has(tool) ||
              (queriesNamed && tool === RECORD_QUERY),
          )
      : Array.isArray(part?.parts) &&
          failedUnnamed(part.parts as Array<object | null>, queriesNamed);
  });

/**
 * The tools an answer's label counts by itself and that reach no connector or MCP server: code in the sandbox, SQL over
 * indexed tables, the code graph, and the agent's writes to its skills. Their results are on no list of names, so of
 * them the label is asked, never of a tool that is not here.
 */
const NAMED_BY_LABEL =
  /^(run_code|install_packages|read_sandbox_file|skill_manage|coding_sandbox__.+|codegraph__.+|database_sandbox__execute_sqlite|sql__(execute_sql_query|discover_related_tables|get_table_relations))$/;

/** Whether one of these steps, or of their sub-agents', called a tool only the label speaks for. */
const callsNamedByLabel = (parts: ReadonlyArray<object | null>): boolean =>
  parts.some((entry) => {
    const part = entry as { type?: unknown; parts?: unknown } | null;
    return part?.type === 'tool_call'
      ? NAMED_BY_LABEL.test(toolNameOf(part))
      : Array.isArray(part?.parts) &&
          callsNamedByLabel(part.parts as Array<object | null>);
  });

/**
 * The first `tagset` whose labels say of every call of a service agent's run on whose sign-in it was made. Earlier ones,
 * and a harness run's, don't say it for certain.
 */
const SIGN_INS_SAID_SINCE = 3;

/**
 * Whether an answer's steps and what it stores of its reads (`sourcesRead`) keep it from a reader who did not ask,
 * whatever its `label` allows: a connector's or an MCP server's call, answered or failed, or a tool nobody looked at.
 * For such a reader the label and the steps must both allow it. The label alone decides for the tools it names itself
 * (`NAMED_BY_LABEL`), and for a service agent's answered calls on the agent's own sign-in, where it says for certain
 * that they were: what they read goes to the people who can use the agent. A failed call keeps it whatever the label.
 */
export const labelMayLack = (
  row: object,
  label: { tagset: number; direct: { agents: ReadonlyArray<unknown> } },
): boolean => {
  const m = row as ViewerMessage & { sourcesRead?: unknown };
  const parts = m.parts ?? [];
  const queriesNamed = namesQueries(m);
  if (failedUnnamed(parts, queriesNamed)) return true;
  if (
    label.tagset >= SIGN_INS_SAID_SINCE &&
    label.direct.agents.some(
      (agent) => (agent as { kind?: unknown } | null)?.kind === 'service',
    )
  )
    return false;
  const stored = m.sourcesRead ?? null;
  const read = parseSourcesRead(stored);
  if (
    stored !== null &&
    (read === undefined ||
      read.recordIds.some((id) => id.startsWith(LIVE_RECORD_ID_PREFIX)))
  )
    return true;
  const short = read?.complete === false;
  const counted = read?.callsCounted === true && !short;
  if (counted && read.allNamed === true) return false;
  return (
    stepsUseUnnamed(
      parts,
      counted,
      (tool) =>
        NAMED_BY_LABEL.test(tool) || (queriesNamed && tool === RECORD_QUERY),
    ) ||
    // A list that is not whole keeps it too, unless a call the label speaks for made it so.
    (short && !callsNamedByLabel(parts))
  );
};

/** `labelMayLack` for the label of an answer's own run (`label`), which says nothing of an agent's own sign-in. */
export const turnLabelMayLack = (row: object): boolean =>
  labelMayLack(row, { tagset: 0, direct: { agents: [] } });

/**
 * Whether an answer's run used something nothing names, by its steps: `sourcesRead` says so too where the build that
 * stored it counted them (`SourcesRead.callsCounted`). An answer that kept no steps, and whose copy lost them, is judged
 * by its list alone, where that was counted.
 */
const usedUnnamed = (m: ViewerMessage): boolean => {
  if (saysAllNamed(m)) return false;
  const counted =
    parseSourcesRead((m as { sourcesRead?: unknown }).sourcesRead)
      ?.callsCounted === true;
  if ((m as { activityWithheld?: unknown }).activityWithheld === true)
    return !counted;
  const queriesNamed = namesQueries(m);
  return stepsUseUnnamed(
    m.parts ?? [],
    counted,
    (tool) => queriesNamed && tool === RECORD_QUERY,
  );
};
/**
 * Whether an answer stored with an unknown label names all its own run read all the same. The label of a run that was
 * given its chat's earlier turns is stored unknown for what those held (`hostRowFields`); `sourcesRead` was held against
 * the run's own label first (`withCallsCounted`), and `sourcesGiven` speaks for the earlier turns. Without that list
 * nothing does.
 */
const namesOwnReads = (m: ViewerMessage): boolean => {
  const row = m as {
    sourcesRead?: unknown;
    sourcesGiven?: unknown;
    label?: unknown;
    status?: unknown;
  };
  const read = parseSourcesRead(row.sourcesRead);
  return (
    parseTurnLabel(row.label)?.complete === false &&
    read?.complete === true &&
    read.callsCounted === true &&
    !read.recordIds.some((id) => id.startsWith(LIVE_RECORD_ID_PREFIX)) &&
    parseSourcesGiven(row.sourcesGiven) !== undefined &&
    m.messageType !== 'error' &&
    row.status !== 'stopped' &&
    !usedUnnamed(m)
  );
};

/** Whether a stored step asked for records by people: several of one name are then listed, with no record beside them. */
const asksForPeople = (part: object): boolean => {
  const { args } = part as { args?: unknown };
  const text = typeof args === 'string' ? args : JSON.stringify(args ?? '');
  // A step whose arguments were cut may have asked for them too.
  return text.includes('"people"') || text.includes('"__truncated__"');
};

/** Whether an answer cites anything but public pages; a citation that can't be read counts. */
export const citesRecord = (row: object): boolean =>
  ((row as ViewerMessage).citations ?? []).some((c) => {
    const doc = citedDoc(c);
    return typeof doc === 'string' || !isPage(doc?.metadata);
  });

/**
 * Whether an answer names everything its tools returned, so that a reader who can open all it names can read whatever a
 * later answer took from them. Its label says so where it has one; without one, its steps do, each of them known. A step
 * of any other kind (a connector action, code, a sub-agent, an engine's work), one left out, a live item, and a list
 * that is incomplete or missing beside a source are all unnamed. So is a copy with no label: what it had is not known.
 * A failed or stopped answer is judged the same way where its list was stored with its calls counted.
 */
export const namesAllItRead = (row: object): boolean => {
  const m = row as ViewerMessage & {
    sourcesRead?: unknown;
    label?: unknown;
    sourcesGiven?: unknown;
    copied?: unknown;
    status?: unknown;
    activityWithheld?: unknown;
  };
  const isLiveId = (id: string): boolean =>
    id.startsWith(LIVE_RECORD_ID_PREFIX);
  const read = parseSourcesRead(m.sourcesRead);
  const saysRead = (m.sourcesRead ?? null) !== null;
  if (saysRead && (read?.complete !== true || read.recordIds.some(isLiveId)))
    return false;
  if (m.activityWithheld === true) return false;
  if (!saysRead && (citesRecord(m) || (m.referenceData ?? []).length > 0))
    return false;
  if ((m.label ?? null) !== null) {
    const label = parseTurnLabel(m.label);
    return (
      label?.complete === true &&
      label.sources.every((source) => source.kind !== 'live') &&
      // For a reader who did not ask, the label and the steps must both allow it.
      !usedUnnamed(m)
    );
  }
  if (m.copied === true) return false;
  // One that was cut short may not keep all its steps: its lists must speak for the calls themselves.
  if (
    (m.messageType === 'error' || m.status === 'stopped') &&
    read?.callsCounted !== true
  )
    return false;
  const saysGiven = saysRead && (m.sourcesGiven ?? null) !== null;
  return (m.parts ?? []).every((part) => {
    if (part === null) return true;
    if (WORDS.has(String(part.type))) return true;
    if (part.type !== 'tool_call') return false;
    const tool = toolNameOf(part);
    return (
      OPEN_TOOLS.has(tool) ||
      QUIET_TOOLS.has(tool) ||
      (saysRead &&
        RECORD_TOOLS.has(tool) &&
        (saysGiven || !asksForPeople(part))) ||
      (saysGiven &&
        (LISTING_TOOLS.has(tool) || (tool === RECORD_QUERY && namesQueries(m))))
    );
  });
};

/**
 * What the askers of `rows` brought to the chat themselves, with @ or as a file, a file sent while a run worked included
 * (kept only among its answer's parts): it counts whoever a later run read it as. With `userId`, only what that person
 * brought; a row that names nobody counts as theirs, unless `askedBy` says whose it is.
 */
export const broughtByAsker = (
  rows: readonly ViewerMessage[],
  userId?: string,
  askedBy: (message: ViewerMessage) => string | undefined = actorNamedBy,
): ReadonlySet<string> =>
  new Set(
    rows.flatMap((m) => {
      if (userId !== undefined && (askedBy(m) ?? userId) !== userId) return [];
      return [
        ...(m.parts ?? []).flatMap((part) =>
          isTakenInput(part) ? fileIds(part?.attachments) : [],
        ),
        ...(m.messageType === 'user_query'
          ? [
              ...fileIds(m.attachments),
              ...filterLists(namedByAsker(m.appliedFilters) as object).flatMap(
                ([, list]) => list.flatMap(refIds),
              ),
            ]
          : []),
      ];
    }),
  );

/**
 * Whether a failed or stopped answer keeps any of its run's own text: in its parts, or, for one cut off partway, as its
 * content. Any other failure's content is the product's own words.
 */
const keepsAnswerText = (m: ViewerMessage): boolean =>
  (m.parts ?? []).length > 0 ||
  isCutOffAnswer((m as { errorCode?: unknown }).errorCode);

/**
 * Whether a deleted source took an answer's text along (`sourceRemoved`). It shows nothing itself, but the answers after
 * it were written with that text at hand: for those someone other than the reader asked for, it counts as an answer
 * hidden from the reader.
 */
export const isEmptied = (row: object): boolean => {
  const { sourceRemoved, content } = row as {
    sourceRemoved?: unknown;
    content?: unknown;
  };
  return sourceRemoved === true && (content ?? '') === '';
};

/**
 * Whether a later run was given nothing of an answer: a failure, or one stopped before it wrote anything, with no result
 * of a step and no source. One that names its run may have more of it kept with that run, and one with a label is judged
 * by that. A copy no longer names its run, so one that keeps any text counts.
 */
export const gaveNothing = (m: ViewerMessage): boolean => {
  return (
    (m.messageType === 'error' ||
      (m.messageType === 'bot_response' &&
        (m as { status?: unknown }).status === 'stopped' &&
        (m.content ?? '').trim() === '')) &&
    (m.runId ?? null) === null &&
    !((m as { copied?: unknown }).copied === true && keepsAnswerText(m)) &&
    ((m as { label?: unknown }).label ?? null) === null &&
    (m.citations ?? []).length === 0 &&
    (m.referenceData ?? []).length === 0 &&
    (m.parts ?? []).every(
      (part) =>
        part === null || part.type === 'text' || part.type === 'reasoning',
    )
  );
};

/**
 * Whether a stopped answer from before runs kept what they read says as much as a finished one: its steps are here (one
 * saved without its text kept only some of them), and it cites a source or none of them read a record.
 */
const stoppedAsWhole = (m: ViewerMessage): boolean =>
  (m.parts ?? []).some((part) => part?.type === 'text') &&
  ((m.citations ?? []).some((c) => c !== null) || !resultsUnlisted(m));

/**
 * Whether an answer is from before runs kept what they read, and shows by what it names: it has no list, no label and no run,
 * its steps are here and none used what nothing names, and every citation and reference of its turn names what the
 * access check can be asked about. A later answer was then given its text and nothing else of it (`resultsUnlisted`).
 */
const isOlderText = (
  m: ViewerMessage,
  questions: readonly ViewerMessage[],
  metas: ReadonlyMap<string, CitedMeta | undefined>,
): boolean => {
  const row = m as ViewerMessage & Record<string, unknown>;
  return (
    // A row that names its run has more of it kept elsewhere: not its text alone.
    [row.sourcesRead, row.sourcesGiven, row.label, row.runId].every(
      (kept) => (kept ?? null) === null,
    ) &&
    m.messageType !== 'error' &&
    (row.status !== 'stopped' || stoppedAsWhole(m)) &&
    row.copied !== true &&
    row.activityWithheld !== true &&
    row.earlierResults !== true &&
    (m.parts ?? []).some((part) => part !== null) &&
    !stepsUseUnnamed(m.parts ?? [], false) &&
    (m.citations ?? []).every((c) => {
      const doc = citedDoc(c);
      const meta = typeof doc === 'string' ? metas.get(doc) : doc?.metadata;
      const id = meta?.recordId ?? '';
      return (
        !id.startsWith(LIVE_RECORD_ID_PREFIX) &&
        (id !== '' || (meta?.webUrl ?? '') !== '')
      );
    }) &&
    [m, ...questions].every((q) =>
      (q.referenceData ?? []).every((e) => e === null || namesPlace(e)),
    )
  );
};

/** Whether a reference names something the access check can be asked about: a record or an address. */
const namesPlace = (e: RefEntry | null): boolean =>
  (e?.recordId ?? (e && refMeta(e)) ?? '') !== '' || (e?.webUrl ?? '') !== '';

/** Whether the run behind `m` read as a service agent, by its label or by what it says it read. */
export const readsAsAgent = (m: ViewerMessage): boolean =>
  readAsAgentBy(m, new Set()) !== undefined;

/** Whether an answer says nothing of where its words came from; a bare error is the product's own words. */
const showsNoSource = (m: ViewerMessage): boolean =>
  isAnswer(m) &&
  !(m.citations ?? []).some((c) => c !== null) &&
  !(m.referenceData ?? []).some(namesPlace) &&
  !(m.messageType === 'error' && (m.parts ?? []).length === 0);

/** Whether an answer that shows no source keeps nothing of what its run read: a stopped one, whose steps alone tell. */
const tellsNoReads = (m: ViewerMessage): boolean =>
  showsNoSource(m) &&
  ((m as { sourcesRead?: unknown }).sourcesRead ?? null) === null;

/** The records the steps of an answer name, live items left out. */
const recordsNamedInSteps = (m: ViewerMessage): string[] => [
  ...new Set(
    recordsInSteps(m.parts).filter(
      (id) => !id.startsWith(LIVE_RECORD_ID_PREFIX),
    ),
  ),
];

/** Whether the run behind `m` read as a service agent, or may have: an answer of an agent's chat that doesn't say. */
const mayReadAsAgent = (
  m: ViewerMessage,
  agentKey: string | undefined,
): boolean =>
  readsAsAgent(m) ||
  (agentKey !== undefined && tellsNoReads(m) && !saysWhoRead(m));

/** Whether an answer is from a run that said whom it read as, or that a label says it of. */
const saysWhoRead = (m: ViewerMessage): boolean => {
  const row = m as {
    sourcesRead?: unknown;
    sourcesGiven?: unknown;
    provenance?: { complete?: unknown; direct?: { agents?: unknown } } | null;
  };
  const agents = row.provenance?.direct?.agents;
  return (
    ((row.sourcesGiven ?? null) !== null &&
      (row.sourcesRead ?? null) !== null) ||
    row.provenance?.complete === true ||
    (Array.isArray(agents) && agents.length > 0)
  );
};

/** The records an answer shows: those it cites and those its reference data names. */
const recordsShown = (m: ViewerMessage): ReadonlySet<string> =>
  new Set([
    ...(m.citations ?? []).flatMap((c) => {
      const doc = citedDoc(c);
      const id = typeof doc === 'string' ? '' : (doc?.metadata?.recordId ?? '');
      return id === '' ? [] : [id];
    }),
    ...(m.referenceData ?? []).flatMap((e) => {
      const id = e === null ? '' : (e.recordId ?? refMeta(e) ?? '');
      return id === '' ? [] : [id];
    }),
  ]);

/**
 * What a person's own answer that shows no source is judged by: the records its run read. Such an answer says nothing of
 * where its words came from, and may state any of them; one that names a source is judged by what it names, since a
 * search also returns records its answer never uses. What its question picked names none: a collection still open says
 * nothing of a record in it that is not. A record a tool only listed counts too: an answer that lists or counts files
 * can hold its name. One that only the figures of a query rest on does not (`SourcesRead.tallied`).
 *
 * - An incomplete list counts for the records it names and for nothing more: that something could not be named is no
 *   sign that anything was lost, and such an answer would else be hidden from the person it was given to for good.
 * - What a service agent read as itself is not the asker's to have lost: only what they brought to the chat counts, and
 *   what an earlier turn told the run (`recordsTold`). In an agent's chat (`agentChat`) a row from before a run said
 *   whom it read as is left as it is.
 * - A bare error is the product's own words.
 */
const readUnshown = (
  m: ViewerMessage,
  brought: ReadonlySet<string>,
  agentChat: boolean,
): string[] => {
  if (!showsNoSource(m)) return [];
  const ids = recordsReadByAsker(m);
  const told = recordsTold(m);
  if (readsAsAgent(m))
    return ids.filter((id) => brought.has(id) || told.has(id));
  return agentChat && !saysWhoRead(m) ? [] : ids;
};

const fileIds = (
  files: ReadonlyArray<{ recordId?: string } | null> | null | undefined,
): string[] =>
  (files ?? []).flatMap((file) =>
    (file?.recordId ?? '') === '' ? [] : [file?.recordId as string],
  );

const attachedIds = (m: ViewerMessage): string[] => [
  ...fileIds(m.attachments),
  // A message added to the run is one of its questions; one it never took reached no model.
  ...(m.parts ?? []).flatMap((part) =>
    isTakenInput(part) ? fileIds(part?.attachments) : [],
  ),
];

/**
 * What the run behind `m` read as a service agent: by its label, else by what it says it read, less what the asker
 * brought to the chat themselves. Undefined when it read nothing so.
 */
export const readAsAgentBy = (
  m: ViewerMessage,
  brought: ReadonlySet<string>,
): ReadonlySet<string> | undefined => {
  const read =
    readAsServiceAgent(m) ??
    readAsAgent((m as { sourcesRead?: unknown }).sourcesRead);
  return read && new Set([...read].filter((id) => !brought.has(id)));
};

/**
 * The card options a reader may see in model history, from the access check `historyForModel` ran for them with
 * `known`: only records that check found readable. A record it did not ask about, or could not decide, is not.
 */
export const historyCardAccess = (known: Readable): CardOptionAccess =>
  recordOptionsReadableBy((recordId) =>
    known.ids.has(recordId)
      ? 'readable'
      : known.asked.has(`i:${recordId}`)
        ? 'refused'
        : 'unchecked',
  );

/**
 * A conversation about to leave in a response or an event (the final conversation
 * of a turn, the one an error event carries), as the viewer may see it: each answer
 * judged by its label for them (`readerView`), another person's steps left out, and
 * the per-record view over the rest, with one access request for both. `freshIds`
 * are the answers the run just produced: a check that fails never hides those from
 * their own asker. `identity` is the inbound request's, which an agent named in a
 * label is checked as; without it that rule stays unchecked, as for a read with no
 * request behind it.
 */
export const redactConversationFor = async <C extends { messages?: unknown }>(
  appConfig: AppConfig,
  viewer: Viewer,
  conversation: C,
  opts: {
    known?: Readable;
    freshIds?: unknown[];
    identity?: unknown;
    /** The chat its rows are read as, as the guard says (`readSessionOf`); the conversation itself when not given. */
    session?: ReaderSession;
  } = {},
): Promise<C> => {
  if (!Array.isArray(conversation.messages)) return conversation;
  const fresh = new Set((opts.freshIds ?? []).map(String));
  const chat = conversation as unknown as ReaderSession & {
    initiator?: unknown;
  };
  // A message with no sender is the initiator's (as a fetch reads it), never the viewer's by default.
  const ownerId =
    idOfValue(chat.initiator) ?? idOfValue(chat.userId) ?? viewer.userId;
  // A frame's rows carry neither their chat nor their place: the chat is the conversation's.
  const sessionId =
    idOfValue((conversation as { _id?: unknown })._id) ??
    idOfValue((conversation as { id?: unknown }).id) ??
    undefined;
  // One settled read for the check and the provenance pass after it, so nothing is asked twice.
  const settled = opts.known ?? newReadable();
  const { rows } = await readerView(
    {
      ...viewer,
      member: true,
      ...(opts.identity !== undefined && { identity: opts.identity }),
    },
    opts.session ?? chat,
    conversation.messages as object[],
    {
      member: true,
      appConfig,
      ownerId,
      known: settled,
      ...(opts.freshIds && { freshIds: opts.freshIds }),
      // The answers no label decided alone pass the per-record view, each with its turn (its question's sources
      // count); questions, notes and cards are shaped for the reader where the frame is built.
      perRecordFor: unlabelledAnswers,
      perRecordView: async <R extends object>(
        list: R[],
        known: Readable,
        _appConfig: AppConfig | undefined,
        view: { agentChat: boolean; agentKey?: string },
      ) =>
        redactWithTurns(
          appConfig,
          viewer,
          list,
          (m) => askerOnPage(m, ownerId),
          {
            known,
            run: conversation.messages as object[],
            ...(sessionId !== undefined && { sessionId }),
            fresh: (m) =>
              m._id !== undefined &&
              fresh.has((m._id as { toString(): string }).toString()),
            provenance: true,
            ...view,
          },
        ),
    },
  );
  // A row the viewer is given none of (the reader check's `absent`) leaves the frame.
  return {
    ...conversation,
    messages: await withShownProvenance(
      appConfig,
      viewer,
      withoutAbsent(rows),
      settled,
    ),
    ...(cardAccessUnchecked(
      settled,
      sessionId !== undefined ? { conversationId: sessionId } : {},
    ) && { recordAccessUnchecked: true }),
  };
};

const plain = (s: ViewerSearch): ViewerSearch =>
  s.toObject ? s.toObject() : s;
// A saved search keys `records` by the record's `_id` or `_key`.
const keyToRecordId = (key: string): string => key.split('/').pop() ?? key;
// A hit stored as a bare id carries no text and cannot be checked.
const isBareId = (h: unknown): boolean =>
  typeof h === 'string' ||
  (typeof h === 'object' &&
    h !== null &&
    typeof (h as { toHexString?: unknown }).toHexString === 'function');
const isHit = (h: unknown): boolean => !isBareId(h);
const hitRecord = (h: unknown): string | undefined =>
  (h as CitedDoc | null)?.metadata?.recordId;
/** A saved hit, with the record's own page in place of a source link that spells folders. */
const savedHit = (h: unknown): unknown => {
  const meta = (h as CitedDoc | null)?.metadata as
    Record<string, unknown> | undefined;
  const link =
    meta && !isPage(meta as CitedMeta)
      ? ownPageLink(meta.recordId, meta.connector)
      : null;
  return link ? { ...(h as object), metadata: { ...meta, ...link } } : h;
};
const recordEntries = (s: ViewerSearch): Array<[string, string]> =>
  s.records instanceof Map ? [...s.records] : Object.entries(s.records ?? {});

/** What a saved search found, by record. A list's hits are bare ids: there the records say it. */
const foundRecords = (s: ViewerSearch): Array<string | undefined> => [
  ...(s.citationIds ?? []).filter(isHit).map(hitRecord),
  ...recordEntries(s).map(([k]) => keyToRecordId(k)),
];

/**
 * Whether a token limited to some knowledge may read the whole of a saved search, its text included (the rule of
 * `redactSearchesFor`: it found something, all within reach). True with no limit. Throws when the check could not
 * answer.
 */
export const readsWholeSearch = async (
  appConfig: AppConfig,
  viewer: Viewer,
  search: ViewerSearch,
): Promise<boolean> => {
  if (knowledgeLimitOf(viewer.userId) === undefined) return true;
  const found = foundRecords(plain(search));
  if (found.length === 0) return false;
  const readable = await readableRecordIds(
    appConfig,
    viewer,
    found as string[],
  );
  if (readable.failed === true) {
    throw new ServiceUnavailableError(
      'Could not check what this token can read. Try again.',
    );
  }
  return found.every((id) => readable.ids.has(id ?? ''));
};

/**
 * Saved searches, for the person looking at them. A hit on a record the viewer
 * cannot read becomes a placeholder and its `records` entry is dropped. On a
 * search of another user's (a populated hit without a record is unreadable; a
 * bare id is dropped) the placeholder is `no_access`. On the viewer's own, a
 * hit with no record to check and a bare id (no text) stay, and the placeholder
 * says why: `no_longer_accessible`, or `access_check_unavailable` if the check
 * could not answer. A token limited to some knowledge also gets a notice in
 * place of the search text, unless the search found something and the token can
 * reach all of it.
 */
export const redactSearchesFor = async <S extends ViewerSearch>(
  appConfig: AppConfig,
  viewer: Viewer,
  searches: S[],
): Promise<S[]> => {
  const isOthers = (s: ViewerSearch): boolean =>
    String(s.userId) !== viewer.userId;
  const all = searches.map(plain);
  const readable = await readableRecordIds(
    appConfig,
    viewer,
    all.flatMap(foundRecords) as string[],
  );
  const verdict = readable.failed === true ? ANSWER_UNCONFIRMED : ANSWER_LOST;
  const limited = knowledgeLimitOf(viewer.userId) !== undefined;
  const outsideLimit = (o: ViewerSearch): boolean => {
    const found = foundRecords(o);
    return (
      found.length === 0 || !found.every((id) => readable.ids.has(id ?? ''))
    );
  };
  return searches.map((s) => {
    const o = plain(s);
    const others = isOthers(s);
    const view: Record<string, unknown> = {
      ...o,
      ...(limited && outsideLimit(o) && { query: SEARCH_OUTSIDE_LIMIT_TEXT }),
      // The spec types the history's `citationIds` as id strings, so another user's bare id (it
      // cannot be checked) is left out; a populated hit the viewer cannot read becomes a placeholder.
      citationIds: (o.citationIds ?? []).flatMap((h) => {
        if (!isHit(h)) return others ? [] : [h];
        const id = hitRecord(h);
        if (!others && (id === undefined || id === '')) return [h];
        return [
          readable.ids.has(id ?? '')
            ? savedHit(h)
            : { ...(others ? REDACTED : verdict) },
        ];
      }),
      records: apiStoredRecords(
        Object.fromEntries(
          recordEntries(o).filter(([k]) => readable.ids.has(keyToRecordId(k))),
        ),
      ),
    };
    return view as S;
  });
};
